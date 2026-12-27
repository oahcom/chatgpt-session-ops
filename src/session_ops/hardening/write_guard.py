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
_JKW: dict[str, Any] = {'ensure_ascii': False, 'sort_keys': True, 'separators': (',', ':')}
_ERR_IDEM = 'IDEMPOTENT_JOB_FAILED'

class _LoneSurrogateError(ValueError):
    pass

def _validate_table_name(name: str) -> str:
    if not isinstance(name, str) or not _TABLE_NAME_RE.fullmatch(name):
        raise ValueError(f'invalid table_name: {name!r}')
    return name

def _require_non_empty_texts(pairs: tuple[tuple[str, Any], ...]) -> None:
    for k, v in pairs:
        if not isinstance(v, str) or not v.strip():
            raise ValueError(f'{k} must be a non-empty string')

def _normalize_utc(dt: datetime | None=None) -> datetime:
    c = dt if dt is not None else datetime.now(timezone.utc)
    return c.replace(tzinfo=timezone.utc) if c.tzinfo is None else c.astimezone(timezone.utc)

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
        raise _LoneSurrogateError('invalid UTF-8 surrogate') from exc

def compute_prompt_sha256(prompt: str) -> str:
    return hashlib.sha256(_encode_utf8_strict(canonicalize_prompt_text(prompt))).hexdigest()

def _dumps_json_strict(payload: Mapping[str, Any]) -> str:
    raw = json.dumps(payload, **_JKW)
    _encode_utf8_strict(raw)
    return raw

def _fallback_error_json(safe):
    try:
        raw = json.dumps(safe, **_JKW, default=str)
    except ValueError:
        keys = ('code', 'retryable', 'message', 'outcome_unknown', 'receipt_durable', 'error_details_sanitized')
        raw = json.dumps({k: safe[k] for k in keys if k in safe}, **_JKW, default=str)
    return raw.encode('utf-8', errors='replace').decode('utf-8')

def _dumps_error_json_safe(payload: Mapping[str, Any]) -> str:
    try:
        return _dumps_json_strict(payload)
    except (ValueError, TypeError):
        safe = {str(k): v for k, v in payload.items()}
        safe.__setitem__('error_details_sanitized', True)
        return _fallback_error_json(safe)

def _build_error_json(code: str, *, retryable: bool, message: str, outcome_unknown: bool, details: Mapping[str, Any] | None=None) -> str:
    cc = code.strip()
    if not cc or len(cc) > _MAX_ERROR_CODE_CHARS:
        raise ValueError(f'error code len must be 1..{_MAX_ERROR_CODE_CHARS}')
    p: dict[str, Any] = dict(details) if details is not None else {}
    p.update(code=cc, retryable=bool(retryable) and not outcome_unknown, message=message.strip() or cc, outcome_unknown=bool(outcome_unknown), receipt_durable=False)
    return _dumps_error_json_safe(p)

def _extract_error_meta(ej: str | None, unk: bool) -> tuple[str, bool]:
    try:
        p = json.loads(ej) if ej else None
    except (TypeError, ValueError):
        return (_ERR_IDEM, False)
    if not isinstance(p, dict):
        return (_ERR_IDEM, False)
    rc = p.get('code') or p.get('error_code')
    return (rc if isinstance(rc, str) and rc.strip() else _ERR_IDEM, bool(p.get('retryable', False)) and not unk)

def _begin_immediate(conn: sqlite3.Connection) -> None:
    if conn.in_transaction:
        raise sqlite3.OperationalError('connection already in transaction')
    conn.execute('BEGIN IMMEDIATE')

def _safe_rollback(conn: sqlite3.Connection) -> None:
    if not conn.in_transaction:
        return
    try:
        conn.execute('ROLLBACK')
    except sqlite3.Error as exc:
        _LOGGER.warning('SQLite rollback failed: %s', exc)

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

def _dec(ok: bool, code: str | None=None, *, retr: bool=False, jid: str | None=None, act: tuple[str, ...]=(), ph: str | None=None, rep: bool=False, unk: tuple[str, ...]=()) -> SendGuardDecision:
    return SendGuardDecision(ok=ok, error_code=code, retryable=retr, job_id=jid, unresolved_job_count=len(act), active_job_ids=act, prompt_sha256=ph, idempotent_replay=rep, has_unresolved_outcome_unknown=bool(unk), outcome_unknown_job_ids=unk)

def _check_owner(conn: sqlite3.Connection, tid: str, pid: str, conv: str, prompt: str, req_acct: str | None, res_acct: str | None, args: Mapping[str, Any] | None) -> SendGuardDecision | None:
    row = conn.execute('SELECT account FROM chatgpt_session_owners WHERE conversation_id=? AND tenant_id=? AND principal_id=?', (conv, tid, pid)).fetchone()
    if row is None:
        _safe_rollback(conn)
        return _dec(False, 'NOT_FOUND')
    owner = row[0] if isinstance(row[0], str) else ''
    if not owner.strip() or owner == 'auto' or res_acct not in (None, owner):
        _safe_rollback(conn)
        return _dec(False, 'CONFLICT')
    is_m = isinstance(args, Mapping)
    arg_acct = args.get('account') if is_m else None
    bad_arg = is_m and (('prompt' in args and args['prompt'] != prompt) or ('conversation_id' in args and args['conversation_id'] != conv))
    bad_pair = req_acct not in (None, arg_acct) and arg_acct is not None
    if bad_arg or bad_pair or any(a not in (None, 'auto', owner) for a in (req_acct, arg_acct)):
        _safe_rollback(conn)
        return _dec(False, 'CONFLICT')
    return None

class SessionWriteGuard:

    def __init__(self, table_name: str=DEFAULT_JOBS_TABLE, *, stale_lease_seconds: int=900) -> None:
        self.table_name = _validate_table_name(table_name)
        if isinstance(stale_lease_seconds, bool) or not isinstance(stale_lease_seconds, int) or stale_lease_seconds <= 0:
            raise ValueError('stale_lease_seconds must be a positive integer')
        self.stale_lease_seconds = stale_lease_seconds

    def _prepare_send_payload(self, texts: tuple[str | None, ...], prompt: str, args: Mapping[str, Any] | None) -> tuple[str, str, str]:
        for val in texts:
            if isinstance(val, str) and val:
                _encode_utf8_strict(val)
        ph = compute_prompt_sha256(prompt)
        req = dict(args or {})
        req.update(prompt=prompt, conversation_id=texts[2])
        if req.get('account') is None:
            req['account'] = texts[6] or 'auto'
        payh = hashlib.sha256(_encode_utf8_strict(_dumps_json_strict({'operation': texts[5], 'arguments': req}))).hexdigest()
        return (ph, _dumps_json_strict(req), payh)

    def _fetch_unknown_ids(self, conn: sqlite3.Connection, tid: str, conv: str) -> tuple[str, ...]:
        rows = conn.execute(f"SELECT job_id FROM {self.table_name} WHERE tenant_id=? AND conversation_id=? AND status='failed' AND outcome_unknown=1 ORDER BY created_at ASC,job_id ASC", (tid, conv)).fetchall()
        return tuple(str(r[0]) for r in rows)

    def _check_idempotent_replay(self, conn: sqlite3.Connection, tid: str, pid: str, op: str, key: str, conv: str, ph: str, payh: str, unk: tuple[str, ...]) -> SendGuardDecision | None:
        rows = conn.execute(f'SELECT job_id,operation,conversation_id,status,error_json,outcome_unknown,payload_hash FROM {self.table_name} WHERE tenant_id=? AND principal_id=? AND idempotency_key=?', (tid, pid, key)).fetchall()
        if not rows:
            return None
        if len(rows) > 1:
            _safe_rollback(conn)
            return _dec(False, 'CONFLICT', ph=ph, unk=unk)
        row = rows[0]
        jid, eop, econv, est = str(row[0]), row[1], row[2], str(row[3])
        _safe_rollback(conn)
        if eop != op or econv != conv or row[6] != payh:
            return _dec(False, 'CONFLICT', jid=jid, ph=ph, unk=unk)
        if est == 'failed':
            code, retr = _extract_error_meta(row[4], bool(row[5]))
            return _dec(False, code, retr=retr, jid=jid, ph=ph, rep=True, unk=unk or ((jid,) if bool(row[5]) else ()))
        return _dec(True, jid=jid, ph=ph, rep=True, unk=unk)

    def _expire_stale_leases(self, conn: sqlite3.Connection, tid: str, conv: str, ts: str, cutoff: datetime) -> tuple[bool, bool]:
        rows = conn.execute(f'SELECT job_id,status,terminal_version,created_at,started_at FROM {self.table_name} WHERE tenant_id=? AND conversation_id=? AND status IN ({_ACTIVE_PLACEHOLDERS}) ORDER BY created_at ASC,job_id ASC', (tid, conv, *ACTIVE_JOB_STATUSES)).fetchall()
        rec_any = rec_run = False
        for r in rows:
            st = str(r[1])
            dt = parse_utc_iso(r[3]) if st == 'queued' else (parse_utc_iso(r[4]) or parse_utc_iso(r[3]))
            if dt is None or dt > cutoff:
                continue
            run = st == 'running'
            ej = _build_error_json('STALE_JOB_LEASE_EXPIRED', retryable=not run, outcome_unknown=run, message=f"Stale {'running' if run else 'queued'} job lease expired")
            cur = conn.execute(f"UPDATE {self.table_name} SET status='failed',completed_at=?,error_json=?,outcome_unknown=?,terminal_version=terminal_version+1 WHERE job_id=? AND tenant_id=? AND conversation_id=? AND status=? AND terminal_version=?", (ts, ej, int(run), r[0], tid, conv, st, int(r[2])))
            rec_any = rec_any or cur.rowcount > 0
            rec_run = rec_run or (cur.rowcount > 0 and run)
        return (rec_any, rec_run)

    def acquire_send(self, conn: sqlite3.Connection, tenant_id: str, principal_id: str, conversation_id: str, job_id: str, prompt: str, idempotency_key: str, *, operation: str=DEFAULT_SEND_OPERATION, requested_account: str | None=None, resolved_account: str | None=None, prompt_path: str | None=None, arguments: Mapping[str, Any] | None=None, block_on_outcome_unknown: bool=True, now: datetime | None=None) -> SendGuardDecision:
        _require_non_empty_texts((('tenant_id', tenant_id), ('principal_id', principal_id), ('conversation_id', conversation_id), ('job_id', job_id), ('prompt', prompt), ('idempotency_key', idempotency_key), ('operation', operation)))
        dt = _normalize_utc(now)
        ts = dt.strftime('%Y-%m-%dT%H:%M:%SZ')
        try:
            ph, ajson, payh = self._prepare_send_payload((tenant_id, principal_id, conversation_id, job_id, idempotency_key, operation, requested_account, resolved_account, prompt_path), prompt, arguments)
        except _LoneSurrogateError:
            return _dec(False, 'INVALID_UTF8_SURROGATE')
        _begin_immediate(conn)
        try:
            denied = _check_owner(conn, tenant_id, principal_id, conversation_id, prompt, requested_account, resolved_account, arguments)
            if denied is not None:
                return denied
            unk = self._fetch_unknown_ids(conn, tenant_id, conversation_id)
            replay = self._check_idempotent_replay(conn, tenant_id, principal_id, operation, idempotency_key, conversation_id, ph, payh, unk)
            if replay is not None:
                return replay
            rec_a, rec_r = self._expire_stale_leases(conn, tenant_id, conversation_id, ts, dt - timedelta(seconds=self.stale_lease_seconds))
            if rec_r:
                unk = self._fetch_unknown_ids(conn, tenant_id, conversation_id)
            act = conn.execute(f'SELECT job_id FROM {self.table_name} WHERE tenant_id=? AND conversation_id=? AND status IN ({_ACTIVE_PLACEHOLDERS}) ORDER BY created_at ASC,job_id ASC', (tenant_id, conversation_id, *ACTIVE_JOB_STATUSES)).fetchall()
            if act:
                conn.execute('COMMIT') if rec_a else _safe_rollback(conn)
                return _dec(False, 'SESSION_BUSY', retr=True, act=tuple(str(r[0]) for r in act), unk=unk)
            if block_on_outcome_unknown and unk:
                conn.execute('COMMIT') if rec_a else _safe_rollback(conn)
                return _dec(False, 'OUTCOME_UNKNOWN_BLOCKED', unk=unk)
            try:
                conn.execute(f"INSERT INTO {self.table_name}(job_id,tenant_id,principal_id,operation,idempotency_key,status,conversation_id,requested_account,resolved_account,prompt_path,created_at,started_at,completed_at,result_json,error_json,outcome_unknown,terminal_version,arguments_json,payload_hash)VALUES(?,?,?,?,?,'queued',?,?,?,?,?,NULL,NULL,NULL,NULL,0,0,?,?)", (job_id, tenant_id, principal_id, operation, idempotency_key, conversation_id, requested_account, resolved_account, prompt_path, ts, ajson, payh))
            except sqlite3.IntegrityError:
                conn.execute('COMMIT') if rec_a else _safe_rollback(conn)
                return _dec(False, 'CONFLICT', ph=ph, unk=unk)
            conn.execute('COMMIT')
            return _dec(True, jid=job_id, ph=ph, unk=unk)
        except BaseException:
            _safe_rollback(conn)
            raise

    def mark_job_failed(self, conn: sqlite3.Connection, job_id: str, error_code: str, *, tenant_id: str, outcome_unknown: bool=False, retryable: bool=False, error_details: Mapping[str, Any] | None=None, now: datetime | None=None) -> bool:
        _require_non_empty_texts((('tenant_id', tenant_id), ('job_id', job_id), ('error_code', error_code)))
        msg = error_details.get('message') if isinstance(error_details, Mapping) and isinstance(error_details.get('message'), str) else f'Job failed with {error_code.strip()}'
        ej = _build_error_json(error_code, retryable=retryable, message=msg, outcome_unknown=outcome_unknown, details=error_details)
        _begin_immediate(conn)
        try:
            cur = conn.execute(f"UPDATE {self.table_name} SET status='failed',completed_at=?,error_json=?,outcome_unknown=?,terminal_version=terminal_version+1 WHERE job_id=? AND tenant_id=? AND status IN ({_ACTIVE_PLACEHOLDERS})", (utc_now_iso(now), ej, int(bool(outcome_unknown)), job_id, tenant_id, *ACTIVE_JOB_STATUSES))
            conn.execute('COMMIT')
            return cur.rowcount > 0
        except BaseException:
            _safe_rollback(conn)
            raise
