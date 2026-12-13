from __future__ import annotations
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
import weakref
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.exceptions import InvalidTag
from src.session_ops.authority import (
    AuthorityError,
    InvalidTransition,
    NotAuthorized,
    UnconfirmedSession,
    validate_conversation_id,
)
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping
from src.session_ops.sqlite_security import prepare_private_sqlite_path, secure_sqlite_artifacts
from src.session_ops.mcp_auth import (
    _PinnedHTTPSHandler,
    _resolve_validated_address,
)
from src.session_ops.event_consumer import (
    DEFAULT_CONSUMER_ID, RECEIPT_TABLE, consume, ensure_receipt_schema,
)

from src.session_ops.events_store.transport_types import (
    _DeliveryBarrier,
    _delivery_lock_for_database,
    _canonical_json,
    _encode_events_cursor,
    _decode_events_cursor,
    _secret_key,
    _signed_headers,
    _post_public_https,
    _KEY_CHECK_CONTEXT,
    CallbackEndpointError,
    EventStoreError,
    assert_terminal_version_monotonic,
    MAX_EVENT_BYTES,
    MAX_CALLBACK_RESPONSE_BYTES,
    DEFAULT_TTL_SECONDS,
    MAX_TTL_SECONDS,
    MAX_DELIVERY_ATTEMPTS,
    EVENT_SCHEMA_VERSION,
    DELIVERY_LEASE_SECONDS,
    SESSION_WAKEUP_PREPARED,
    SESSION_WAKEUP_SENDING,
    SESSION_WAKEUP_ACCEPTED,
    SESSION_WAKEUP_DELIVERED,
    SESSION_WAKEUP_UNCERTAIN,
    SESSION_WAKEUP_DEAD,
    SESSION_FAILURE_STATUS,
)


class _EventsDeliveryReconcileMixin:
    def set_enqueue_bridge(self, bridge: Any) -> None:
        """Install the in-process transactional WorkItem enqueue bridge."""
        self._enqueue_bridge = bridge

    def consume_pending(self, *, limit: int = 100) -> int:
        """Consume a bounded outbox batch atomically; dispatch only after commit."""
        bridge = self._enqueue_bridge
        if bridge is None:
            return 0
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise ValueError("limit must be in 1..1000")
        created_prompt_paths: list[str] = []
        job_ids: list[str] = []
        processed = 0
        try:
            with self._delivery_lock.delivery():
                db = self._connect()
                try:
                    db.execute("BEGIN IMMEDIATE")
                    from src.session_ops.event_consumer import (
                        DEFAULT_CONSUMER_ID, GITHUB_WAKEUP_CONSUMER_ID,
                        ensure_receipt_schema, consume, consume_github,
                    )
                    ensure_receipt_schema(db)
                    # A durable NOT_SUBMITTED checkpoint is the sole automatic
                    # recovery case: promote its receipt for single-flight re-admission.
                    durable_send_schema = db.execute(
                        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name IN ('chatgpt_jobs','chatgpt_session_send_attempts')"
                    ).fetchone()[0] == 2
                    if durable_send_schema:
                        db.execute(
                            f"UPDATE {RECEIPT_TABLE} SET state='retryable',next_attempt_at=?,detail=?,updated_at=? "
                            "WHERE state='enqueued' AND job_id IN ("
                            "SELECT j.job_id FROM chatgpt_jobs j JOIN chatgpt_session_send_attempts a ON a.job_id=j.job_id "
                            "WHERE j.status='failed' AND j.outcome_unknown=0 AND a.state='NOT_SUBMITTED')",
                            (float(self.clock()), "known NOT_SUBMITTED; safe single-flight re-admission", float(self.clock())),
                        )
                    scan_now = float(self.clock())
                    not_due_count = db.execute(
                        f"SELECT COUNT(*) FROM {RECEIPT_TABLE} WHERE consumer_id=? "
                        "AND state='retryable' AND next_attempt_at IS NOT NULL AND next_attempt_at>?",
                        (DEFAULT_CONSUMER_ID, scan_now),
                    ).fetchone()[0]
                    events = db.execute(
                        f"""
                        SELECT e.event_id, e.tenant_id, e.principal_id, e.name, e.data_json
                        FROM event_outbox AS e
                        LEFT JOIN {RECEIPT_TABLE} AS r
                          ON r.event_id=e.event_id AND r.consumer_id=?
                        WHERE e.name='chatgpt.work_item.completed' AND (
                            r.event_id IS NULL OR (
                            r.state='retryable' AND r.next_attempt_at IS NOT NULL
                            AND r.next_attempt_at <= ?
                        ))
                        ORDER BY e.created_at, e.event_id
                        LIMIT ?
                        """,
                        (DEFAULT_CONSUMER_ID, scan_now, limit),
                    ).fetchall()
                    github_events = db.execute(
                        f"""
                        SELECT e.event_id,e.tenant_id,e.principal_id,e.name,e.data_json
                        FROM event_outbox AS e
                        LEFT JOIN {RECEIPT_TABLE} AS r
                          ON r.event_id=e.event_id AND r.consumer_id=?
                        WHERE e.name IN ('pr.check_completed','review.submitted')
                          AND (r.event_id IS NULL OR (
                            r.state='retryable' AND r.next_attempt_at IS NOT NULL
                            AND r.next_attempt_at<=?
                          ))
                        ORDER BY e.created_at,e.event_id
                        LIMIT ?
                        """,
                        (GITHUB_WAKEUP_CONSUMER_ID, scan_now, limit),
                    ).fetchall()
                    enqueued_count = 0
                    terminal_count = 0
                    retryable_count = 0
                    for event in events:
                        receipt = consume(
                            db, event=event,
                            enqueue_locked=lambda conn, **kwargs: bridge.enqueue_locked(
                                conn, created_prompt_paths=created_prompt_paths, **kwargs
                            ),
                            clock=self.clock,
                            created_prompt_paths=created_prompt_paths,
                            cleanup_prompt_paths=getattr(bridge, "cleanup_prompt_paths", None),
                        )
                        if receipt["state"] in {"enqueued", "skipped", "failed"}:
                            processed += 1
                            if receipt["state"] == "enqueued":
                                enqueued_count += 1
                            else:
                                terminal_count += 1
                        elif receipt["state"] == "retryable":
                            retryable_count += 1
                        if receipt["state"] == "enqueued" and receipt["job_id"]:
                            job_ids.append(receipt["job_id"])
                    for event in github_events:
                        receipt = consume_github(
                            db,
                            event=event,
                            enqueue_locked=lambda conn, **kwargs: bridge.enqueue_locked(
                                conn, created_prompt_paths=created_prompt_paths, **kwargs
                            ),
                            clock=self.clock,
                            created_prompt_paths=created_prompt_paths,
                            cleanup_prompt_paths=getattr(bridge, "cleanup_prompt_paths", None),
                        )
                        if receipt["state"] in {"enqueued", "skipped", "dead", "failed"}:
                            processed += 1
                            if receipt["state"] == "enqueued":
                                enqueued_count += 1
                            else:
                                terminal_count += 1
                        elif receipt["state"] == "retryable":
                            retryable_count += 1
                        if receipt["state"] == "enqueued" and receipt["job_id"]:
                            job_ids.append(receipt["job_id"])
                    db.commit()
                    logging.info(
                        "event_consumer_batch enqueued=%d terminal=%d retryable=%d not_yet_due=%d selected=%d productive=%d",
                        enqueued_count, terminal_count, retryable_count, not_due_count,
                        len(events), processed,
                    )
                except BaseException:
                    db.rollback()
                    raise
                finally:
                    try:
                        secure_sqlite_artifacts(self.database)
                    finally:
                        db.close()
        except BaseException:
            try:
                bridge.on_rollback(created_prompt_paths)
            except Exception:
                logging.exception("WorkItem consumer rollback cleanup failed")
            raise
        if job_ids:
            try:
                bridge.on_commit(job_ids)
            except Exception:
                # The DB commit is durable. Never attempt to roll it back because
                # post-commit dispatch or waiter notification failed.
                logging.exception("WorkItem consumer post-commit dispatch failed")
        return processed

    def deliver_pending(self, *, limit: int = 100, authorize: Any = None) -> int:
        with self._delivery_lock.delivery():
            return self._deliver_pending_locked(limit=limit, authorize=authorize)

    def deliver_pending_counts(self, *, limit: int = 100, authorize: Any = None) -> tuple[int, int]:
        with self._delivery_lock.delivery():
            return self._deliver_pending_locked_counts(limit=limit, authorize=authorize)

    def set_dispatcher_wakeup(self, wakeup: Callable[[], None] | None) -> None:
        self._dispatcher_wakeup = wakeup

    def notify_dispatcher(self) -> None:
        """Wake the dispatcher after the caller's outbox transaction commits."""
        wakeup = self._dispatcher_wakeup
        if callable(wakeup):
            wakeup()
    def delivery_metrics_snapshot(self) -> dict[str, int | float]:
        """Return delivery metrics with explicit pending/outstanding semantics.

        ``retry_count`` is retained for compatibility: it counts pending rows
        with at least one prior attempt. ``outstanding_retry_count`` sums retry
        attempts (attempts minus the initial attempt) for pending + sending rows.
        Neither field includes completed or permanently failed deliveries.
        """
        now = int(self.clock())
        with self._db() as db:
            row = db.execute(
                """SELECT
                     SUM(CASE WHEN status='pending' THEN 1 ELSE 0 END) AS queue_depth,
                     SUM(CASE WHEN status IN ('pending','sending') THEN 1 ELSE 0 END) AS outstanding,
                     MIN(CASE WHEN status='pending' THEN e.created_at END) AS oldest_event_at,
                     SUM(CASE WHEN status='pending' AND attempts>0 THEN 1 ELSE 0 END) AS retry_count,
                     SUM(CASE WHEN status IN ('pending','sending') AND attempts>1
                              THEN attempts-1 ELSE 0 END) AS outstanding_retry_count,
                     SUM(CASE WHEN status='sending' AND lease_until<=? THEN 1 ELSE 0 END) AS expired_lease_count
                   FROM event_deliveries d JOIN event_outbox e ON e.event_id=d.event_id""",
                (now,),
            ).fetchone()
            backlog = db.execute(
                """SELECT COUNT(*) AS subscribers, COALESCE(MAX(n),0) AS max_backlog,
                          COALESCE(SUM(n),0) AS total_backlog
                   FROM (SELECT subscription_id, COUNT(*) AS n FROM event_deliveries
                         WHERE status IN ('pending','sending') GROUP BY subscription_id)"""
            ).fetchone()
        oldest = row["oldest_event_at"]
        return {
            "queue_depth": int(row["queue_depth"] or 0),
            "outstanding": int(row["outstanding"] or 0),
            "oldest_event_age_seconds": max(0, now - int(oldest)) if oldest is not None else 0,
            "retry_count": int(row["retry_count"] or 0),
            "outstanding_retry_count": int(row["outstanding_retry_count"] or 0),
            "expired_lease_count": int(row["expired_lease_count"] or 0),
            "subscriber_count_with_backlog": int(backlog["subscribers"] or 0),
            "max_subscriber_backlog": int(backlog["max_backlog"] or 0),
            "total_subscriber_backlog": int(backlog["total_backlog"] or 0),
        }

    def reconcile_job_deliveries(
        self,
        *,
        tenant_id: str,
        principal_id: str,
        job_id: str,
        retry_event_ids: tuple[str, ...] | list[str] = (),
        limit: int = 64,
        authorize: Any = None,
    ) -> dict[str, Any]:
        """Inspect a job's deliveries and optionally expedite eligible retries.

        This is an internal operator API, not an unauthenticated MCP surface.
        The caller must supply an authorization callback. Every returned
        delivery is independently authorized before it is disclosed or
        modified. Requeueing preserves event identity, generation and attempt
        count; it only moves an eligible pending retry's due time to now.
        """
        if not isinstance(tenant_id, str) or not tenant_id:
            raise ValueError("tenant_id is required")
        if not isinstance(principal_id, str) or not principal_id:
            raise ValueError("principal_id is required")
        if not isinstance(job_id, str) or not job_id or len(job_id) > 128:
            raise ValueError("job_id is invalid")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 128:
            raise ValueError("limit must be in 1..128")
        if not callable(authorize):
            raise PermissionError("delivery reconciliation requires authorization")

        requested_ids = tuple(retry_event_ids)
        if (
            len(requested_ids) > 32
            or any(
                not isinstance(event_id, str)
                or not event_id
                or len(event_id) > 128
                for event_id in requested_ids
            )
            or len(set(requested_ids)) != len(requested_ids)
        ):
            raise ValueError("retry_event_ids must contain at most 32 unique event IDs")

        now = int(self.clock())
        retryable_statuses = (408, 429, 599)
        requeued: list[str] = []
        deliveries: list[dict[str, Any]] = []

        with self._delivery_lock.delivery():
            with self._db() as db:
                db.execute("BEGIN IMMEDIATE")
                rows = db.execute(
                    """SELECT
                           e.event_id, e.name, e.data_json, e.created_at,
                           d.subscription_id, d.status, d.attempts,
                           d.next_attempt_at, d.last_status, d.generation,
                           d.lease_until,
                           s.active AS subscription_active,
                           s.generation AS subscription_generation,
                           s.expires_at
                       FROM event_outbox e
                       JOIN event_deliveries d ON d.event_id=e.event_id
                       JOIN event_subscriptions s ON s.id=d.subscription_id
                       WHERE e.tenant_id=?
                         AND e.principal_id=?
                         AND json_extract(e.data_json,'$.job_id')=?
                       ORDER BY e.created_at, e.event_id, d.subscription_id
                       LIMIT ?""",
                    (tenant_id, principal_id, job_id, limit),
                ).fetchall()

                visible_event_ids = set()
                for row in rows:
                    event_data = json.loads(row["data_json"])
                    if authorize(
                        tenant_id=tenant_id,
                        principal_id=principal_id,
                        event_name=row["name"],
                        job_id=event_data.get("job_id"),
                        work_item_id=event_data.get("work_item_id"),
                        event_data=event_data,
                    ) is not True:
                        raise PermissionError("event resource is no longer accessible")

                    visible_event_ids.add(row["event_id"])
                    deliveries.append({
                        "event_id": row["event_id"],
                        "subscription_id": row["subscription_id"],
                        "status": row["status"],
                        "attempts": int(row["attempts"]),
                        "next_attempt_at": int(row["next_attempt_at"]),
                        "last_status": row["last_status"],
                        "generation": int(row["generation"]),
                        "lease_until": row["lease_until"],
                    })

                if not set(requested_ids).issubset(visible_event_ids):
                    raise ValueError("one or more requested event IDs are unavailable")

                for event_id in requested_ids:
                    for row in rows:
                        if row["event_id"] != event_id:
                            continue

                        last_status = row["last_status"]
                        retryable = (
                            last_status in retryable_statuses
                            or (
                                isinstance(last_status, int)
                                and 500 <= last_status <= 599
                            )
                        )
                        if (
                            row["status"] != "pending"
                            or int(row["attempts"]) >= MAX_DELIVERY_ATTEMPTS
                            or not retryable
                            or row["subscription_active"] != 1
                            or row["subscription_generation"] != row["generation"]
                            or (
                                row["expires_at"] is not None
                                and int(row["expires_at"]) <= now
                            )
                            or row["lease_until"] is not None
                        ):
                            continue

                        updated = db.execute(
                            """UPDATE event_deliveries
                               SET next_attempt_at=0
                               WHERE event_id=?
                                 AND subscription_id=?
                                 AND generation=?
                                 AND status='pending'
                                 AND attempts<?
                                 AND last_status IS NOT NULL
                                 AND (last_status IN (408,429,599)
                                      OR last_status BETWEEN 500 AND 599)
                                 AND lease_until IS NULL
                                 AND EXISTS (
                                     SELECT 1 FROM event_subscriptions s
                                     WHERE s.id=event_deliveries.subscription_id
                                       AND s.active=1
                                       AND s.generation=event_deliveries.generation
                                       AND (s.expires_at IS NULL OR s.expires_at>?)
                                 )""",
                            (
                                event_id,
                                row["subscription_id"],
                                row["generation"],
                                MAX_DELIVERY_ATTEMPTS,
                                now,
                            ),
                        )
                        if updated.rowcount == 1:
                            requeued.append(event_id)

                # Reflect the committed intent in the returned snapshot.
                requeued_set = set(requeued)
                for item in deliveries:
                    if item["event_id"] in requeued_set and item["status"] == "pending":
                        item["next_attempt_at"] = 0

            if requeued:
                self.notify_dispatcher()

        return {
            "job_id": job_id,
            "deliveries": deliveries,
            "requeued_event_ids": sorted(set(requeued)),
            "requeued_delivery_count": len(requeued),
        }
