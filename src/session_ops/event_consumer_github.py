"""GitHub event consumption and coalescing."""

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

from src.session_ops.event_consumer_receipts import (
    COMPLETION_PROMPT,
    CONSUMABLE_EVENT_NAMES,
    ConsumerIdentity,
    DEFAULT_CONSUMER_ID,
    EnqueueLocked,
    GITHUB_CHECK_CONCLUSIONS,
    GITHUB_CHECK_PROMPT,
    GITHUB_COALESCING_TABLE,
    GITHUB_REVIEW_PROMPT,
    GITHUB_REVIEW_STATES,
    GITHUB_WAKEUP_CONSUMER_ID,
    RECEIPT_TABLE,
    RETRY_INITIAL_SECONDS,
    RETRY_MAX_SECONDS,
    ReceiptIdentityMismatch,
    _active_session_link,
    _existing_receipt,
    _receipt_dict,
    _row_value,
    _save_receipt,
    _session_owner_matches,
    _work_item_owner_matches,
    consume,
    ensure_receipt_schema,
    logger,
    make_idempotency_key,
)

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
        return _github_check_prompt(
            work_item_id=work_item_id,
            repository=repository,
            number=number,
            event_type=event_type,
            provider_kind=provider_kind,
            source_event_type=source_event_type,
            metadata=metadata,
        )
    return _github_review_prompt(
        work_item_id=work_item_id,
        repository=repository,
        number=number,
        event_type=event_type,
        provider_kind=provider_kind,
        source_event_type=source_event_type,
        metadata=metadata,
        data=data,
    )


def _github_check_prompt(
    *,
    work_item_id: str,
    repository: str,
    number: int,
    event_type: str,
    provider_kind: Any,
    source_event_type: Any,
    metadata: dict[str, Any],
) -> tuple[str | None, str | None, str | None]:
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


def _github_review_prompt(
    *,
    work_item_id: str,
    repository: str,
    number: int,
    event_type: str,
    provider_kind: Any,
    source_event_type: Any,
    metadata: dict[str, Any],
    data: Mapping[str, Any],
) -> tuple[str | None, str | None, str | None]:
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


def _parse_github_event_payload(
    event: Mapping[str, Any],
    event_name: str,
) -> tuple[dict[str, Any] | None, str | None]:
    try:
        raw_data = _row_value(event, "data_json")
        data = json.loads(raw_data) if isinstance(raw_data, str) else raw_data
        if not isinstance(data, dict):
            raise ValueError("event payload must be an object")
    except (TypeError, ValueError, json.JSONDecodeError):
        return None, "malformed GitHub event payload"
    if data.get("event_type") != event_name:
        return None, "event_outbox name does not match normalized event type"
    return data, None


def _resolve_github_target_session(
    conn: sqlite3.Connection,
    *,
    work_item_id: str,
    identity: ConsumerIdentity,
) -> tuple[str | None, str | None, str | None]:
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
        return None, "dead", "WorkItem owner does not match authoritative event_outbox identity"

    work_item = conn.execute(
        "SELECT status FROM work_items WHERE work_item_id=?",
        (work_item_id,),
    ).fetchone()
    if work_item is None:
        return None, "dead", "WorkItem is missing"
    if work_item["status"] in ("completed", "cancelled"):
        return None, "skipped", "WorkItem is terminal"

    links = conn.execute(
        """
        SELECT session_id
        FROM session_links
        WHERE work_item_id=? AND unlinked_at IS NULL
        """,
        (work_item_id,),
    ).fetchall()
    if len(links) != 1:
        return None, "skipped", "WorkItem must have exactly one active session link"

    session_id = links[0]["session_id"]
    if not _session_owner_matches(
        conn,
        session_id=session_id,
        identity=identity,
    ):
        return None, "dead", "linked session ownership does not match event_outbox identity"
    return session_id, None, None


def _claim_github_coalescing_slot(
    conn: sqlite3.Connection,
    *,
    coalescing_key: str,
    event_id: str,
    identity: ConsumerIdentity,
    idempotency_key: str,
    now: float,
) -> bool:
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
        return False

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
    return True


def _safe_cleanup_prompt_paths(
    conn: sqlite3.Connection,
    *,
    cleanup_prompt_paths: Callable[[sqlite3.Connection, list[str]], None] | None,
    created_prompt_paths: list[str] | None,
    paths_before: int,
    event_id: str,
) -> None:
    if cleanup_prompt_paths is None or created_prompt_paths is None:
        return
    try:
        new_paths = created_prompt_paths[paths_before:]
        if new_paths:
            cleanup_prompt_paths(conn, list(new_paths))
            del created_prompt_paths[paths_before:]
    except Exception:
        logger.error("github_event_consumer_prompt_cleanup_failed event_id=%s", event_id)


def _update_coalescing_state(
    conn: sqlite3.Connection,
    *,
    coalescing_key: str,
    state: str,
    clock: Callable[[], float],
) -> None:
    conn.execute(
        f"""
        UPDATE {GITHUB_COALESCING_TABLE}
        SET state=?,updated_at=?
        WHERE coalescing_key=?
        """,
        (state, float(clock()), coalescing_key),
    )


def _record_github_enqueue_failure(
    conn: sqlite3.Connection,
    *,
    exc: Exception,
    coalescing_key: str,
    event_id: str,
    identity: ConsumerIdentity,
    idempotency_key: str,
    cleanup_prompt_paths: Callable[[sqlite3.Connection, list[str]], None] | None,
    created_prompt_paths: list[str] | None,
    paths_before: int,
    clock: Callable[[], float],
) -> dict[str, Any]:
    if isinstance(exc, sqlite3.OperationalError):
        message = str(exc).lower()
        _safe_cleanup_prompt_paths(
            conn,
            cleanup_prompt_paths=cleanup_prompt_paths,
            created_prompt_paths=created_prompt_paths,
            paths_before=paths_before,
            event_id=event_id,
        )
        if "locked" in message or "busy" in message:
            state, detail = "retryable", "SQLite busy or locked"
        else:
            state, detail = "dead", "SQLite operation failed"
        _update_coalescing_state(
            conn, coalescing_key=coalescing_key, state=state, clock=clock
        )
        return _save_receipt(
            conn,
            event_id=event_id,
            identity=identity,
            state=state,
            idempotency_key=idempotency_key,
            detail=detail,
            clock=clock,
        )

    code = getattr(exc, "code", None)
    if bool(getattr(exc, "outcome_unknown", False)) or code == "OUTCOME_UNKNOWN":
        _update_coalescing_state(
            conn, coalescing_key=coalescing_key, state="dead", clock=clock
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
    _safe_cleanup_prompt_paths(
        conn,
        cleanup_prompt_paths=cleanup_prompt_paths,
        created_prompt_paths=created_prompt_paths,
        paths_before=paths_before,
        event_id=event_id,
    )
    state = "retryable" if retryable else "dead"
    detail = (
        "temporary admission failure"
        if retryable
        else "GitHub wakeup admission failed"
    )
    _update_coalescing_state(
        conn, coalescing_key=coalescing_key, state=state, clock=clock
    )
    return _save_receipt(
        conn,
        event_id=event_id,
        identity=identity,
        state=state,
        idempotency_key=idempotency_key,
        detail=detail,
        clock=clock,
    )


def _enqueue_github_wakeup(
    conn: sqlite3.Connection,
    *,
    enqueue_locked: EnqueueLocked,
    identity: ConsumerIdentity,
    session_id: str,
    prompt: str,
    idempotency_key: str,
    coalescing_key: str,
    event_id: str,
    clock: Callable[[], float],
) -> dict[str, Any]:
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

    data, payload_error = _parse_github_event_payload(event, event_name)
    if payload_error is not None or data is None:
        return _save_receipt(
            conn,
            event_id=event_id,
            identity=identity,
            state="dead",
            idempotency_key=idempotency_key,
            detail=payload_error,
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

    session_id, reject_state, reject_detail = _resolve_github_target_session(
        conn,
        work_item_id=work_item_id,
        identity=identity,
    )
    if reject_state is not None or session_id is None:
        return _save_receipt(
            conn,
            event_id=event_id,
            identity=identity,
            state=reject_state,
            idempotency_key=idempotency_key,
            detail=reject_detail,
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
    if not _claim_github_coalescing_slot(
        conn,
        coalescing_key=coalescing_key,
        event_id=event_id,
        identity=identity,
        idempotency_key=idempotency_key,
        now=now,
    ):
        return _save_receipt(
            conn,
            event_id=event_id,
            identity=identity,
            state="skipped",
            idempotency_key=idempotency_key,
            detail="matching GitHub wakeup has already been admitted or is pending",
            clock=clock,
        )

    paths_before = len(created_prompt_paths or [])

    try:
        return _enqueue_github_wakeup(
            conn,
            enqueue_locked=enqueue_locked,
            identity=identity,
            session_id=session_id,
            prompt=prompt,
            idempotency_key=idempotency_key,
            coalescing_key=coalescing_key,
            event_id=event_id,
            clock=clock,
        )
    except Exception as exc:
        return _record_github_enqueue_failure(
            conn,
            exc=exc,
            coalescing_key=coalescing_key,
            event_id=event_id,
            identity=identity,
            idempotency_key=idempotency_key,
            cleanup_prompt_paths=cleanup_prompt_paths,
            created_prompt_paths=created_prompt_paths,
            paths_before=paths_before,
            clock=clock,
        )

__all__ = [
    '_github_coalescing_key',
    '_github_prompt',
    'consume_github',
]
