"""SHA-256 turn receipt verifier with monotonic terminal_version fencing."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import sqlite3
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

DEFAULT_JOBS_TABLE = "chatgpt_jobs"
ACTIVE_JOB_STATUSES: tuple[str, ...] = ("queued", "running")
TERMINAL_JOB_STATUSES: tuple[str, ...] = ("succeeded", "failed")
_ACTIVE_PH = ",".join("?" for _ in ACTIVE_JOB_STATUSES)
_TABLE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_LOGGER = logging.getLogger(__name__)


class _LoneSurrogateError(ValueError):
    """Raised on lone UTF-16 surrogate code points invalid in UTF-8."""


def _validate_table_name(table_name: str) -> str:
    if not isinstance(table_name, str) or not _TABLE_RE.fullmatch(table_name):
        raise ValueError(f"invalid SQLite table_name: {table_name!r}")
    return table_name


def utc_now_iso(now: datetime | None = None) -> str:
    """Return an ISO-8601 UTC timestamp string with second precision."""
    cur = now if now is not None else datetime.now(timezone.utc)
    cur = cur.replace(tzinfo=timezone.utc) if cur.tzinfo is None else cur.astimezone(timezone.utc)
    return cur.strftime("%Y-%m-%dT%H:%M:%SZ")


def canonicalize_receipt_prompt_text(text: str) -> str:
    """Canonicalize prompt text with NFC Unicode, LF newlines, and stripped edges."""
    if not isinstance(text, str):
        raise ValueError("prompt text must be a string")
    return unicodedata.normalize("NFC", text).replace("\r\n", "\n").replace("\r", "\n").strip()


def _encode_utf8_strict(text: str) -> bytes:
    try:
        return text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise _LoneSurrogateError("invalid UTF-8 surrogate") from exc


def compute_receipt_prompt_sha256(prompt: str) -> str:
    """Compute a deterministic SHA-256 fingerprint for a canonicalized user prompt."""
    return hashlib.sha256(_encode_utf8_strict(canonicalize_receipt_prompt_text(prompt))).hexdigest()


def _dumps_json_strict(payload: Mapping[str, Any]) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    _encode_utf8_strict(raw)
    return raw


def _is_sha256_hex(val: Any) -> bool:
    return isinstance(val, str) and len(val) == 64 and bool(_SHA256_RE.fullmatch(val))


def _extract_prompt_sha256(arguments_json: str | None) -> str | None:
    if not isinstance(arguments_json, str) or not arguments_json:
        return None
    try:
        parsed = json.loads(arguments_json)
    except (TypeError, ValueError, RecursionError):
        return None
    if not isinstance(parsed, dict):
        return None
    val = parsed.get("prompt_sha256")
    return val if _is_sha256_hex(val) else None


def _begin_immediate(conn: sqlite3.Connection) -> None:
    if conn.in_transaction:
        raise sqlite3.OperationalError("cannot start BEGIN IMMEDIATE: active transaction")
    conn.execute("BEGIN IMMEDIATE")


def _safe_rollback(conn: sqlite3.Connection) -> None:
    if not conn.in_transaction:
        return
    try:
        conn.execute("ROLLBACK")
    except sqlite3.Error as exc:
        _LOGGER.warning("SQLite rollback failed: %s", exc)


def _norm_role(turn: Any) -> str:
    if not isinstance(turn, Mapping):
        return ""
    role = turn.get("role")
    return role.strip().lower() if isinstance(role, str) else ""


def _str_field(turn: Mapping[str, Any], key: str) -> str | None:
    val = turn.get(key)
    return val if isinstance(val, str) else None


def _validate_provenance(raw_sha: Any, raw_txt: Any) -> str | None:
    if raw_sha is not None and not _is_sha256_hex(raw_sha):
        return "RAW_SHA256_INVALID"
    if raw_txt is not None and not isinstance(raw_txt, str):
        return "RAW_TEXT_INVALID"
    if (raw_sha is None) != (raw_txt is None):
        return "RAW_PROVENANCE_INCOMPLETE"
    if raw_sha is None:
        return None
    try:
        digest = hashlib.sha256(_encode_utf8_strict(raw_txt)).hexdigest()
    except _LoneSurrogateError:
        return "INVALID_UTF8_SURROGATE"
    return None if hmac.compare_digest(digest, raw_sha) else "RAW_SHA256_MISMATCH"


def _is_valid_id(val: Any) -> bool:
    if not isinstance(val, str) or not val.strip():
        return False
    try:
        _encode_utf8_strict(val)
    except _LoneSurrogateError:
        return False
    return True


@dataclass(frozen=True)
class ReceiptVerificationResult:
    """Result of verifying harvested turn fingerprints before durable commit."""

    ok: bool
    status: str
    receipt_durable: bool
    error_code: str | None
    expected_prompt_sha256: str | None
    observed_prompt_sha256: str | None
    reply_text: str | None
    terminal_version: int | None = None


class TurnReceiptVerifier:
    """Verifies preceding user prompt SHA-256 binding before issuing durable receipts."""

    def __init__(self, table_name: str = DEFAULT_JOBS_TABLE) -> None:
        self.table_name = _validate_table_name(table_name)

    @staticmethod
    def _find_last_assistant(turns: Sequence[Mapping[str, Any]]) -> tuple[int, str | None]:
        for idx in range(len(turns) - 1, -1, -1):
            role = _norm_role(turns[idx])
            if role == "assistant":
                return idx, None
            if role == "user":
                return -1, _str_field(turns[idx], "content") or ""
        return -1, None

    @classmethod
    def _extract_latest_turn_pair(
        cls,
        harvested_turns: Sequence[Mapping[str, Any]],
    ) -> tuple[str | None, str | None, Any, Any]:
        if not isinstance(harvested_turns, Sequence) or isinstance(harvested_turns, (str, bytes)):
            return None, None, None, None
        if not harvested_turns:
            return None, None, None, None
        asst_idx, trailing_user = cls._find_last_assistant(harvested_turns)
        if trailing_user is not None:
            return trailing_user, None, None, None
        if asst_idx <= 0:
            return None, None, None, None
        msg = harvested_turns[asst_idx]
        asst_txt = _str_field(msg, "display_text" if "display_text" in msg else "content")
        raw_sha, raw_txt = msg.get("raw_sha256"), msg.get("raw_text")
        for idx in range(asst_idx - 1, -1, -1):
            if _norm_role(harvested_turns[idx]) == "user":
                return _str_field(harvested_turns[idx], "content"), asst_txt, raw_sha, raw_txt
        return None, asst_txt, raw_sha, raw_txt

    @staticmethod
    def _fail(
        code: str,
        exp: str | None,
        obs: str | None,
        *,
        status: str = "failed",
        tv: int | None = None,
    ) -> ReceiptVerificationResult:
        return ReceiptVerificationResult(False, status, False, code, exp, obs, None, tv)

    @staticmethod
    def _validate_and_build(
        exp: str | None,
        obs: str | None,
        user_txt: str | None,
        surr_err: bool,
        asst_txt: str | None,
        raw_sha: Any,
        raw_txt: Any,
    ) -> tuple[str | None, str]:
        prov_err = _validate_provenance(raw_sha, raw_txt)
        if prov_err is not None:
            return prov_err, ""
        if exp is None:
            return "MISSING_PROMPT_SHA256", ""
        if surr_err:
            return "INVALID_UTF8_SURROGATE", ""
        if user_txt is None or obs is None or not hmac.compare_digest(obs, exp):
            return "TURN_MISMATCH", ""
        if asst_txt is None or not asst_txt.strip():
            return "MISSING_ASSISTANT_REPLY", ""
        payload: dict[str, Any] = {
            "receipt_durable": True,
            "reply_text": asst_txt,
            "expected_prompt_sha256": exp,
            "observed_prompt_sha256": obs,
        }
        if raw_sha is not None:
            payload["raw_sha256"] = raw_sha
            payload["raw_text"] = raw_txt
        try:
            return None, _dumps_json_strict(payload)
        except _LoneSurrogateError:
            return "INVALID_UTF8_SURROGATE", ""

    def _commit_failure(
        self, conn: sqlite3.Connection, tid: str, cid: str, jid: str,
        tv: int, code: str, ts: str, exp: str | None, obs: str | None,
    ) -> ReceiptVerificationResult:
        err_json = _dumps_json_strict({
            "code": code,
            "error_code": code,
            "receipt_durable": False,
            "expected_prompt_sha256": exp,
            "observed_prompt_sha256": obs,
        })
        cur = conn.execute(
            f"UPDATE {self.table_name} SET status='failed', completed_at=?, error_json=?, "
            "outcome_unknown=0, terminal_version=terminal_version+1 "
            f"WHERE job_id=? AND tenant_id=? AND conversation_id=? AND status IN ({_ACTIVE_PH}) AND terminal_version=?",
            (ts, err_json, jid, tid, cid, *ACTIVE_JOB_STATUSES, tv),
        )
        conn.execute("COMMIT")
        return self._fail(code, exp, obs, tv=tv + 1 if cur.rowcount > 0 else tv)

    @staticmethod
    def _hash_user(user_txt: str | None) -> tuple[str | None, bool]:
        if user_txt is None:
            return None, False
        try:
            return compute_receipt_prompt_sha256(user_txt), False
        except _LoneSurrogateError:
            return None, True

    def verify_and_commit_receipt(
        self,
        conn: sqlite3.Connection,
        tenant_id: str,
        conversation_id: str,
        job_id: str,
        harvested_turns: Sequence[Mapping[str, Any]],
        now: datetime | None = None,
    ) -> ReceiptVerificationResult:
        """Validate prompt SHA-256 binding and atomically commit succeeded or failed."""
        ts = utc_now_iso(now)
        user_txt, asst_txt, raw_sha, raw_txt = self._extract_latest_turn_pair(harvested_turns)
        obs, surr_err = self._hash_user(user_txt)
        if not (_is_valid_id(tenant_id) and _is_valid_id(conversation_id) and _is_valid_id(job_id)):
            return self._fail("JOB_NOT_FOUND", None, obs)

        _begin_immediate(conn)
        try:
            row = conn.execute(
                f"SELECT tenant_id, conversation_id, status, terminal_version, arguments_json "
                f"FROM {self.table_name} WHERE job_id=?",
                (job_id,),
            ).fetchone()
            if row is None or row[0] != tenant_id or row[1] != conversation_id:
                conn.execute("ROLLBACK")
                return self._fail("JOB_NOT_FOUND", None, obs)

            status, tv = str(row[2]), int(row[3])
            exp = _extract_prompt_sha256(row[4])
            if status in TERMINAL_JOB_STATUSES or status not in ACTIVE_JOB_STATUSES:
                conn.execute("ROLLBACK")
                return self._fail("JOB_ALREADY_TERMINAL", exp, obs, status=status, tv=tv)

            fail_code, res_json = self._validate_and_build(
                exp, obs, user_txt, surr_err, asst_txt, raw_sha, raw_txt
            )
            if fail_code is not None:
                return self._commit_failure(conn, tenant_id, conversation_id, job_id, tv, fail_code, ts, exp, obs)

            cur = conn.execute(
                f"UPDATE {self.table_name} SET status='succeeded', completed_at=?, result_json=?, "
                "error_json=NULL, outcome_unknown=0, terminal_version=terminal_version+1 "
                f"WHERE job_id=? AND tenant_id=? AND conversation_id=? AND status IN ({_ACTIVE_PH}) AND terminal_version=?",
                (ts, res_json, job_id, tenant_id, conversation_id, *ACTIVE_JOB_STATUSES, tv),
            )
            if cur.rowcount != 1:
                conn.execute("ROLLBACK")
                return self._fail("TERMINAL_VERSION_CONFLICT", exp, obs, status=status, tv=tv)
            conn.execute("COMMIT")
            return ReceiptVerificationResult(True, "succeeded", True, None, exp, obs, asst_txt, tv + 1)
        except BaseException:
            _safe_rollback(conn)
            raise
