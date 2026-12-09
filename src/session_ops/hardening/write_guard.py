"""Session write concurrency guard and SHA-256 turn receipt verifier for chatgpt_jobs."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Sequence

DEFAULT_JOBS_TABLE = "chatgpt_jobs"
ACTIVE_JOB_STATUSES: tuple[str, ...] = ("queued", "running")
TERMINAL_JOB_STATUSES: tuple[str, ...] = ("succeeded", "failed")
_ACTIVE_PLACEHOLDERS = ",".join("?" for _ in ACTIVE_JOB_STATUSES)
_TABLE_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_LOGGER = logging.getLogger(__name__)


class _LoneSurrogateError(ValueError):
    """Raised when a string contains lone UTF-16 surrogate code points invalid in UTF-8."""


def _validate_table_name(table_name: str) -> str:
    """Validate SQLite table identifier to prevent SQL injection."""
    if not isinstance(table_name, str) or not _TABLE_NAME_RE.fullmatch(table_name):
        raise ValueError(f"invalid SQLite table_name: {table_name!r}")
    return table_name


def utc_now_iso(now: datetime | None = None) -> str:
    """Return an ISO-8601 UTC timestamp string with second precision."""
    current = now if now is not None else datetime.now(timezone.utc)
    current = current.replace(tzinfo=timezone.utc) if current.tzinfo is None else current.astimezone(timezone.utc)
    return current.strftime("%Y-%m-%dT%H:%M:%SZ")


def canonicalize_prompt_text(text: str) -> str:
    """Canonicalize prompt text with NFC Unicode, LF newlines, and stripped edges."""
    return unicodedata.normalize("NFC", text).replace("\r\n", "\n").replace("\r", "\n").strip()


def _encode_utf8_strict(text: str) -> bytes:
    """Encode text as strict UTF-8, raising _LoneSurrogateError on lone surrogates."""
    try:
        return text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise _LoneSurrogateError("text contains invalid UTF-8 surrogate code points") from exc


def compute_prompt_sha256(prompt: str) -> str:
    """Compute a deterministic SHA-256 fingerprint for a canonicalized user prompt."""
    return hashlib.sha256(_encode_utf8_strict(canonicalize_prompt_text(prompt))).hexdigest()


def _dumps_json_strict(payload: Mapping[str, Any]) -> str:
    """Serialize mapping to UTF-8-safe JSON, rejecting lone UTF-16 surrogates."""
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    _encode_utf8_strict(raw)
    return raw


def _sanitize_utf8(text: str) -> str:
    return text.encode("utf-8", errors="replace").decode("utf-8")


def _sanitize_for_json(value: Any, seen: set[int] | None = None) -> Any:
    """Recursively convert arbitrary objects into UTF-8-safe JSON-serializable values."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _sanitize_utf8(value)
    if isinstance(value, (Mapping, list, tuple, set)):
        active = seen if seen is not None else set()
        obj_id = id(value)
        if obj_id in active:
            return "<circular>"
        active.add(obj_id)
        try:
            if isinstance(value, Mapping):
                return {_sanitize_utf8(str(k)): _sanitize_for_json(v, active) for k, v in value.items()}
            return [_sanitize_for_json(item, active) for item in value]
        finally:
            active.discard(obj_id)
    try:
        return _sanitize_utf8(str(value))
    except Exception:
        return f"<unserializable:{type(value).__name__}>"


def _dumps_error_json_safe(payload: Mapping[str, Any]) -> str:
    """Serialize error payload strictly, degrading to UTF-8-safe sanitization on failure."""
    try:
        return _dumps_json_strict(payload)
    except (ValueError, TypeError):
        sanitized = _sanitize_for_json(dict(payload))
        sanitized["error_details_sanitized"] = True
        raw = json.dumps(sanitized, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
        return _sanitize_utf8(raw)


def _extract_prompt_sha256_from_arguments_json(arguments_json: str | None) -> str | None:
    """Extract non-empty prompt_sha256 string from a stored arguments_json column."""
    if not arguments_json:
        return None
    try:
        parsed = json.loads(arguments_json)
    except (TypeError, ValueError):
        return None
    val = parsed.get("prompt_sha256") if isinstance(parsed, dict) else None
    return val if isinstance(val, str) and val else None


def _begin_immediate(conn: sqlite3.Connection) -> None:
    """Start a SQLite IMMEDIATE transaction, rejecting nested transactions upfront."""
    if conn.in_transaction:
        raise sqlite3.OperationalError("cannot start BEGIN IMMEDIATE: connection already has an active transaction")
    conn.execute("BEGIN IMMEDIATE")


def _safe_rollback(conn: sqlite3.Connection) -> None:
    """Roll back an active transaction without masking an in-flight exception."""
    if not conn.in_transaction:
        return
    try:
        conn.execute("ROLLBACK")
    except sqlite3.Error as exc:
        _LOGGER.warning("SQLite rollback failed while handling exception: %s", exc)


@dataclass(frozen=True)
class SendGuardDecision:
    """Result of attempting to enqueue a new chatgpt_jobs session.send job."""

    ok: bool
    error_code: str | None
    retryable: bool
    job_id: str | None
    unresolved_job_count: int
    active_job_ids: tuple[str, ...]
    prompt_sha256: str | None
    idempotent_replay: bool = False
    has_unresolved_outcome_unknown: bool = False
    outcome_unknown_job_ids: tuple[str, ...] = ()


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


class SessionWriteGuard:
    """Enforces single-in-flight write exclusion per (tenant_id, conversation_id) on chatgpt_jobs."""

    def __init__(
        self, table_name: str = DEFAULT_JOBS_TABLE, *, stale_lease_seconds: int = 900
    ) -> None:
        self.table_name = _validate_table_name(table_name)
        if (
            isinstance(stale_lease_seconds, bool)
            or not isinstance(stale_lease_seconds, int)
            or stale_lease_seconds <= 0
        ):
            raise ValueError("stale_lease_seconds must be a positive integer")
        self.stale_lease_seconds = stale_lease_seconds

    def acquire_send(
        self,
        conn: sqlite3.Connection,
        tenant_id: str,
        principal_id: str,
        conversation_id: str,
        job_id: str,
        prompt: str,
        idempotency_key: str,
        *,
        operation: str = "chatgpt.session.send",
        requested_account: str | None = None,
        resolved_account: str | None = None,
        prompt_path: str | None = None,
        arguments: Mapping[str, Any] | None = None,
        block_on_outcome_unknown: bool = False,
        now: datetime | None = None,
    ) -> SendGuardDecision:
        """Atomically enqueue a job only if no active ('queued'/'running') job exists for (tenant_id, conversation_id)."""
        required = (tenant_id, principal_id, conversation_id, job_id, idempotency_key, operation)
        if any(not isinstance(val, str) or not val.strip() for val in required):
            raise ValueError(
                "tenant_id, principal_id, conversation_id, job_id, idempotency_key, and operation must be non-empty strings"
            )

        unknown_ids: tuple[str, ...] = ()
        has_unknown = False

        def _decision(
            ok: bool,
            error_code: str | None = None,
            *,
            retryable: bool = False,
            decision_job_id: str | None = None,
            active_ids: tuple[str, ...] = (),
            prompt_sha256: str | None = None,
            idempotent_replay: bool = False,
        ) -> SendGuardDecision:
            return SendGuardDecision(
                ok=ok,
                error_code=error_code,
                retryable=retryable,
                job_id=decision_job_id,
                unresolved_job_count=len(active_ids),
                active_job_ids=active_ids,
                prompt_sha256=prompt_sha256,
                idempotent_replay=idempotent_replay,
                has_unresolved_outcome_unknown=has_unknown,
                outcome_unknown_job_ids=unknown_ids,
            )

        timestamp = utc_now_iso(now)
        try:
            for text_val in (*required, requested_account, resolved_account, prompt_path):
                if isinstance(text_val, str) and text_val:
                    _encode_utf8_strict(text_val)
            prompt_hash = compute_prompt_sha256(prompt)
            args_payload: dict[str, Any] = dict(arguments) if arguments is not None else {}
            args_payload["prompt_sha256"] = prompt_hash
            arguments_json = _dumps_json_strict(args_payload)
        except _LoneSurrogateError:
            return _decision(False, "INVALID_UTF8_SURROGATE")

        table = self.table_name
        _begin_immediate(conn)
        try:
            unknown_rows = conn.execute(
                f"SELECT job_id FROM {table} WHERE tenant_id = ? AND conversation_id = ? "
                "AND status = 'failed' AND outcome_unknown = 1 ORDER BY created_at ASC, job_id ASC",
                (tenant_id, conversation_id),
            ).fetchall()
            unknown_ids = tuple(str(row[0]) for row in unknown_rows)
            has_unknown = bool(unknown_ids)

            existing = conn.execute(
                f"SELECT job_id, conversation_id, arguments_json FROM {table} "
                "WHERE tenant_id = ? AND principal_id = ? AND operation = ? AND idempotency_key = ?",
                (tenant_id, principal_id, operation, idempotency_key),
            ).fetchone()
            if existing is not None:
                existing_job_id, existing_conv_id = str(existing[0]), existing[1]
                existing_prompt_hash = _extract_prompt_sha256_from_arguments_json(existing[2])
                conn.execute("ROLLBACK")
                if existing_conv_id != conversation_id or (
                    existing_prompt_hash is not None and existing_prompt_hash != prompt_hash
                ):
                    return _decision(
                        False, "IDEMPOTENCY_KEY_CONFLICT", decision_job_id=existing_job_id, prompt_sha256=existing_prompt_hash
                    )
                return _decision(
                    True, decision_job_id=existing_job_id, prompt_sha256=existing_prompt_hash, idempotent_replay=True
                )

            # Queued leases use created_at (outcome_unknown=0 on expiry);
            # running leases use COALESCE(started_at, created_at) and MUST set
            # outcome_unknown=1 because upstream dispatch may have occurred.
            lease_cutoff = utc_now_iso(
                (now if now is not None else datetime.now(timezone.utc))
                - timedelta(seconds=self.stale_lease_seconds)
            )
            lease_cutoff_dt = datetime.strptime(lease_cutoff, "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=timezone.utc
            )
            active_rows = conn.execute(
                f"SELECT job_id, status, terminal_version, COALESCE(started_at, created_at) AS lease_at "
                f"FROM {table} WHERE tenant_id = ? AND conversation_id = ? "
                f"AND status IN ({_ACTIVE_PLACEHOLDERS}) ORDER BY created_at ASC, job_id ASC",
                (tenant_id, conversation_id, *ACTIVE_JOB_STATUSES),
            ).fetchall()
            recovered_any = False
            recovered_running = False
            for active in active_rows:
                job_status = str(active[1])
                lease_at = active[3]
                if not isinstance(lease_at, str):
                    continue
                try:
                    lease_at_dt = datetime.strptime(lease_at, "%Y-%m-%dT%H:%M:%SZ").replace(
                        tzinfo=timezone.utc
                    )
                except ValueError:
                    continue
                if lease_at_dt > lease_cutoff_dt:
                    continue
                is_running = job_status == "running"
                cur = conn.execute(
                    f"UPDATE {table} SET status = 'failed', completed_at = ?, "
                    "error_json = ?, outcome_unknown = ?, terminal_version = terminal_version + 1 "
                    "WHERE job_id = ? AND tenant_id = ? AND conversation_id = ? "
                    "AND status = ? AND terminal_version = ? "
                    "AND COALESCE(started_at, created_at) <= ?",
                    (
                        timestamp,
                        _dumps_json_strict(
                            {
                                "error_code": "STALE_JOB_LEASE_EXPIRED",
                                "receipt_durable": False,
                                "outcome_unknown": is_running,
                            }
                        ),
                        1 if is_running else 0,
                        active[0], tenant_id, conversation_id,
                        job_status, int(active[2]), lease_cutoff,
                    ),
                )
                if cur.rowcount > 0:
                    recovered_any = True
                    if is_running:
                        recovered_running = True

            if recovered_running:
                unknown_rows = conn.execute(
                    f"SELECT job_id FROM {table} WHERE tenant_id = ? AND conversation_id = ? "
                    "AND status = 'failed' AND outcome_unknown = 1 ORDER BY created_at ASC, job_id ASC",
                    (tenant_id, conversation_id),
                ).fetchall()
                unknown_ids = tuple(str(row[0]) for row in unknown_rows)
                has_unknown = bool(unknown_ids)

            active_rows = conn.execute(
                f"SELECT job_id FROM {table} WHERE tenant_id = ? AND conversation_id = ? "
                f"AND status IN ({_ACTIVE_PLACEHOLDERS}) ORDER BY created_at ASC, job_id ASC",
                (tenant_id, conversation_id, *ACTIVE_JOB_STATUSES),
            ).fetchall()
            if active_rows:
                conn.execute("COMMIT" if recovered_any else "ROLLBACK")
                return _decision(
                    False, "SESSION_BUSY", retryable=True, active_ids=tuple(str(row[0]) for row in active_rows)
                )

            if block_on_outcome_unknown and has_unknown:
                conn.execute("COMMIT" if recovered_any else "ROLLBACK")
                return _decision(False, "OUTCOME_UNKNOWN_BLOCKED")

            conn.execute(
                f"INSERT INTO {table} ("
                "job_id, tenant_id, principal_id, operation, idempotency_key, status, conversation_id, "
                "requested_account, resolved_account, prompt_path, created_at, started_at, completed_at, "
                "result_json, error_json, outcome_unknown, terminal_version, arguments_json"
                ") VALUES (?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?, NULL, NULL, NULL, NULL, 0, 0, ?)",
                (
                    job_id, tenant_id, principal_id, operation, idempotency_key,
                    conversation_id, requested_account, resolved_account, prompt_path, timestamp, arguments_json,
                ),
            )
            conn.execute("COMMIT")
            return _decision(True, decision_job_id=job_id, prompt_sha256=prompt_hash)
        except BaseException:
            _safe_rollback(conn)
            raise

    def mark_job_failed(
        self,
        conn: sqlite3.Connection,
        job_id: str,
        error_code: str,
        *,
        tenant_id: str,
        outcome_unknown: bool = False,
        error_details: Mapping[str, Any] | None = None,
        now: datetime | None = None,
    ) -> bool:
        """Transition a tenant-scoped active ('queued'/'running') job to failed and bump terminal_version."""
        if any(not isinstance(v, str) or not v.strip() for v in (tenant_id, job_id, error_code)):
            raise ValueError("tenant_id, job_id, and error_code must be non-empty strings")

        timestamp = utc_now_iso(now)
        error_payload: dict[str, Any] = dict(error_details) if error_details is not None else {}
        error_payload.update({"error_code": error_code, "receipt_durable": False, "outcome_unknown": bool(outcome_unknown)})
        error_json = _dumps_error_json_safe(error_payload)
        unknown_flag = 1 if outcome_unknown else 0

        _begin_immediate(conn)
        try:
            cur = conn.execute(
                f"UPDATE {self.table_name} SET status = 'failed', completed_at = ?, error_json = ?, "
                "outcome_unknown = ?, terminal_version = terminal_version + 1 "
                f"WHERE job_id = ? AND tenant_id = ? AND status IN ({_ACTIVE_PLACEHOLDERS})",
                (timestamp, error_json, unknown_flag, job_id, tenant_id, *ACTIVE_JOB_STATUSES),
            )
            updated = cur.rowcount > 0
            conn.execute("COMMIT")
            return updated
        except BaseException:
            _safe_rollback(conn)
            raise


class TurnReceiptVerifier:
    """Verifies preceding user prompt SHA-256 binding before issuing durable receipts on chatgpt_jobs."""

    def __init__(self, table_name: str = DEFAULT_JOBS_TABLE) -> None:
        self.table_name = _validate_table_name(table_name)

    @staticmethod
    def _extract_latest_turn_pair(
        harvested_turns: Sequence[Mapping[str, Any]],
    ) -> tuple[str | None, str | None, str | None, str | None]:
        """Extract latest adjacent (user_text, assistant_text, raw_sha256, raw_text)."""
        if not harvested_turns:
            return None, None, None, None
        last_assistant_idx = -1
        for idx in range(len(harvested_turns) - 1, -1, -1):
            role = (harvested_turns[idx].get("role") or "").strip().lower()
            if role == "assistant":
                last_assistant_idx = idx
                break
            if role == "user":
                return harvested_turns[idx].get("content") or "", None, None, None
        if last_assistant_idx <= 0:
            return None, None, None, None

        msg = harvested_turns[last_assistant_idx]
        assistant_text = msg.get("display_text") if "display_text" in msg else (msg.get("content") or "")
        raw_sha = msg.get("raw_sha256")
        raw_txt = msg.get("raw_text")
        raw_sha_val = raw_sha if raw_sha is not None else None
        raw_txt_val = raw_txt if raw_txt is not None else None
        for idx in range(last_assistant_idx - 1, -1, -1):
            if (harvested_turns[idx].get("role") or "").strip().lower() == "user":
                return harvested_turns[idx].get("content") or "", assistant_text, raw_sha_val, raw_txt_val
        return None, assistant_text, raw_sha_val, raw_txt_val

    @staticmethod
    def _failure_result(
        error_code: str,
        expected_hash: str | None,
        observed_hash: str | None,
        *,
        status: str = "failed",
        terminal_version: int | None = None,
    ) -> ReceiptVerificationResult:
        return ReceiptVerificationResult(
            ok=False, status=status, receipt_durable=False, error_code=error_code,
            expected_prompt_sha256=expected_hash, observed_prompt_sha256=observed_hash,
            reply_text=None, terminal_version=terminal_version,
        )

    def _commit_failure(
        self,
        conn: sqlite3.Connection,
        tenant_id: str,
        conversation_id: str,
        job_id: str,
        current_tv: int,
        error_code: str,
        timestamp: str,
        expected_hash: str | None,
        observed_hash: str | None,
    ) -> ReceiptVerificationResult:
        error_json = _dumps_json_strict({
            "error_code": error_code,
            "receipt_durable": False,
            "expected_prompt_sha256": expected_hash,
            "observed_prompt_sha256": observed_hash,
        })
        cur = conn.execute(
            f"UPDATE {self.table_name} SET status = 'failed', completed_at = ?, error_json = ?, "
            "outcome_unknown = 0, terminal_version = terminal_version + 1 "
            "WHERE job_id = ? AND tenant_id = ? AND conversation_id = ? "
            f"AND status IN ({_ACTIVE_PLACEHOLDERS}) AND terminal_version = ?",
            (timestamp, error_json, job_id, tenant_id, conversation_id, *ACTIVE_JOB_STATUSES, current_tv),
        )
        conn.execute("COMMIT")
        new_tv = current_tv + 1 if cur.rowcount > 0 else current_tv
        return self._failure_result(error_code, expected_hash, observed_hash, terminal_version=new_tv)

    def verify_and_commit_receipt(
        self,
        conn: sqlite3.Connection,
        tenant_id: str,
        conversation_id: str,
        job_id: str,
        harvested_turns: Sequence[Mapping[str, Any]],
        now: datetime | None = None,
    ) -> ReceiptVerificationResult:
        """Validate prompt SHA-256 binding and atomically commit succeeded or failed with terminal_version guard."""
        timestamp = utc_now_iso(now)
        user_text, assistant_text, raw_sha256, raw_text = self._extract_latest_turn_pair(harvested_turns)
        observed_hash: str | None = None
        user_surrogate_invalid = False
        if user_text is not None:
            try:
                observed_hash = compute_prompt_sha256(user_text)
            except _LoneSurrogateError:
                user_surrogate_invalid = True

        table = self.table_name
        _begin_immediate(conn)
        try:
            row = conn.execute(
                f"SELECT tenant_id, conversation_id, status, terminal_version, arguments_json FROM {table} WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if row is None or row[0] != tenant_id or row[1] != conversation_id:
                conn.execute("ROLLBACK")
                return self._failure_result("JOB_NOT_FOUND", None, observed_hash)

            current_status, current_tv = str(row[2]), int(row[3])
            expected_hash = _extract_prompt_sha256_from_arguments_json(row[4])
            if current_status in TERMINAL_JOB_STATUSES:
                conn.execute("ROLLBACK")
                return self._failure_result(
                    "JOB_ALREADY_TERMINAL", expected_hash, observed_hash, status=current_status, terminal_version=current_tv
                )

            fail_code: str | None = None
            result_json = ""
            if raw_sha256 is not None and (
                not isinstance(raw_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", raw_sha256)
            ):
                fail_code = "RAW_SHA256_INVALID"
            elif raw_text is not None and not isinstance(raw_text, str):
                fail_code = "RAW_TEXT_INVALID"
            elif (raw_sha256 is None) != (raw_text is None):
                # Provenance is a pair: neither half may be persisted without its counterpart.
                fail_code = "RAW_PROVENANCE_INCOMPLETE"
            elif raw_sha256 is not None and raw_text is not None:
                try:
                    computed_raw_hash = hashlib.sha256(_encode_utf8_strict(raw_text)).hexdigest()
                except _LoneSurrogateError:
                    fail_code = "INVALID_UTF8_SURROGATE"
                else:
                    if computed_raw_hash != raw_sha256:
                        fail_code = "RAW_SHA256_MISMATCH"
            if fail_code is None and expected_hash is None:
                fail_code = "MISSING_PROMPT_SHA256"
            elif fail_code is None and user_surrogate_invalid:
                fail_code = "INVALID_UTF8_SURROGATE"
            elif fail_code is None and (user_text is None or observed_hash != expected_hash):
                fail_code = "TURN_MISMATCH"
            elif fail_code is None and (assistant_text is None or not assistant_text.strip()):
                fail_code = "MISSING_ASSISTANT_REPLY"
            elif fail_code is None:
                result_payload: dict[str, Any] = {
                    "receipt_durable": True,
                    "reply_text": assistant_text,
                    "expected_prompt_sha256": expected_hash,
                    "observed_prompt_sha256": observed_hash,
                }
                if raw_sha256 is not None:
                    result_payload["raw_sha256"] = raw_sha256
                if raw_text is not None:
                    result_payload["raw_text"] = raw_text
                try:
                    result_json = _dumps_json_strict(result_payload)
                except _LoneSurrogateError:
                    fail_code = "INVALID_UTF8_SURROGATE"

            if fail_code is not None:
                return self._commit_failure(
                    conn, tenant_id, conversation_id, job_id, current_tv, fail_code, timestamp, expected_hash, observed_hash
                )

            cur = conn.execute(
                f"UPDATE {table} SET status = 'succeeded', completed_at = ?, result_json = ?, "
                "error_json = NULL, outcome_unknown = 0, terminal_version = terminal_version + 1 "
                "WHERE job_id = ? AND tenant_id = ? AND conversation_id = ? "
                f"AND status IN ({_ACTIVE_PLACEHOLDERS}) AND terminal_version = ?",
                (timestamp, result_json, job_id, tenant_id, conversation_id, *ACTIVE_JOB_STATUSES, current_tv),
            )
            if cur.rowcount != 1:
                conn.execute("ROLLBACK")
                return self._failure_result(
                    "TERMINAL_VERSION_CONFLICT", expected_hash, observed_hash, status=current_status, terminal_version=current_tv
                )
            conn.execute("COMMIT")
            return ReceiptVerificationResult(
                ok=True, status="succeeded", receipt_durable=True, error_code=None,
                expected_prompt_sha256=expected_hash, observed_prompt_sha256=observed_hash,
                reply_text=assistant_text, terminal_version=current_tv + 1,
            )
        except BaseException:
            _safe_rollback(conn)
            raise
