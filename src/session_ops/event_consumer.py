"""Transactional consumer for WorkItem completion events.

The caller owns the SQLite transaction. This module never commits or rolls
back, and it does not create threads or perform background polling.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Mapping


logger = logging.getLogger(__name__)

DEFAULT_CONSUMER_ID = "so.work-item-completion.v1"
CONSUMABLE_EVENT_NAMES = frozenset({"chatgpt.work_item.completed"})

# Deliberately fixed and independent of event payload content.
COMPLETION_PROMPT = (
    "A linked WorkItem has been marked complete. "
    "Review the current session context and provide a concise completion "
    "acknowledgement with any immediately relevant next steps."
)

RECEIPT_TABLE = "so_event_consumer_receipts"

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
                CHECK (state IN ('enqueued', 'skipped', 'retryable', 'failed')),
            idempotency_key TEXT NOT NULL,
            job_id TEXT,
            detail TEXT,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            PRIMARY KEY (event_id, consumer_id)
        )
        """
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
) -> dict[str, Any]:
    now = time.time()
    conn.execute(
        f"""
        INSERT INTO {RECEIPT_TABLE} (
            event_id, consumer_id, tenant_id, principal_id,
            state, idempotency_key, job_id, detail, created_at, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(event_id, consumer_id) DO UPDATE SET
            tenant_id = excluded.tenant_id,
            principal_id = excluded.principal_id,
            state = excluded.state,
            idempotency_key = excluded.idempotency_key,
            job_id = excluded.job_id,
            detail = excluded.detail,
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
            now,
            now,
        ),
    )
    row = conn.execute(
        f"""
        SELECT event_id, consumer_id, tenant_id, principal_id,
               state, idempotency_key, job_id, detail
        FROM {RECEIPT_TABLE}
        WHERE event_id = ? AND consumer_id = ?
        """,
        (event_id, identity.consumer_id),
    ).fetchone()
    return _receipt_dict(row)


def _existing_receipt(
    conn: sqlite3.Connection, event_id: str, consumer_id: str
) -> dict[str, Any] | None:
    row = conn.execute(
        f"""
        SELECT event_id, consumer_id, tenant_id, principal_id,
               state, idempotency_key, job_id, detail
        FROM {RECEIPT_TABLE}
        WHERE event_id = ? AND consumer_id = ?
        """,
        (event_id, consumer_id),
    ).fetchone()
    if row is None:
        return None
    receipt = _receipt_dict(row)
    if receipt["state"] != "retryable":
        return receipt
    return None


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


def consume(
    conn: sqlite3.Connection,
    *,
    event: Mapping[str, Any],
    enqueue_locked: EnqueueLocked,
    consumer_id: str = DEFAULT_CONSUMER_ID,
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

    existing = _existing_receipt(conn, event_id, consumer_id)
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
        )

    try:
        raw_data = _row_value(event, "data_json")
        data = json.loads(raw_data) if isinstance(raw_data, str) else raw_data
        if not isinstance(data, dict):
            raise ValueError("event data_json must contain a JSON object")
        work_item_id = data.get("work_item_id")
        if not isinstance(work_item_id, str) or not work_item_id:
            raise ValueError("completion event has no valid work_item_id")
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        return _save_receipt(
            conn,
            event_id=event_id,
            identity=identity,
            state="failed",
            idempotency_key=idempotency_key,
            detail=str(exc),
        )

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
                detail="WorkItem ownership does not match event_outbox identity",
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
        )
    except sqlite3.OperationalError as exc:
        message = str(exc).lower()
        if "locked" in message or "busy" in message:
            logger.info("WorkItem completion consumer will retry event %s", event_id)
            return _save_receipt(
                conn,
                event_id=event_id,
                identity=identity,
                state="retryable",
                idempotency_key=idempotency_key,
                detail="SQLite busy or locked",
            )
        logger.exception("WorkItem completion consumer failed for event %s", event_id)
        return _save_receipt(
            conn,
            event_id=event_id,
            identity=identity,
            state="failed",
            idempotency_key=idempotency_key,
            detail="SQLite operation failed",
        )
    except Exception as exc:
        logger.exception("WorkItem completion consumer failed for event %s", event_id)
        return _save_receipt(
            conn,
            event_id=event_id,
            identity=identity,
            state="failed",
            idempotency_key=idempotency_key,
            detail=str(exc)[:500],
        )
