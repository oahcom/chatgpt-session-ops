"""Durable account auth-unavailable quarantine persistence with bounded lock retry."""

from __future__ import annotations

import logging
import re
import sqlite3
import sys
import time

logger = logging.getLogger("src.session_ops.chatgpt_direct_client")

QUARANTINE_LOCK_RETRY_DELAYS: tuple[float, ...] = (0.05, 0.1, 0.2, 0.4, 0.8)
QUARANTINE_BUSY_TIMEOUT_MS: int = 250
QUARANTINE_MAX_BUDGET_S: float = 3.0

_ACCOUNT_ID_RE = re.compile(r"acct[1-9][0-9]*")

_UPSERT_AUTH_UNAVAILABLE_SQL = """INSERT INTO chatgpt_account_health(account,state,reason,updated_at)
   VALUES(?, 'auth_unavailable', ?, ?)
   ON CONFLICT(account) DO UPDATE SET
       state=CASE WHEN chatgpt_account_health.state='operator_disabled'
                  THEN chatgpt_account_health.state ELSE 'auth_unavailable' END,
       reason=CASE WHEN chatgpt_account_health.state='operator_disabled'
                   THEN chatgpt_account_health.reason ELSE excluded.reason END,
       updated_at=excluded.updated_at"""

_SELECT_ACCOUNT_STATE_SQL = "SELECT state FROM chatgpt_account_health WHERE account = ?"


def is_sqlite_lock_error(exc: BaseException) -> bool:
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    message = str(exc).lower()
    return "locked" in message or "busy" in message


def _attempt_busy_timeout_ms(deadline: float, default_ms: int, monotonic_fn) -> int:
    remaining_ms = int((deadline - monotonic_fn()) * 1000)
    if remaining_ms <= 0:
        return 1
    return min(default_ms, remaining_ms)


def _compute_retry_sleep(delay: float, deadline: float, monotonic_fn) -> float | None:
    remaining = deadline - monotonic_fn()
    if remaining <= 0.02:
        return None
    return min(delay, remaining)


def _write_auth_unavailable_once(
    client, account: str, reason: str, updated_at: str, *, busy_timeout_ms: int
) -> None:
    with client._connect() as conn:
        conn.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
        conn.execute(_UPSERT_AUTH_UNAVAILABLE_SQL, (account, reason, updated_at))


def is_account_durably_quarantined(
    client, account: str, *, busy_timeout_ms: int = QUARANTINE_BUSY_TIMEOUT_MS
) -> bool:
    try:
        with client._connect() as conn:
            conn.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
            row = conn.execute(_SELECT_ACCOUNT_STATE_SQL, (account,)).fetchone()
        return bool(
            row is not None
            and row["state"] in ("auth_unavailable", "operator_disabled")
        )
    except Exception:
        return False


def _verify_quarantined_or_reraise(
    client, account: str, reason: str, exc: Exception
) -> bool:
    if client._is_account_durably_quarantined(account):
        logger.warning(
            "chatgpt_account_auth_unavailable_write_locked_but_already_persisted "
            "account=%s reason=%s",
            account,
            reason,
        )
        return False
    raise exc


def _persist_auth_unavailable_with_retry(
    client,
    account: str,
    reason: str,
    updated_at: str,
    *,
    retry_delays: tuple[float, ...],
    max_budget_s: float,
    busy_timeout_ms: int,
    sleep_fn,
    monotonic_fn,
) -> bool:
    max_attempts = len(retry_delays) + 1
    deadline = monotonic_fn() + max_budget_s
    for attempt in range(max_attempts):
        timeout_ms = _attempt_busy_timeout_ms(deadline, busy_timeout_ms, monotonic_fn)
        try:
            _write_auth_unavailable_once(
                client, account, reason, updated_at, busy_timeout_ms=timeout_ms
            )
            return True
        except Exception as exc:
            if not client._is_sqlite_lock_error(exc):
                raise
            sleep_s = (
                _compute_retry_sleep(retry_delays[attempt], deadline, monotonic_fn)
                if attempt < len(retry_delays)
                else None
            )
            if sleep_s is None:
                return _verify_quarantined_or_reraise(client, account, reason, exc)
            logger.warning(
                "chatgpt_account_auth_unavailable_write_locked_retrying "
                "account=%s attempt=%d/%d delay_s=%.2f error=%s",
                account, attempt + 1, max_attempts, sleep_s, exc,
            )
            sleep_fn(sleep_s)
    return False


def _sync_rotation_unavailable(client, account: str, reason: str) -> None:
    try:
        rotation_reason = f"HTTP 401 auth_unavailable: {reason}"
        rotation = client._cli.mutate_rotation(
            lambda state: client._cli.mark_unavailable(state, account, rotation_reason)
        )
        if not isinstance(rotation, dict) or account not in rotation.get("unavailable", {}):
            logger.warning(
                "chatgpt_account_rotation_unavailable_sync_failed account=%s", account
            )
    except Exception:
        logger.warning(
            "chatgpt_account_rotation_unavailable_sync_failed account=%s",
            account,
            exc_info=True,
        )


def _record_credential_fingerprint(client, account: str) -> None:
    try:
        fp_info = client._credential_fingerprint_with_mtime(account)
    except Exception:
        fp_info = None
    if fp_info is not None:
        with client._auth_recovery_lock:
            client._auth_recovery_seen_fingerprints[account] = fp_info[0]


def _fail_closed_quarantine_storage(client, account: str, reason: str) -> None:
    # A 401 is authoritative. If the durable health transition cannot
    # be recorded, fail closed for all future account admissions.
    client._emergency_unavailable_accounts.add(account)
    client._quarantine_storage_failed = True
    try:
        client._persist_quarantine_fatal_marker(account, reason)
    except Exception:
        pass
    print(
        "CRITICAL: account auth failure could not be persisted; "
        "all subsequent ChatGPT account admissions are disabled",
        file=sys.stderr,
        flush=True,
    )


def mark_account_auth_unavailable(
    client, account: str, reason: str, *, now_fn, sleep_fn, monotonic_fn=time.monotonic
) -> bool:
    if not account or not _ACCOUNT_ID_RE.fullmatch(str(account)):
        return False
    updated_at = now_fn()
    retry_delays = getattr(client, "_QUARANTINE_LOCK_RETRY_DELAYS", QUARANTINE_LOCK_RETRY_DELAYS)
    max_budget_s = getattr(client, "_QUARANTINE_MAX_BUDGET_S", QUARANTINE_MAX_BUDGET_S)
    busy_timeout_ms = getattr(client, "_QUARANTINE_BUSY_TIMEOUT_MS", QUARANTINE_BUSY_TIMEOUT_MS)
    try:
        persisted = _persist_auth_unavailable_with_retry(
            client, account, reason, updated_at,
            retry_delays=retry_delays, max_budget_s=max_budget_s,
            busy_timeout_ms=busy_timeout_ms, sleep_fn=sleep_fn, monotonic_fn=monotonic_fn,
        )
        if persisted:
            logger.warning(
                "chatgpt_account_marked_auth_unavailable account=%s reason=%s",
                account, reason,
            )
        _sync_rotation_unavailable(client, account, reason)
        _record_credential_fingerprint(client, account)
        return True
    except Exception:
        _fail_closed_quarantine_storage(client, account, reason)
        return False
