"""Session write concurrency guard for chatgpt_jobs."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

DEFAULT_JOBS_TABLE = "chatgpt_jobs"
DEFAULT_SEND_OPERATION = "session.send"
ACTIVE_JOB_STATUSES: tuple[str, ...] = ("queued", "running")
TERMINAL_JOB_STATUSES: tuple[str, ...] = ("succeeded", "failed")
_ACTIVE_PLACEHOLDERS = ",".join("?" for _ in ACTIVE_JOB_STATUSES)
_TABLE_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_MAX_ERROR_CODE_CHARS = 64
_LOGGER = logging.getLogger(__name__)


class _LoneSurrogateError(ValueError):
    """Raised when a string contains lone UTF-16 surrogate code points invalid in UTF-8."""

def _validate_table_name(table_name: str) -> str:
    if not isinstance(table_name, str) or not _TABLE_NAME_RE.fullmatch(table_name):
        raise ValueError(f"invalid SQLite table_name: {table_name!r}")
    return table_name

def _require_non_empty_texts(pairs: tuple[tuple[str, Any], ...]) -> None:
    for name, value in pairs:
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{name} must be a non-empty string")

def _normalize_utc(dt: datetime | None = None) -> datetime:
    current = dt if dt is not None else datetime.now(timezone.utc)
    return current.replace(tzinfo=timezone.utc) if current.tzinfo is None else current.astimezone(timezone.utc)

def utc_now_iso(now: datetime | None = None) -> str:
    """Return an ISO-8601 UTC timestamp string with second precision."""
    return _normalize_utc(now).strftime("%Y-%m-%dT%H:%M:%SZ")

def parse_utc_iso(value: Any) -> datetime | None:
    """Parse ISO-8601 timestamp (Z, microseconds, or +/-offset) into UTC-aware datetime."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        return _normalize_utc(datetime.fromisoformat(text))
    except ValueError:
        return None

def canonicalize_prompt_text(text: str) -> str:
    """Canonicalize prompt text with NFC Unicode, LF newlines, and stripped edges."""
    return unicodedata.normalize("NFC", text).replace("\r\n", "\n").replace("\r", "\n").strip()


def _encode_utf8_strict(text: str) -> bytes:
    try:
        return text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise _LoneSurrogateError("text contains invalid UTF-8 surrogate code points") from exc


def compute_prompt_sha256(prompt: str) -> str:
    """Compute a deterministic SHA-256 fingerprint for a canonicalized user prompt."""
    return hashlib.sha256(_encode_utf8_strict(canonicalize_prompt_text(prompt))).hexdigest()


def _dumps_json_strict(payload: Mapping[str, Any]) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    _encode_utf8_strict(raw)
    return raw


def _dumps_error_json_safe(payload: Mapping[str, Any]) -> str:
    try:
        return _dumps_json_strict(payload)
    except (ValueError, TypeError):
        safe = {str(k): v for k, v in payload.items()}
        safe["error_details_sanitized"] = True
        try:
            raw = json.dumps(safe, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
        except ValueError:
            keys = ("code", "retryable", "message", "outcome_unknown", "receipt_durable", "error_details_sanitized")
            raw = json.dumps({k: safe[k] for k in keys if k in safe}, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
        return raw.encode("utf-8", errors="replace").decode("utf-8")


def _build_error_json(
    code: str, *, retryable: bool, message: str, outcome_unknown: bool, details: Mapping[str, Any] | None = None
) -> str:
    clean_code = code.strip()
    if not clean_code or len(clean_code) > _MAX_ERROR_CODE_CHARS:
        raise ValueError(f"error code must be 1..{_MAX_ERROR_CODE_CHARS} characters")
    payload: dict[str, Any] = dict(details) if details is not None else {}
    payload.update({
        "code": clean_code, "retryable": bool(retryable) and not bool(outcome_unknown),
        "message": message.strip() or clean_code, "outcome_unknown": bool(outcome_unknown), "receipt_durable": False,
    })
    return _dumps_error_json_safe(payload)


def _extract_prompt_sha256(arguments_json: str | None) -> str | None:
    try:
        parsed = json.loads(arguments_json) if arguments_json else None
    except (TypeError, ValueError):
        return None
    val = parsed.get("prompt_sha256") if isinstance(parsed, dict) else None
    return val if isinstance(val, str) and val else None


def _extract_error_meta(error_json: str | None, outcome_unknown: bool) -> tuple[str, bool]:
    try:
        parsed = json.loads(error_json) if error_json else None
    except (TypeError, ValueError):
        return "IDEMPOTENT_JOB_FAILED", False
    if not isinstance(parsed, dict):
        return "IDEMPOTENT_JOB_FAILED", False
    raw_code = parsed.get("code") or parsed.get("error_code")
    code = raw_code if isinstance(raw_code, str) and raw_code.strip() else "IDEMPOTENT_JOB_FAILED"
    return code, bool(parsed.get("retryable", False)) and not outcome_unknown


def _begin_immediate(conn: sqlite3.Connection) -> None:
    if conn.in_transaction:
        raise sqlite3.OperationalError("cannot start BEGIN IMMEDIATE: connection already has an active transaction")
    conn.execute("BEGIN IMMEDIATE")


def _safe_rollback(conn: sqlite3.Connection) -> None:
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


def _make_decision(
    ok: bool, error_code: str | None = None, *, retryable: bool = False, job_id: str | None = None,
    active_ids: tuple[str, ...] = (), prompt_sha256: str | None = None,
    idempotent_replay: bool = False, unknown_ids: tuple[str, ...] = (),
) -> SendGuardDecision:
    return SendGuardDecision(
        ok=ok, error_code=error_code, retryable=retryable, job_id=job_id,
        unresolved_job_count=len(active_ids), active_job_ids=active_ids,
        prompt_sha256=prompt_sha256, idempotent_replay=idempotent_replay,
        has_unresolved_outcome_unknown=bool(unknown_ids), outcome_unknown_job_ids=unknown_ids,
    )


class SessionWriteGuard:
    """Enforces single-in-flight write exclusion per (tenant_id, conversation_id) on chatgpt_jobs."""

    def __init__(self, table_name: str = DEFAULT_JOBS_TABLE, *, stale_lease_seconds: int = 900) -> None:
        self.table_name = _validate_table_name(table_name)
        if isinstance(stale_lease_seconds, bool) or not isinstance(stale_lease_seconds, int) or stale_lease_seconds <= 0:
            raise ValueError("stale_lease_seconds must be a positive integer")
        self.stale_lease_seconds = stale_lease_seconds

    def _prepare_send_payload(
        self, texts: tuple[str | None, ...], prompt: str, arguments: Mapping[str, Any] | None
    ) -> tuple[str, str]:
        for val in texts:
            if isinstance(val, str) and val:
                _encode_utf8_strict(val)
        prompt_hash = compute_prompt_sha256(prompt)
        payload: dict[str, Any] = dict(arguments) if arguments is not None else {}
        payload["prompt_sha256"] = prompt_hash
        return prompt_hash, _dumps_json_strict(payload)

    def _fetch_unknown_ids(self, conn: sqlite3.Connection, tenant_id: str, conversation_id: str) -> tuple[str, ...]:
        rows = conn.execute(
            f"SELECT job_id FROM {self.table_name} WHERE tenant_id = ? AND conversation_id = ? "
            "AND status = 'failed' AND outcome_unknown = 1 ORDER BY created_at ASC, job_id ASC",
            (tenant_id, conversation_id),
        ).fetchall()
        return tuple(str(row[0]) for row in rows)

    def _check_idempotent_replay(
        self, conn: sqlite3.Connection, tenant_id: str, principal_id: str, operation: str,
        idempotency_key: str, conversation_id: str, prompt_hash: str, unknown_ids: tuple[str, ...],
    ) -> SendGuardDecision | None:
        row = conn.execute(
            f"SELECT job_id, conversation_id, status, error_json, outcome_unknown, arguments_json "
            f"FROM {self.table_name} WHERE tenant_id = ? AND principal_id = ? AND operation = ? AND idempotency_key = ?",
            (tenant_id, principal_id, operation, idempotency_key),
        ).fetchone()
        if row is None:
            return None
        existing_job_id, existing_conv_id, existing_status = str(row[0]), row[1], str(row[2])
        existing_hash = _extract_prompt_sha256(row[5])
        conn.execute("ROLLBACK")
        if existing_conv_id != conversation_id or existing_hash is None or existing_hash != prompt_hash:
            return _make_decision(False, "IDEMPOTENCY_KEY_CONFLICT", job_id=existing_job_id, prompt_sha256=existing_hash, unknown_ids=unknown_ids)
        if existing_status == "failed":
            err_code, err_retryable = _extract_error_meta(row[3], bool(row[4]))
            merged_unknown = unknown_ids or ((existing_job_id,) if bool(row[4]) else ())
            return _make_decision(
                False, err_code, retryable=err_retryable, job_id=existing_job_id,
                prompt_sha256=existing_hash, idempotent_replay=True, unknown_ids=merged_unknown,
            )
        return _make_decision(True, job_id=existing_job_id, prompt_sha256=existing_hash, idempotent_replay=True, unknown_ids=unknown_ids)

    def _expire_stale_leases(
        self, conn: sqlite3.Connection, tenant_id: str, conversation_id: str, timestamp: str, cutoff_dt: datetime
    ) -> tuple[bool, bool]:
        rows = conn.execute(
            f"SELECT job_id, status, terminal_version, created_at, started_at FROM {self.table_name} "
            f"WHERE tenant_id = ? AND conversation_id = ? AND status IN ({_ACTIVE_PLACEHOLDERS}) ORDER BY created_at ASC, job_id ASC",
            (tenant_id, conversation_id, *ACTIVE_JOB_STATUSES),
        ).fetchall()
        recovered_any, recovered_running = False, False
        for row in rows:
            job_status = str(row[1])
            lease_dt = parse_utc_iso(row[3] if job_status == "queued" else (row[4] if row[4] is not None else row[3]))
            if lease_dt is None or lease_dt > cutoff_dt:
                continue
            is_running = job_status == "running"
            err_json = _build_error_json(
                "STALE_JOB_LEASE_EXPIRED", retryable=not is_running, outcome_unknown=is_running,
                message="Stale running job lease expired; outcome unknown" if is_running else "Stale queued job lease expired",
            )
            cur = conn.execute(
                f"UPDATE {self.table_name} SET status = 'failed', completed_at = ?, error_json = ?, "
                "outcome_unknown = ?, terminal_version = terminal_version + 1 "
                "WHERE job_id = ? AND tenant_id = ? AND conversation_id = ? AND status = ? AND terminal_version = ?",
                (timestamp, err_json, int(is_running), row[0], tenant_id, conversation_id, job_status, int(row[2])),
            )
            recovered_any = recovered_any or (cur.rowcount > 0)
            recovered_running = recovered_running or (cur.rowcount > 0 and is_running)
        return recovered_any, recovered_running

    def acquire_send(
        self, conn: sqlite3.Connection, tenant_id: str, principal_id: str, conversation_id: str,
        job_id: str, prompt: str, idempotency_key: str, *, operation: str = DEFAULT_SEND_OPERATION,
        requested_account: str | None = None, resolved_account: str | None = None,
        prompt_path: str | None = None, arguments: Mapping[str, Any] | None = None,
        block_on_outcome_unknown: bool = True, now: datetime | None = None,
    ) -> SendGuardDecision:
        """Atomically enqueue a job only if no active ('queued'/'running') job exists for (tenant_id, conversation_id)."""
        _require_non_empty_texts((
            ("tenant_id", tenant_id), ("principal_id", principal_id), ("conversation_id", conversation_id),
            ("job_id", job_id), ("idempotency_key", idempotency_key), ("operation", operation),
        ))
        current_dt = _normalize_utc(now)
        timestamp = current_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        try:
            prompt_hash, arguments_json = self._prepare_send_payload(
                (tenant_id, principal_id, conversation_id, job_id, idempotency_key,
                 operation, requested_account, resolved_account, prompt_path),
                prompt, arguments,
            )
        except _LoneSurrogateError:
            return _make_decision(False, "INVALID_UTF8_SURROGATE")

        _begin_immediate(conn)
        try:
            unknown_ids = self._fetch_unknown_ids(conn, tenant_id, conversation_id)
            replay = self._check_idempotent_replay(
                conn, tenant_id, principal_id, operation, idempotency_key, conversation_id, prompt_hash, unknown_ids
            )
            if replay is not None:
                return replay
            recovered_any, recovered_running = self._expire_stale_leases(
                conn, tenant_id, conversation_id, timestamp, current_dt - timedelta(seconds=self.stale_lease_seconds)
            )
            if recovered_running:
                unknown_ids = self._fetch_unknown_ids(conn, tenant_id, conversation_id)
            active_rows = conn.execute(
                f"SELECT job_id FROM {self.table_name} WHERE tenant_id = ? AND conversation_id = ? "
                f"AND status IN ({_ACTIVE_PLACEHOLDERS}) ORDER BY created_at ASC, job_id ASC",
                (tenant_id, conversation_id, *ACTIVE_JOB_STATUSES),
            ).fetchall()
            if active_rows:
                conn.execute("COMMIT" if recovered_any else "ROLLBACK")
                return _make_decision(False, "SESSION_BUSY", retryable=True, active_ids=tuple(str(r[0]) for r in active_rows), unknown_ids=unknown_ids)
            if block_on_outcome_unknown and unknown_ids:
                conn.execute("COMMIT" if recovered_any else "ROLLBACK")
                return _make_decision(False, "OUTCOME_UNKNOWN_BLOCKED", unknown_ids=unknown_ids)
            conn.execute(
                f"INSERT INTO {self.table_name} (job_id, tenant_id, principal_id, operation, idempotency_key, "
                "status, conversation_id, requested_account, resolved_account, prompt_path, created_at, "
                "started_at, completed_at, result_json, error_json, outcome_unknown, terminal_version, arguments_json) "
                "VALUES (?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?, NULL, NULL, NULL, NULL, 0, 0, ?)",
                (job_id, tenant_id, principal_id, operation, idempotency_key, conversation_id,
                 requested_account, resolved_account, prompt_path, timestamp, arguments_json),
            )
            conn.execute("COMMIT")
            return _make_decision(True, job_id=job_id, prompt_sha256=prompt_hash, unknown_ids=unknown_ids)
        except BaseException:
            _safe_rollback(conn)
            raise

    def mark_job_failed(
        self, conn: sqlite3.Connection, job_id: str, error_code: str, *, tenant_id: str,
        outcome_unknown: bool = False, retryable: bool = False,
        error_details: Mapping[str, Any] | None = None, now: datetime | None = None,
    ) -> bool:
        """Transition a tenant-scoped active ('queued'/'running') job to failed and bump terminal_version."""
        _require_non_empty_texts((("tenant_id", tenant_id), ("job_id", job_id), ("error_code", error_code)))
        msg = (
            error_details.get("message")
            if isinstance(error_details, Mapping) and isinstance(error_details.get("message"), str)
            else f"Job failed with {error_code.strip()}"
        )
        error_json = _build_error_json(
            error_code, retryable=retryable, message=msg, outcome_unknown=outcome_unknown, details=error_details
        )
        _begin_immediate(conn)
        try:
            cur = conn.execute(
                f"UPDATE {self.table_name} SET status = 'failed', completed_at = ?, error_json = ?, "
                "outcome_unknown = ?, terminal_version = terminal_version + 1 "
                f"WHERE job_id = ? AND tenant_id = ? AND status IN ({_ACTIVE_PLACEHOLDERS})",
                (utc_now_iso(now), error_json, int(bool(outcome_unknown)), job_id, tenant_id, *ACTIVE_JOB_STATUSES),
            )
            conn.execute("COMMIT")
            return cur.rowcount > 0
        except BaseException:
            _safe_rollback(conn)
            raise
