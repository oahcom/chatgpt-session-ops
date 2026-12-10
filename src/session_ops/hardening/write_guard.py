from __future__ import annotations
import hashlib
import json
import logging
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping
DEFAULT_JOBS_TABLE = 'chatgpt_jobs'
DEFAULT_SEND_OPERATION = 'session.send'
ACTIVE_JOB_STATUSES: tuple[str, ...] = ('queued', 'running')
TERMINAL_JOB_STATUSES: tuple[str, ...] = ('succeeded', 'failed')
_ACTIVE_PLACEHOLDERS = ','.join(('?' for _ in ACTIVE_JOB_STATUSES))
_TABLE_NAME_RE = re.compile('^[A-Za-z_][A-Za-z0-9_]*$')
_MAX_ERROR_CODE_CHARS = 64
_LOGGER = logging.getLogger(__name__)

class _LoneSurrogateError(ValueError):
    pass

def _validate_table_name(table_name: str) -> str:
    if not isinstance(table_name, str) or not _TABLE_NAME_RE.fullmatch(table_name):
        raise ValueError(f'invalid SQLite table_name: {table_name!r}')
    return table_name

def _require_non_empty_texts(pairs: tuple[tuple[str, Any], ...]) -> None:
    for name, value in pairs:
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f'{name} must be a non-empty string')

def _normalize_utc(dt: datetime | None=None) -> datetime:
    current = dt if dt is not None else datetime.now(timezone.utc)
    return current.replace(tzinfo=timezone.utc) if current.tzinfo is None else current.astimezone(timezone.utc)

def utc_now_iso(now: datetime | None=None) -> str:
    return _normalize_utc(now).strftime('%Y-%m-%dT%H:%M:%SZ')

def parse_utc_iso(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(('Z', 'z')):
        text = text[:-1] + '+00:00'
    try:
        return _normalize_utc(datetime.fromisoformat(text))
    except ValueError:
        return None

def canonicalize_prompt_text(text: str) -> str:
    return text

def _encode_utf8_strict(text: str) -> bytes:
    try:
        return text.encode('utf-8')
    except UnicodeEncodeError as exc:
        raise _LoneSurrogateError('text contains invalid UTF-8 surrogate code points') from exc

def compute_prompt_sha256(prompt: str) -> str:
    return hashlib.sha256(_encode_utf8_strict(canonicalize_prompt_text(prompt))).hexdigest()

def _dumps_json_strict(payload: Mapping[str, Any]) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    _encode_utf8_strict(raw)
    return raw

def _fallback_error_json(safe):
    try:
        raw = json.dumps(safe, ensure_ascii=False, sort_keys=True, separators=(',', ':'), default=str)
    except ValueError:
        keys = ('code', 'retryable', 'message', 'outcome_unknown', 'receipt_durable', 'error_details_sanitized')
        raw = json.dumps({k: safe[k] for k in keys if k in safe}, ensure_ascii=False, sort_keys=True, separators=(',', ':'), default=str)
    return raw.encode('utf-8', errors='replace').decode('utf-8')

def _dumps_error_json_safe(payload: Mapping[str, Any]) -> str:
    try:
        return _dumps_json_strict(payload)
    except (ValueError, TypeError):
        safe = {str(k): v for k, v in payload.items()}
        safe.__setitem__('error_details_sanitized', True)
        return _fallback_error_json(safe)

def _build_error_json(code: str, *, retryable: bool, message: str, outcome_unknown: bool, details: Mapping[str, Any] | None=None) -> str:
    clean_code = code.strip()
    if not clean_code or len(clean_code) > _MAX_ERROR_CODE_CHARS:
        raise ValueError(f'error code must be 1..{_MAX_ERROR_CODE_CHARS} characters')
    payload: dict[str, Any] = dict(details) if details is not None else {}
    payload.update({'code': clean_code, 'retryable': bool(retryable) and (not bool(outcome_unknown)), 'message': message.strip() or clean_code, 'outcome_unknown': bool(outcome_unknown), 'receipt_durable': False})
    return _dumps_error_json_safe(payload)

def _extract_error_meta(error_json: str | None, outcome_unknown: bool) -> tuple[str, bool]:
    try:
        parsed = json.loads(error_json) if error_json else None
    except (TypeError, ValueError):
        return ('IDEMPOTENT_JOB_FAILED', False)
    if not isinstance(parsed, dict):
        return ('IDEMPOTENT_JOB_FAILED', False)
    raw_code = parsed.get('code') or parsed.get('error_code')
    code = raw_code if isinstance(raw_code, str) and raw_code.strip() else 'IDEMPOTENT_JOB_FAILED'
    return (code, bool(parsed.get('retryable', False)) and (not outcome_unknown))

def _begin_immediate(conn: sqlite3.Connection) -> None:
    if conn.in_transaction:
        raise sqlite3.OperationalError('cannot start BEGIN IMMEDIATE: connection already has an active transaction')
    conn.execute('BEGIN IMMEDIATE')

def _safe_rollback(conn: sqlite3.Connection) -> None:
    if not conn.in_transaction:
        return
    try:
        conn.execute('ROLLBACK')
    except sqlite3.Error as exc:
        _LOGGER.warning('SQLite rollback failed while handling exception: %s', exc)

@dataclass(frozen=True)
class SendGuardDecision:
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

def _make_decision(ok: bool, error_code: str | None=None, *, retryable: bool=False, job_id: str | None=None, active_ids: tuple[str, ...]=(), prompt_sha256: str | None=None, idempotent_replay: bool=False, unknown_ids: tuple[str, ...]=()) -> SendGuardDecision:
    return SendGuardDecision(ok=ok, error_code=error_code, retryable=retryable, job_id=job_id, unresolved_job_count=len(active_ids), active_job_ids=active_ids, prompt_sha256=prompt_sha256, idempotent_replay=idempotent_replay, has_unresolved_outcome_unknown=bool(unknown_ids), outcome_unknown_job_ids=unknown_ids)

def _check_owner(conn: sqlite3.Connection, tid: str, pid: str, conv: str, req_acct: str | None, args: Mapping[str, Any] | None) -> SendGuardDecision | None:
    row = conn.execute('SELECT account FROM chatgpt_session_owners WHERE conversation_id=? AND tenant_id=? AND principal_id=?', (conv, tid, pid)).fetchone()
    if row is None:
        conn.execute('ROLLBACK')
        return _make_decision(False, 'NOT_FOUND')
    arg_acct = args.get('account') if isinstance(args, Mapping) else None
    accts = [a for a in (req_acct, arg_acct) if a is not None]
    if (len(accts) == 2 and accts[0] != accts[1]) or any(a not in ('auto', row[0]) for a in accts):
        conn.execute('ROLLBACK')
        return _make_decision(False, 'CONFLICT')
    return None

class SessionWriteGuard:

    def __init__(self, table_name: str=DEFAULT_JOBS_TABLE, *, stale_lease_seconds: int=900) -> None:
        self.table_name = _validate_table_name(table_name)
        if isinstance(stale_lease_seconds, bool) or not isinstance(stale_lease_seconds, int) or stale_lease_seconds <= 0:
            raise ValueError('stale_lease_seconds must be a positive integer')
        self.stale_lease_seconds = stale_lease_seconds

    def _prepare_send_payload(self, texts: tuple[str | None, ...], prompt: str, arguments: Mapping[str, Any] | None) -> tuple[str, str, str]:
        for val in texts:
            if isinstance(val, str) and val:
                _encode_utf8_strict(val)
        prompt_hash = compute_prompt_sha256(prompt)
        request = dict(arguments or {})
        request.update(prompt=prompt, conversation_id=texts[2])
        request.setdefault('account', texts[6] or 'auto')
        payload_hash = hashlib.sha256(_encode_utf8_strict(_dumps_json_strict({'operation': texts[5], 'arguments': request}))).hexdigest()
        return (prompt_hash, _dumps_json_strict(request), payload_hash)

    def _fetch_unknown_ids(self, conn: sqlite3.Connection, tid: str, conv: str) -> tuple[str, ...]:
        rows = conn.execute(f"SELECT job_id FROM {self.table_name} WHERE tenant_id=? AND conversation_id=? AND status='failed' AND outcome_unknown=1 ORDER BY created_at ASC,job_id ASC", (tid, conv)).fetchall()
        return tuple(str(r[0]) for r in rows)

    def _check_idempotent_replay(self, conn: sqlite3.Connection, tid: str, pid: str, op: str, key: str, conv: str, ph: str, payh: str, unk: tuple[str, ...]) -> SendGuardDecision | None:
        row = conn.execute(f'SELECT job_id,operation,conversation_id,status,error_json,outcome_unknown,payload_hash FROM {self.table_name} WHERE tenant_id=? AND principal_id=? AND idempotency_key=?', (tid, pid, key)).fetchone()
        if row is None:
            return None
        jid, eop, econv, est = str(row[0]), row[1], row[2], str(row[3])
        conn.execute('ROLLBACK')
        if eop != op or econv != conv or row[6] != payh:
            return _make_decision(False, 'CONFLICT', job_id=jid, prompt_sha256=ph, unknown_ids=unk)
        if est == 'failed':
            code, retr = _extract_error_meta(row[4], bool(row[5]))
            return _make_decision(False, code, retryable=retr, job_id=jid, prompt_sha256=ph, idempotent_replay=True, unknown_ids=unk or ((jid,) if bool(row[5]) else ()))
        return _make_decision(True, job_id=jid, prompt_sha256=ph, idempotent_replay=True, unknown_ids=unk)

    def _expire_stale_leases(self, conn: sqlite3.Connection, tid: str, conv: str, ts: str, cutoff: datetime) -> tuple[bool, bool]:
        rows = conn.execute(f'SELECT job_id,status,terminal_version,created_at,started_at FROM {self.table_name} WHERE tenant_id=? AND conversation_id=? AND status IN ({_ACTIVE_PLACEHOLDERS}) ORDER BY created_at ASC,job_id ASC', (tid, conv, *ACTIVE_JOB_STATUSES)).fetchall()
        rec_any = rec_run = False
        for r in rows:
            st = str(r[1])
            dt = parse_utc_iso(r[3] if st == 'queued' else r[4] if r[4] is not None else r[3])
            if dt is None or dt > cutoff:
                continue
            run = st == 'running'
            ej = _build_error_json('STALE_JOB_LEASE_EXPIRED', retryable=not run, outcome_unknown=run, message='Stale running job lease expired; outcome unknown' if run else 'Stale queued job lease expired')
            cur = conn.execute(f"UPDATE {self.table_name} SET status='failed',completed_at=?,error_json=?,outcome_unknown=?,terminal_version=terminal_version+1 WHERE job_id=? AND tenant_id=? AND conversation_id=? AND status=? AND terminal_version=?", (ts, ej, int(run), r[0], tid, conv, st, int(r[2])))
            rec_any = rec_any or cur.rowcount > 0
            rec_run = rec_run or (cur.rowcount > 0 and run)
        return (rec_any, rec_run)

    def acquire_send(self, conn: sqlite3.Connection, tenant_id: str, principal_id: str, conversation_id: str, job_id: str, prompt: str, idempotency_key: str, *, operation: str=DEFAULT_SEND_OPERATION, requested_account: str | None=None, resolved_account: str | None=None, prompt_path: str | None=None, arguments: Mapping[str, Any] | None=None, block_on_outcome_unknown: bool=True, now: datetime | None=None) -> SendGuardDecision:
        _require_non_empty_texts((('tenant_id', tenant_id), ('principal_id', principal_id), ('conversation_id', conversation_id), ('job_id', job_id), ('idempotency_key', idempotency_key), ('operation', operation)))
        current_dt = _normalize_utc(now)
        timestamp = current_dt.strftime('%Y-%m-%dT%H:%M:%SZ')
        try:
            prompt_hash, arguments_json, payload_hash = self._prepare_send_payload((tenant_id, principal_id, conversation_id, job_id, idempotency_key, operation, requested_account, resolved_account, prompt_path), prompt, arguments)
        except _LoneSurrogateError:
            return _make_decision(False, 'INVALID_UTF8_SURROGATE')
        _begin_immediate(conn)
        try:
            denied = _check_owner(conn, tenant_id, principal_id, conversation_id, requested_account, arguments)
            if denied is not None:
                return denied
            unknown_ids = self._fetch_unknown_ids(conn, tenant_id, conversation_id)
            replay = self._check_idempotent_replay(conn, tenant_id, principal_id, operation, idempotency_key, conversation_id, prompt_hash, payload_hash, unknown_ids)
            if replay is not None:
                return replay
            recovered_any, recovered_running = self._expire_stale_leases(conn, tenant_id, conversation_id, timestamp, current_dt - timedelta(seconds=self.stale_lease_seconds))
            if recovered_running:
                unknown_ids = self._fetch_unknown_ids(conn, tenant_id, conversation_id)
            active_rows = conn.execute(f'SELECT job_id FROM {self.table_name} WHERE tenant_id = ? AND conversation_id = ? AND status IN ({_ACTIVE_PLACEHOLDERS}) ORDER BY created_at ASC, job_id ASC', (tenant_id, conversation_id, *ACTIVE_JOB_STATUSES)).fetchall()
            if active_rows:
                conn.execute('COMMIT' if recovered_any else 'ROLLBACK')
                return _make_decision(False, 'SESSION_BUSY', retryable=True, active_ids=tuple((str(r[0]) for r in active_rows)), unknown_ids=unknown_ids)
            if block_on_outcome_unknown and unknown_ids:
                conn.execute('COMMIT' if recovered_any else 'ROLLBACK')
                return _make_decision(False, 'OUTCOME_UNKNOWN_BLOCKED', unknown_ids=unknown_ids)
            conn.execute(f"INSERT INTO {self.table_name} (job_id, tenant_id, principal_id, operation, idempotency_key, status, conversation_id, requested_account, resolved_account, prompt_path, created_at, started_at, completed_at, result_json, error_json, outcome_unknown, terminal_version, arguments_json, payload_hash) VALUES (?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?, NULL, NULL, NULL, NULL, 0, 0, ?, ?)", (job_id, tenant_id, principal_id, operation, idempotency_key, conversation_id, requested_account, resolved_account, prompt_path, timestamp, arguments_json, payload_hash))
            conn.execute('COMMIT')
            return _make_decision(True, job_id=job_id, prompt_sha256=prompt_hash, unknown_ids=unknown_ids)
        except BaseException:
            _safe_rollback(conn)
            raise

    def mark_job_failed(self, conn: sqlite3.Connection, job_id: str, error_code: str, *, tenant_id: str, outcome_unknown: bool=False, retryable: bool=False, error_details: Mapping[str, Any] | None=None, now: datetime | None=None) -> bool:
        _require_non_empty_texts((('tenant_id', tenant_id), ('job_id', job_id), ('error_code', error_code)))
        msg = error_details.get('message') if isinstance(error_details, Mapping) and isinstance(error_details.get('message'), str) else f'Job failed with {error_code.strip()}'
        error_json = _build_error_json(error_code, retryable=retryable, message=msg, outcome_unknown=outcome_unknown, details=error_details)
        _begin_immediate(conn)
        try:
            cur = conn.execute(f"UPDATE {self.table_name} SET status = 'failed', completed_at = ?, error_json = ?, outcome_unknown = ?, terminal_version = terminal_version + 1 WHERE job_id = ? AND tenant_id = ? AND status IN ({_ACTIVE_PLACEHOLDERS})", (utc_now_iso(now), error_json, int(bool(outcome_unknown)), job_id, tenant_id, *ACTIVE_JOB_STATUSES))
            conn.execute('COMMIT')
            return cur.rowcount > 0
        except BaseException:
            _safe_rollback(conn)
            raise
