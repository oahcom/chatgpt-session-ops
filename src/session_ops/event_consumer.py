"""Transactional consumer for WorkItem completion events.

The caller owns the SQLite transaction. This module never commits or rolls
back, and it does not create threads or perform background polling.
"""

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

# Deliberately fixed and independent of event payload content.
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



def _github_coalescing_key(
    *,
    work_item_id: str,
    repository_full_name: str,
    pull_request_number: int,
    event_type: str,
    outcome: str,
    head_sha: str | None,
    review_id: int | None,
) -> str:
    identity = {
        "work_item_id": work_item_id,
        "repository_full_name": repository_full_name,
        "pull_request_number": pull_request_number,
        "event_type": event_type,
        "outcome": outcome,
        "head_sha": head_sha,
        "review_id": review_id,
    }
    canonical = json.dumps(identity, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _github_prompt(
    data: Mapping[str, Any],
) -> tuple[str | None, str | None, str | None]:
    """Validate allowlisted GitHub fields and build a fixed prompt."""
    work_item_id = data.get("work_item_id")
    repository = data.get("repository")
    number = data.get("pull_request_number")
    event_type = data.get("event_type")
    provider_kind = data.get("provider_kind")
    source_event_type = data.get("source_event_type")
    metadata = data.get("metadata")

    if (
        not isinstance(work_item_id, str)
        or re.fullmatch(
            r"wi_(?:[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}|[0-9a-f]{36})",
            work_item_id,
        ) is None
        or not isinstance(repository, str)
        or len(repository) > 201
        or re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9.-]*/[A-Za-z0-9][A-Za-z0-9.-]*",
            repository,
        ) is None
        or type(number) is not int
        or not 1 <= number <= 2147483647
        or event_type not in ("pr.check_completed", "review.submitted")
        or not isinstance(metadata, dict)
    ):
        return None, None, "malformed GitHub event identity"

    if event_type == "pr.check_completed":
        if provider_kind == "check_run" or source_event_type == "check_run.completed":
            return None, None, "check_run completion is intentionally ignored"
        if (
            provider_kind != "check_suite"
            or source_event_type != "check_suite.completed"
        ):
            return None, None, "unsupported check completion provider"
        conclusion = metadata.get("conclusion")
        if conclusion not in GITHUB_CHECK_CONCLUSIONS:
            return None, None, "check suite conclusion is not actionable"
        head_sha = metadata.get("head_sha")
        if (
            not isinstance(head_sha, str)
            or re.fullmatch(r"[0-9a-fA-F]{40,64}", head_sha) is None
        ):
            return None, None, "invalid check suite head SHA"
        prompt = GITHUB_CHECK_PROMPT.format(
            work_item_id=work_item_id,
            repository_full_name=repository,
            pull_request_number=number,
            event_type=event_type,
            conclusion=conclusion,
            head_sha=head_sha.lower(),
        )
        return prompt, conclusion, None

    if (
        provider_kind != "pull_request_review"
        or source_event_type != "review.completed"
    ):
        return None, None, "unsupported review provider"
    review_state = metadata.get("review_state")
    if review_state not in GITHUB_REVIEW_STATES:
        return None, None, "review state is not actionable"
    review_id = data.get("provider_id")
    if type(review_id) is not int or review_id <= 0:
        return None, None, "invalid review identity"
    prompt = GITHUB_REVIEW_PROMPT.format(
        work_item_id=work_item_id,
        repository_full_name=repository,
        pull_request_number=number,
        event_type=event_type,
        review_state=review_state,
    )
    return prompt, review_state, None


def consume_github(
    conn: sqlite3.Connection,
    *,
    event: Mapping[str, Any],
    enqueue_locked: EnqueueLocked,
    clock: Callable[[], float] = time.time,
    cleanup_prompt_paths: Callable[[sqlite3.Connection, list[str]], None] | None = None,
    created_prompt_paths: list[str] | None = None,
) -> dict[str, Any]:
    """Consume one GitHub wakeup using the caller's active transaction."""
    if not conn.in_transaction:
        raise ValueError("consume_github requires an active caller-owned transaction")

    ensure_receipt_schema(conn)
    event_id = _row_value(event, "event_id")
    if not isinstance(event_id, str) or not event_id:
        raise ValueError("event_outbox event_id must be a non-empty string")

    identity = ConsumerIdentity.from_event_outbox(
        event, consumer_id=GITHUB_WAKEUP_CONSUMER_ID
    )
    idempotency_key = make_idempotency_key(event_id, GITHUB_WAKEUP_CONSUMER_ID)
    now = float(clock())
    existing = _existing_receipt(conn, event_id, identity, now)
    if existing is not None:
        return existing

    event_name = _row_value(event, "name")
    if event_name not in {"pr.check_completed", "review.submitted"}:
        return _save_receipt(
            conn,
            event_id=event_id,
            identity=identity,
            state="skipped",
            idempotency_key=idempotency_key,
            detail="event name is not a GitHub wakeup event",
            clock=clock,
        )

    try:
        raw_data = _row_value(event, "data_json")
        data = json.loads(raw_data) if isinstance(raw_data, str) else raw_data
        if not isinstance(data, dict):
            raise ValueError("event payload must be an object")
    except (TypeError, ValueError, json.JSONDecodeError):
        return _save_receipt(
            conn,
            event_id=event_id,
            identity=identity,
            state="dead",
            idempotency_key=idempotency_key,
            detail="malformed GitHub event payload",
            clock=clock,
        )

    if data.get("event_type") != event_name:
        return _save_receipt(
            conn,
            event_id=event_id,
            identity=identity,
            state="dead",
            idempotency_key=idempotency_key,
            detail="event_outbox name does not match normalized event type",
            clock=clock,
        )

    prompt, outcome, noise_reason = _github_prompt(data)
    if noise_reason is not None:
        return _save_receipt(
            conn,
            event_id=event_id,
            identity=identity,
            state="skipped",
            idempotency_key=idempotency_key,
            detail=noise_reason,
            clock=clock,
        )

    work_item_id = data["work_item_id"]
    repository = data["repository"]
    pull_request_number = data["pull_request_number"]
    metadata = data["metadata"]

    # Revalidate the authoritative owner chain for every delivery. Neither
    # tenant nor principal identity is ever read from webhook data.
    owners = conn.execute(
        """
        SELECT tenant_id, owner_principal_id
        FROM work_item_owners
        WHERE work_item_id=?
        """,
        (work_item_id,),
    ).fetchall()
    if (
        len(owners) != 1
        or owners[0]["tenant_id"] != identity.tenant_id
        or owners[0]["owner_principal_id"] != identity.principal_id
    ):
        return _save_receipt(
            conn,
            event_id=event_id,
            identity=identity,
            state="dead",
            idempotency_key=idempotency_key,
            detail="WorkItem owner does not match authoritative event_outbox identity",
            clock=clock,
        )

    work_item = conn.execute(
        "SELECT status FROM work_items WHERE work_item_id=?",
        (work_item_id,),
    ).fetchone()
    if work_item is None:
        return _save_receipt(
            conn,
            event_id=event_id,
            identity=identity,
            state="dead",
            idempotency_key=idempotency_key,
            detail="WorkItem is missing",
            clock=clock,
        )
    if work_item["status"] in ("completed", "cancelled"):
        return _save_receipt(
            conn,
            event_id=event_id,
            identity=identity,
            state="skipped",
            idempotency_key=idempotency_key,
            detail="WorkItem is terminal",
            clock=clock,
        )

    links = conn.execute(
        """
        SELECT DISTINCT session_id
        FROM session_links
        WHERE work_item_id=? AND unlinked_at IS NULL
        """,
        (work_item_id,),
    ).fetchall()
    if len(links) != 1:
        return _save_receipt(
            conn,
            event_id=event_id,
            identity=identity,
            state="skipped",
            idempotency_key=idempotency_key,
            detail="WorkItem must have exactly one distinct active session",
            clock=clock,
        )

    session_id = links[0]["session_id"]
    if not _session_owner_matches(
        conn,
        session_id=session_id,
        identity=identity,
    ):
        return _save_receipt(
            conn,
            event_id=event_id,
            identity=identity,
            state="dead",
            idempotency_key=idempotency_key,
            detail="linked session ownership does not match event_outbox identity",
            clock=clock,
        )

    head_sha = metadata.get("head_sha") if event_name == "pr.check_completed" else None
    review_id = data.get("provider_id") if event_name == "review.submitted" else None
    coalescing_key = _github_coalescing_key(
        work_item_id=work_item_id,
        repository_full_name=repository,
        pull_request_number=pull_request_number,
        event_type=event_name,
        outcome=outcome,
        head_sha=head_sha,
        review_id=review_id,
    )
    prior = conn.execute(
        f"SELECT * FROM {GITHUB_COALESCING_TABLE} WHERE coalescing_key=?",
        (coalescing_key,),
    ).fetchone()
    if (
        prior is not None
        and prior["event_id"] == event_id
        and prior["state"] == "retryable"
    ):
        conn.execute(
            f"""
            UPDATE {GITHUB_COALESCING_TABLE}
            SET state='pending',updated_at=?
            WHERE coalescing_key=? AND event_id=? AND state='retryable'
            """,
            (now, coalescing_key, event_id),
        )
        prior = None
    if prior is not None:
        return _save_receipt(
            conn,
            event_id=event_id,
            identity=identity,
            state="skipped",
            idempotency_key=idempotency_key,
            detail="matching GitHub wakeup has already been admitted or is pending",
            clock=clock,
        )

    conn.execute(
        f"""
        INSERT INTO {GITHUB_COALESCING_TABLE} (
            coalescing_key,event_id,tenant_id,principal_id,state,
            idempotency_key,created_at,updated_at
        )
        VALUES (?,?,?,?, 'pending', ?,?,?)
        ON CONFLICT(coalescing_key) DO UPDATE SET
            state='pending',updated_at=excluded.updated_at
        WHERE {GITHUB_COALESCING_TABLE}.event_id=excluded.event_id
          AND {GITHUB_COALESCING_TABLE}.state='retryable'
        """,
        (
            coalescing_key,
            event_id,
            identity.tenant_id,
            identity.principal_id,
            idempotency_key,
            now,
            now,
        ),
    )

    paths_before = len(created_prompt_paths or [])

    def cleanup_new_prompt_paths() -> None:
        if cleanup_prompt_paths is None or created_prompt_paths is None:
            return
        new_paths = created_prompt_paths[paths_before:]
        if new_paths:
            cleanup_prompt_paths(conn, list(new_paths))
            del created_prompt_paths[paths_before:]

    try:
        result = enqueue_locked(
            conn,
            principal_id=identity.principal_id,
            tenant_id=identity.tenant_id,
            operation="session.send",
            arguments={
                "conversation_id": session_id,
                "prompt": prompt,
                "account": "auto",
            },
            idempotency_key=idempotency_key,
        )
        if not isinstance(result, dict):
            raise TypeError("enqueue_locked must return a dict")
        job_id = result.get("job_id")
        if not isinstance(job_id, str) or not job_id:
            raise ValueError("enqueue_locked result must contain a job_id")
        conn.execute(
            f"""
            UPDATE {GITHUB_COALESCING_TABLE}
            SET state='enqueued',job_id=?,updated_at=?
            WHERE coalescing_key=?
            """,
            (job_id, float(clock()), coalescing_key),
        )
        return _save_receipt(
            conn,
            event_id=event_id,
            identity=identity,
            state="enqueued",
            idempotency_key=idempotency_key,
            job_id=job_id,
            clock=clock,
        )
    except sqlite3.OperationalError as exc:
        message = str(exc).lower()
        if "locked" in message or "busy" in message:
            try:
                cleanup_new_prompt_paths()
            except Exception:
                logger.error("github_event_consumer_prompt_cleanup_failed event_id=%s", event_id)
            conn.execute(
                f"""
                UPDATE {GITHUB_COALESCING_TABLE}
                SET state='retryable',updated_at=?
                WHERE coalescing_key=?
                """,
                (float(clock()), coalescing_key),
            )
            return _save_receipt(
                conn,
                event_id=event_id,
                identity=identity,
                state="retryable",
                idempotency_key=idempotency_key,
                detail="SQLite busy or locked",
                clock=clock,
            )
        try:
            cleanup_new_prompt_paths()
        except Exception:
            logger.error("github_event_consumer_prompt_cleanup_failed event_id=%s", event_id)
        conn.execute(
            f"""
            UPDATE {GITHUB_COALESCING_TABLE}
            SET state='dead',updated_at=?
            WHERE coalescing_key=?
            """,
            (float(clock()), coalescing_key),
        )
        return _save_receipt(
            conn,
            event_id=event_id,
            identity=identity,
            state="dead",
            idempotency_key=idempotency_key,
            detail="SQLite operation failed",
            clock=clock,
        )
    except Exception as exc:
        code = getattr(exc, "code", None)
        if bool(getattr(exc, "outcome_unknown", False)) or code == "OUTCOME_UNKNOWN":
            conn.execute(
                f"""
                UPDATE {GITHUB_COALESCING_TABLE}
                SET state='dead',updated_at=?
                WHERE coalescing_key=?
                """,
                (float(clock()), coalescing_key),
            )
            return _save_receipt(
                conn,
                event_id=event_id,
                identity=identity,
                state="dead",
                idempotency_key=idempotency_key,
                detail="OUTCOME_UNKNOWN: operator reconciliation required",
                clock=clock,
            )
        retryable = bool(getattr(exc, "retryable", False)) or code in {
            "DEPENDENCY_UNAVAILABLE",
            "SERVICE_UNAVAILABLE",
            "TEMPORARILY_UNAVAILABLE",
        }
        try:
            cleanup_new_prompt_paths()
        except Exception:
            logger.error("github_event_consumer_prompt_cleanup_failed event_id=%s", event_id)
        conn.execute(
            f"""
            UPDATE {GITHUB_COALESCING_TABLE}
            SET state=?,updated_at=?
            WHERE coalescing_key=?
            """,
            ("retryable" if retryable else "dead", float(clock()), coalescing_key),
        )
        return _save_receipt(
            conn,
            event_id=event_id,
            identity=identity,
            state="retryable" if retryable else "dead",
            idempotency_key=idempotency_key,
            detail=(
                "temporary admission failure"
                if retryable
                else "GitHub wakeup admission failed"
            ),
            clock=clock,
        )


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
    if receipt["state"] != "retryable" or receipt["next_attempt_at"] is None or float(receipt["next_attempt_at"]) > now:
        if receipt["state"] == "enqueued" and receipt["job_id"]:
            has_jobs = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chatgpt_jobs'"
            ).fetchone()
            if has_jobs:
                job = conn.execute(
                    "SELECT status,outcome_unknown FROM chatgpt_jobs WHERE job_id=?",
                    (receipt["job_id"],),
                ).fetchone()
                attempt = None
                has_attempts = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chatgpt_session_send_attempts'"
                ).fetchone()
                if has_attempts:
                    attempt = conn.execute(
                        "SELECT state FROM chatgpt_session_send_attempts WHERE job_id=?",
                        (receipt["job_id"],),
                    ).fetchone()
                if (job and (
                    job["outcome_unknown"]
                    or (attempt and attempt["state"] in ("OUTCOME_UNKNOWN", "RECONCILIATION_BLOCKED"))
                    or (attempt and attempt["state"] in ("DISPATCH_ARMED", "SUBMITTED"))
                )):
                    conn.execute(
                        f"UPDATE {RECEIPT_TABLE} SET detail=?,updated_at=? WHERE event_id=? AND consumer_id=?",
                        ("RECONCILIATION_BLOCKED: correlated session.send may have reached remote service; operator reconciliation required", now, event_id, identity.consumer_id),
                    )
                    receipt["detail"] = "RECONCILIATION_BLOCKED: correlated session.send may have reached remote service; operator reconciliation required"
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
            detail="malformed completion event",
            clock=clock,
        )

    paths_before = len(created_prompt_paths or [])

    def cleanup_new_prompt_paths() -> None:
        if cleanup_prompt_paths is None or created_prompt_paths is None:
            return
        new_paths = created_prompt_paths[paths_before:]
        if new_paths:
            cleanup_prompt_paths(conn, list(new_paths))
            del created_prompt_paths[paths_before:]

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
    except sqlite3.OperationalError as exc:
        message = str(exc).lower()
        if "locked" in message or "busy" in message:
            logger.info("WorkItem completion consumer will retry event %s", event_id)
            try:
                cleanup_new_prompt_paths()
            except Exception:
                logger.error("event_consumer_prompt_cleanup_failed event_id=%s", event_id)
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
        try:
            cleanup_new_prompt_paths()
        except Exception:
            logger.error("event_consumer_prompt_cleanup_failed event_id=%s", event_id)
        return _save_receipt(
            conn,
            event_id=event_id,
            identity=identity,
            state="failed",
            idempotency_key=idempotency_key,
            detail="SQLite operation failed",
            clock=clock,
        )
    except Exception as exc:
        code = getattr(exc, "code", None)
        transient_detail = str(getattr(exc, "message", exc)).lower()[:300]
        retryable = bool(getattr(exc, "retryable", False)) or (
            code == "RESOURCE_EXHAUSTED" and any(token in transient_detail for token in ("queue is full", "capacity", "cooldown", "currently unavailable", "rate limit"))
        ) or code in {"DEPENDENCY_UNAVAILABLE", "SERVICE_UNAVAILABLE", "TEMPORARILY_UNAVAILABLE"}
        logger.warning("WorkItem completion admission %s event_id=%s code=%s", "deferred" if retryable else "failed", event_id, code or type(exc).__name__)
        try:
            cleanup_new_prompt_paths()
        except Exception:
            logger.error("event_consumer_prompt_cleanup_failed event_id=%s", event_id)
        return _save_receipt(
            conn,
            event_id=event_id,
            identity=identity,
            state="retryable" if retryable else "failed",
            idempotency_key=idempotency_key,
            detail=(str(code or "ADMISSION_FAILED") + ": " + ("temporary resource pressure" if retryable else "admission failed: " + type(exc).__name__))[:300],
            clock=clock,
        )
