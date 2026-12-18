"""Receipt persistence, consumer identities, and ownership helpers."""

from __future__ import annotations
import hashlib
import json
import logging
import re
import sqlite3
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Mapping


logger = logging.getLogger(__name__)
DEFAULT_CONSUMER_ID = "so.work-item-completion.v1"
CONSUMABLE_EVENT_NAMES = frozenset({"chatgpt.work_item.completed"})
GITHUB_WAKEUP_CONSUMER_ID = "so.github-work-item-wakeup.v1"
GITHUB_CHECK_CONCLUSIONS = frozenset(
    {"failure", "timed_out", "action_required", "success"}
)
GITHUB_REVIEW_STATES = frozenset({"approved", "changes_requested"})
COMPLETION_PROMPT = (
    "A linked WorkItem has been marked complete. "
    "Review the current session context and provide a concise completion "
    "acknowledgement with any immediately relevant next steps."
)
GITHUB_CHECK_PROMPT = (
    "A GitHub check suite completed for WorkItem {work_item_id}. "
    "Repository: {repository_full_name}; pull request: {pull_request_number}; "
    "event: {event_type}; conclusion: {conclusion}; head SHA: {head_sha}. "
    "Review the current session context and determine the appropriate next step."
)
GITHUB_REVIEW_PROMPT = (
    "A GitHub pull request review was submitted for WorkItem {work_item_id}. "
    "Repository: {repository_full_name}; pull request: {pull_request_number}; "
    "event: {event_type}; review state: {review_state}. "
    "Review the current session context and determine the appropriate next step."
)
RECEIPT_TABLE = "so_event_consumer_receipts"
GITHUB_COALESCING_TABLE = "so_github_wakeup_coalescing"
RETRY_INITIAL_SECONDS = 5.0
RETRY_MAX_SECONDS = 300.0
class ReceiptIdentityMismatch(RuntimeError):
    """Persisted receipt identity differs from authoritative outbox identity."""
EnqueueLocked = Callable[..., dict[str, Any]]
@dataclass(frozen=True)
class ConsumerIdentity:
    """Internal event-consumer identity; deliberately not an AuthContext."""

    tenant_id: str
    principal_id: str
    consumer_id: str = DEFAULT_CONSUMER_ID

    @classmethod
    def from_event_outbox(
        cls, event: Mapping[str, Any], *, consumer_id: str = DEFAULT_CONSUMER_ID
    ) -> "ConsumerIdentity":
        tenant_id = event["tenant_id"]
        principal_id = event["principal_id"]
        if not isinstance(tenant_id, str) or not tenant_id:
            raise ValueError("event_outbox tenant_id must be a non-empty string")
        if not isinstance(principal_id, str) or not principal_id:
            raise ValueError("event_outbox principal_id must be a non-empty string")
        return cls(
            tenant_id=tenant_id,
            principal_id=principal_id,
            consumer_id=consumer_id,
        )
def make_idempotency_key(event_id: str, consumer_id: str = DEFAULT_CONSUMER_ID) -> str:
    """Return a deterministic UUID with UUIDv4 version and variant bits."""
    digest = bytearray(
        hashlib.sha256((event_id + consumer_id).encode("utf-8")).digest()[:16]
    )
    digest[6] = (digest[6] & 0x0F) | 0x40
    digest[8] = (digest[8] & 0x3F) | 0x80
    return str(uuid.UUID(bytes=bytes(digest)))
def ensure_receipt_schema(conn: sqlite3.Connection) -> None:
    """Create the receipt table inside the caller's transaction."""
    conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {RECEIPT_TABLE} (
            event_id TEXT NOT NULL,
            consumer_id TEXT NOT NULL,
            tenant_id TEXT NOT NULL,
            principal_id TEXT NOT NULL,
            state TEXT NOT NULL
                CHECK (state IN ('enqueued', 'skipped', 'retryable', 'failed', 'dead')),
            idempotency_key TEXT NOT NULL,
            job_id TEXT,
            detail TEXT,
            attempt_count INTEGER NOT NULL DEFAULT 0 CHECK(attempt_count >= 0),
            next_attempt_at REAL,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            PRIMARY KEY (event_id, consumer_id)
        )
        """
    )
    columns = {row[1] for row in conn.execute(f"PRAGMA table_info({RECEIPT_TABLE})")}
    schema_row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
        (RECEIPT_TABLE,),
    ).fetchone()
    if schema_row is not None and "'dead'" not in str(schema_row[0]):
        # Existing installations have a CHECK constraint without the
        # terminal "dead" state. Rebuild in-place while preserving receipts.
        legacy_table = RECEIPT_TABLE + "_legacy"
        conn.execute(f"ALTER TABLE {RECEIPT_TABLE} RENAME TO {legacy_table}")
        conn.execute(
            f"""
            CREATE TABLE {RECEIPT_TABLE} (
                event_id TEXT NOT NULL,
                consumer_id TEXT NOT NULL,
                tenant_id TEXT NOT NULL,
                principal_id TEXT NOT NULL,
                state TEXT NOT NULL
                    CHECK (state IN ('enqueued', 'skipped', 'retryable', 'failed', 'dead')),
                idempotency_key TEXT NOT NULL,
                job_id TEXT,
                detail TEXT,
                attempt_count INTEGER NOT NULL DEFAULT 0 CHECK(attempt_count >= 0),
                next_attempt_at REAL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                PRIMARY KEY (event_id, consumer_id)
            )
            """
        )
        legacy_columns = {
            row[1] for row in conn.execute(f"PRAGMA table_info({legacy_table})")
        }
        copy_columns = [
            name for name in (
                "event_id", "consumer_id", "tenant_id", "principal_id", "state",
                "idempotency_key", "job_id", "detail", "attempt_count",
                "next_attempt_at", "created_at", "updated_at",
            )
            if name in legacy_columns
        ]
        names = ",".join(copy_columns)
        conn.execute(
            f"INSERT INTO {RECEIPT_TABLE} ({names}) "
            f"SELECT {names} FROM {legacy_table}"
        )
        conn.execute(f"DROP TABLE {legacy_table}")
        columns = {
            row[1] for row in conn.execute(f"PRAGMA table_info({RECEIPT_TABLE})")
        }
    if "attempt_count" not in columns:
        conn.execute(f"ALTER TABLE {RECEIPT_TABLE} ADD COLUMN attempt_count INTEGER NOT NULL DEFAULT 0")
    if "next_attempt_at" not in columns:
        conn.execute(f"ALTER TABLE {RECEIPT_TABLE} ADD COLUMN next_attempt_at REAL")
    conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {GITHUB_COALESCING_TABLE} (
            coalescing_key TEXT PRIMARY KEY,
            event_id TEXT NOT NULL,
            tenant_id TEXT NOT NULL,
            principal_id TEXT NOT NULL,
            state TEXT NOT NULL CHECK (
                state IN ('pending', 'enqueued', 'retryable', 'skipped', 'dead')
            ),
            idempotency_key TEXT NOT NULL,
            job_id TEXT,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )
        """
    )
    # Legacy retryable rows with no schedule receive a one-time persisted delay.
    conn.execute(
        f"UPDATE {RECEIPT_TABLE} SET attempt_count=MAX(attempt_count,1), "
        "next_attempt_at=COALESCE(next_attempt_at, updated_at + ?) "
        "WHERE state='retryable' AND next_attempt_at IS NULL",
        (RETRY_INITIAL_SECONDS,),
    )
def _row_value(row: Mapping[str, Any], key: str) -> Any:
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return None
def _receipt_dict(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "event_id": row["event_id"],
        "consumer_id": row["consumer_id"],
        "tenant_id": row["tenant_id"],
        "principal_id": row["principal_id"],
        "state": row["state"],
        "idempotency_key": row["idempotency_key"],
        "job_id": row["job_id"],
        "detail": row["detail"],
        "attempt_count": row["attempt_count"] if "attempt_count" in row.keys() else 0,
        "next_attempt_at": row["next_attempt_at"] if "next_attempt_at" in row.keys() else None,
    }
def _save_receipt(
    conn: sqlite3.Connection,
    *,
    event_id: str,
    identity: ConsumerIdentity,
    state: str,
    idempotency_key: str,
    job_id: str | None = None,
    detail: str | None = None,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    now = float(clock())
    prior = conn.execute(
        f"SELECT tenant_id,principal_id,attempt_count,idempotency_key,job_id FROM {RECEIPT_TABLE} "
        "WHERE event_id=? AND consumer_id=?", (event_id, identity.consumer_id)
    ).fetchone()
    if prior is not None and (prior["tenant_id"] != identity.tenant_id or prior["principal_id"] != identity.principal_id):
        logger.error("event_consumer_receipt_identity_mismatch event_id=%s consumer_id=%s", event_id, identity.consumer_id)
        raise ReceiptIdentityMismatch("receipt identity does not match authoritative event_outbox identity")
    if prior is not None:
        for field, proposed in (("job_id", job_id), ("idempotency_key", idempotency_key)):
            persisted = prior[field]
            if persisted is not None and proposed is not None and persisted != proposed:
                logger.error(
                    "event_consumer_receipt_correlation_mismatch event_id=%s consumer_id=%s field=%s",
                    event_id, identity.consumer_id, field,
                )
                raise ReceiptIdentityMismatch(
                    f"receipt {field} does not match its established event correlation"
                )
    attempts = int(prior["attempt_count"] or 0) if prior is not None else 0
    if state == "retryable":
        attempts += 1
        delay = min(RETRY_INITIAL_SECONDS * (2 ** min(attempts - 1, 16)), RETRY_MAX_SECONDS)
        next_attempt_at = now + delay
    else:
        next_attempt_at = None
    conn.execute(
        f"""
        INSERT INTO {RECEIPT_TABLE} (
            event_id, consumer_id, tenant_id, principal_id,
            state, idempotency_key, job_id, detail, attempt_count, next_attempt_at, created_at, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(event_id, consumer_id) DO UPDATE SET
            state = excluded.state,
            idempotency_key = COALESCE({RECEIPT_TABLE}.idempotency_key, excluded.idempotency_key),
            job_id = COALESCE({RECEIPT_TABLE}.job_id, excluded.job_id),
            detail = excluded.detail,
            attempt_count = excluded.attempt_count,
            next_attempt_at = excluded.next_attempt_at,
            updated_at = excluded.updated_at
        """,
        (
            event_id,
            identity.consumer_id,
            identity.tenant_id,
            identity.principal_id,
            state,
            idempotency_key,
            job_id,
            detail,
            attempts,
            next_attempt_at,
            now,
            now,
        ),
    )
    row = conn.execute(
        f"""
        SELECT event_id, consumer_id, tenant_id, principal_id,
               state, idempotency_key, job_id, detail, attempt_count, next_attempt_at
        FROM {RECEIPT_TABLE}
        WHERE event_id = ? AND consumer_id = ?
        """,
        (event_id, identity.consumer_id),
    ).fetchone()
    return _receipt_dict(row)
def _mark_reconciliation_blocked_if_needed(
    conn: sqlite3.Connection,
    event_id: str,
    identity: ConsumerIdentity,
    receipt: dict[str, Any],
    now: float,
) -> None:
    if receipt["state"] != "enqueued" or not receipt["job_id"]:
        return
    has_jobs = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chatgpt_jobs'"
    ).fetchone()
    if not has_jobs:
        return
    job = conn.execute(
        "SELECT status,outcome_unknown FROM chatgpt_jobs WHERE job_id=?",
        (receipt["job_id"],),
    ).fetchone()
    if not job:
        return
    attempt = None
    has_attempts = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chatgpt_session_send_attempts'"
    ).fetchone()
    if has_attempts:
        attempt = conn.execute(
            "SELECT state FROM chatgpt_session_send_attempts WHERE job_id=?",
            (receipt["job_id"],),
        ).fetchone()
    blocked_states = ("OUTCOME_UNKNOWN", "RECONCILIATION_BLOCKED", "DISPATCH_ARMED", "SUBMITTED")
    if job["outcome_unknown"] or (attempt and attempt["state"] in blocked_states):
        detail = "RECONCILIATION_BLOCKED: correlated session.send may have reached remote service; operator reconciliation required"
        conn.execute(
            f"UPDATE {RECEIPT_TABLE} SET detail=?,updated_at=? WHERE event_id=? AND consumer_id=?",
            (detail, now, event_id, identity.consumer_id),
        )
        receipt["detail"] = detail
def _existing_receipt(
    conn: sqlite3.Connection, event_id: str, identity: ConsumerIdentity, now: float
) -> dict[str, Any] | None:
    row = conn.execute(
        f"""
        SELECT event_id, consumer_id, tenant_id, principal_id,
               state, idempotency_key, job_id, detail, attempt_count, next_attempt_at
        FROM {RECEIPT_TABLE}
        WHERE event_id = ? AND consumer_id = ?
        """,
        (event_id, identity.consumer_id),
    ).fetchone()
    if row is None:
        return None
    receipt = _receipt_dict(row)
    if receipt["tenant_id"] != identity.tenant_id or receipt["principal_id"] != identity.principal_id:
        logger.error("event_consumer_receipt_identity_mismatch event_id=%s consumer_id=%s", event_id, identity.consumer_id)
        raise ReceiptIdentityMismatch("receipt identity does not match authoritative event_outbox identity")
    if receipt["state"] == "retryable" and receipt["next_attempt_at"] is not None and float(receipt["next_attempt_at"]) <= now:
        return None
    _mark_reconciliation_blocked_if_needed(conn, event_id, identity, receipt, now)
    return receipt
def _work_item_owner_matches(
    conn: sqlite3.Connection,
    *,
    work_item_id: str,
    identity: ConsumerIdentity,
) -> bool:
    row = conn.execute(
        """
        SELECT 1
        FROM work_items AS wi
        JOIN work_item_owners AS wo
          ON wo.work_item_id = wi.work_item_id
        WHERE wi.work_item_id = ?
          AND wo.tenant_id = ?
          AND wo.owner_principal_id = ?
          AND wi.status = 'completed'
        """,
        (work_item_id, identity.tenant_id, identity.principal_id),
    ).fetchone()
    return row is not None
def _active_session_link(
    conn: sqlite3.Connection, work_item_id: str
) -> tuple[str | None, str | None]:
    rows = conn.execute(
        """
        SELECT session_id
        FROM session_links
        WHERE work_item_id = ? AND unlinked_at IS NULL
        """,
        (work_item_id,),
    ).fetchall()
    if len(rows) != 1:
        return None, "WorkItem must have exactly one active session link"
    return rows[0]["session_id"], None
def _session_owner_matches(
    conn: sqlite3.Connection,
    *,
    session_id: str,
    identity: ConsumerIdentity,
) -> bool:
    row = conn.execute(
        """
        SELECT 1
        FROM chatgpt_session_owners
        WHERE conversation_id = ?
          AND tenant_id = ?
          AND principal_id = ?
        """,
        (session_id, identity.tenant_id, identity.principal_id),
    ).fetchone()
    return row is not None
def _extract_completion_work_item_id(event: Mapping[str, Any]) -> str:
    raw_data = _row_value(event, "data_json")
    data = json.loads(raw_data) if isinstance(raw_data, str) else raw_data
    if not isinstance(data, dict):
        raise ValueError("event data_json must contain a JSON object")
    work_item_id = data.get("work_item_id")
    if not isinstance(work_item_id, str) or not work_item_id:
        raise ValueError("completion event has no valid work_item_id")
    return work_item_id
def _cleanup_prompt_paths_safely(
    conn: sqlite3.Connection,
    event_id: str,
    cleanup_prompt_paths: Callable[[sqlite3.Connection, list[str]], None] | None,
    created_prompt_paths: list[str] | None,
    paths_before: int,
) -> None:
    if cleanup_prompt_paths is None or created_prompt_paths is None:
        return
    new_paths = created_prompt_paths[paths_before:]
    if not new_paths:
        return
    try:
        cleanup_prompt_paths(conn, list(new_paths))
        del created_prompt_paths[paths_before:]
    except Exception:
        logger.error("event_consumer_prompt_cleanup_failed event_id=%s", event_id)
def _handle_consume_exception(
    conn: sqlite3.Connection,
    exc: Exception,
    *,
    event_id: str,
    identity: ConsumerIdentity,
    idempotency_key: str,
    clock: Callable[[], float],
    cleanup_prompt_paths: Callable[[sqlite3.Connection, list[str]], None] | None,
    created_prompt_paths: list[str] | None,
    paths_before: int,
) -> dict[str, Any]:
    if isinstance(exc, sqlite3.OperationalError):
        message = str(exc).lower()
        if "locked" in message or "busy" in message:
            logger.info("WorkItem completion consumer will retry event %s", event_id)
            _cleanup_prompt_paths_safely(conn, event_id, cleanup_prompt_paths, created_prompt_paths, paths_before)
            return _save_receipt(
                conn,
                event_id=event_id,
                identity=identity,
                state="retryable",
                idempotency_key=idempotency_key,
                detail="SQLite busy or locked",
                clock=clock,
            )
        logger.exception("WorkItem completion consumer failed for event %s", event_id)
        _cleanup_prompt_paths_safely(conn, event_id, cleanup_prompt_paths, created_prompt_paths, paths_before)
        return _save_receipt(
            conn,
            event_id=event_id,
            identity=identity,
            state="failed",
            idempotency_key=idempotency_key,
            detail="SQLite operation failed",
            clock=clock,
        )
    code = getattr(exc, "code", None)
    transient_detail = str(getattr(exc, "message", exc)).lower()[:300]
    retryable = bool(getattr(exc, "retryable", False)) or (
        code == "RESOURCE_EXHAUSTED" and any(token in transient_detail for token in ("queue is full", "capacity", "cooldown", "currently unavailable", "rate limit"))
    ) or code in {"DEPENDENCY_UNAVAILABLE", "SERVICE_UNAVAILABLE", "TEMPORARILY_UNAVAILABLE"}
    logger.warning("WorkItem completion admission %s event_id=%s code=%s", "deferred" if retryable else "failed", event_id, code or type(exc).__name__)
    _cleanup_prompt_paths_safely(conn, event_id, cleanup_prompt_paths, created_prompt_paths, paths_before)
    return _save_receipt(
        conn,
        event_id=event_id,
        identity=identity,
        state="retryable" if retryable else "failed",
        idempotency_key=idempotency_key,
        detail=(str(code or "ADMISSION_FAILED") + ": " + ("temporary resource pressure" if retryable else "admission failed: " + type(exc).__name__))[:300],
        clock=clock,
    )
def consume(
    conn: sqlite3.Connection,
    *,
    event: Mapping[str, Any],
    enqueue_locked: EnqueueLocked,
    consumer_id: str = DEFAULT_CONSUMER_ID,
    clock: Callable[[], float] = time.time,
    cleanup_prompt_paths: Callable[[sqlite3.Connection, list[str]], None] | None = None,
    created_prompt_paths: list[str] | None = None,
) -> dict[str, Any]:
    """Consume one event using the caller's already-open transaction.

    ``enqueue_locked`` is called with:
      principal_id, tenant_id, operation, arguments, idempotency_key

    It must enqueue using ``conn`` supplied as its first positional argument,
    must not commit or roll back, and must return a mapping containing a
    ``job_id`` when a job was created.
    """
    if not conn.in_transaction:
        raise ValueError("consume requires an active caller-owned transaction")

    ensure_receipt_schema(conn)

    event_id = _row_value(event, "event_id")
    if not isinstance(event_id, str) or not event_id:
        raise ValueError("event_outbox event_id must be a non-empty string")

    identity = ConsumerIdentity.from_event_outbox(event, consumer_id=consumer_id)
    idempotency_key = make_idempotency_key(event_id, consumer_id)

    existing = _existing_receipt(conn, event_id, identity, float(clock()))
    if existing is not None:
        return existing

    event_name = _row_value(event, "name")
    if event_name not in CONSUMABLE_EVENT_NAMES:
        return _save_receipt(
            conn,
            event_id=event_id,
            identity=identity,
            state="skipped",
            idempotency_key=idempotency_key,
            detail="event name is not consumable",
            clock=clock,
        )

    try:
        work_item_id = _extract_completion_work_item_id(event)
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        return _save_receipt(
            conn,
            event_id=event_id,
            identity=identity,
            state="failed",
            idempotency_key=idempotency_key,
            detail="malformed completion event",
            clock=clock,
        )

    paths_before = len(created_prompt_paths or [])

    try:
        if not _work_item_owner_matches(
            conn, work_item_id=work_item_id, identity=identity
        ):
            return _save_receipt(
                conn,
                event_id=event_id,
                identity=identity,
                state="failed",
                idempotency_key=idempotency_key,
                detail="WorkItem missing, incomplete, or ownership does not match event_outbox identity",
                clock=clock,
            )

        session_id, link_error = _active_session_link(conn, work_item_id)
        if link_error is not None or session_id is None:
            return _save_receipt(
                conn,
                event_id=event_id,
                identity=identity,
                state="skipped",
                idempotency_key=idempotency_key,
                detail=link_error,
                clock=clock,
            )

        if not _session_owner_matches(
            conn, session_id=session_id, identity=identity
        ):
            return _save_receipt(
                conn,
                event_id=event_id,
                identity=identity,
                state="failed",
                idempotency_key=idempotency_key,
                detail="linked session ownership does not match event_outbox identity",
                clock=clock,
            )

        result = enqueue_locked(
            conn,
            principal_id=identity.principal_id,
            tenant_id=identity.tenant_id,
            operation="session.send",
            arguments={
                "conversation_id": session_id,
                "prompt": COMPLETION_PROMPT,
                "account": "auto",
            },
            idempotency_key=idempotency_key,
        )
        if not isinstance(result, dict):
            raise TypeError("enqueue_locked must return a dict")
        job_id = result.get("job_id")
        if not isinstance(job_id, str) or not job_id:
            raise ValueError("enqueue_locked result must contain a job_id")

        return _save_receipt(
            conn,
            event_id=event_id,
            identity=identity,
            state="enqueued",
            idempotency_key=idempotency_key,
            job_id=job_id,
            clock=clock,
        )
    except Exception as exc:
        return _handle_consume_exception(
            conn,
            exc,
            event_id=event_id,
            identity=identity,
            idempotency_key=idempotency_key,
            clock=clock,
            cleanup_prompt_paths=cleanup_prompt_paths,
            created_prompt_paths=created_prompt_paths,
            paths_before=paths_before,
        )

__all__ = [
    'COMPLETION_PROMPT',
    'CONSUMABLE_EVENT_NAMES',
    'ConsumerIdentity',
    'DEFAULT_CONSUMER_ID',
    'EnqueueLocked',
    'GITHUB_CHECK_CONCLUSIONS',
    'GITHUB_CHECK_PROMPT',
    'GITHUB_COALESCING_TABLE',
    'GITHUB_REVIEW_PROMPT',
    'GITHUB_REVIEW_STATES',
    'GITHUB_WAKEUP_CONSUMER_ID',
    'RECEIPT_TABLE',
    'RETRY_INITIAL_SECONDS',
    'RETRY_MAX_SECONDS',
    'ReceiptIdentityMismatch',
    '_active_session_link',
    '_existing_receipt',
    '_receipt_dict',
    '_row_value',
    '_save_receipt',
    '_session_owner_matches',
    '_work_item_owner_matches',
    'consume',
    'ensure_receipt_schema',
    'logger',
    'make_idempotency_key',
]
