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
    EventStoreConflictError,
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


def _validate_ack_inputs(
    tenant_id: str,
    principal_id: str,
    event_id: str,
    subscription_id: str | None,
    outcome: str,
    idempotency_key: str,
    authorize: Any,
) -> None:
    if not isinstance(tenant_id, str) or not tenant_id:
        raise ValueError("tenant_id is required")
    if not isinstance(principal_id, str) or not principal_id:
        raise ValueError("principal_id is required")
    if not isinstance(event_id, str) or not event_id or len(event_id) > 128:
        raise ValueError("event_id is invalid")
    if subscription_id is not None and (
        not isinstance(subscription_id, str)
        or not subscription_id
        or len(subscription_id) > 128
    ):
        raise ValueError("subscription_id is invalid")
    if outcome not in ("delivered", "failed"):
        raise ValueError("outcome must be delivered or failed")
    try:
        parsed_key = uuid.UUID(idempotency_key)
    except (TypeError, ValueError, AttributeError) as exc:
        raise ValueError("idempotency_key must be UUIDv4") from exc
    if parsed_key.version != 4 or str(parsed_key) != idempotency_key:
        raise ValueError("idempotency_key must be canonical UUIDv4")
    if not callable(authorize):
        raise PermissionError("event acknowledgement requires resource authorization")


def _validate_ack_delivery_rows(
    db: Any,
    event_id: str,
    event_data: Mapping[str, Any],
    rows: Any,
) -> None:
    version = event_data.get("terminal_version")
    job_id_value = event_data.get("job_id")
    check_monotonic = (
        isinstance(version, int)
        and not isinstance(version, bool)
        and isinstance(job_id_value, str)
    )
    for row in rows:
        if row["ack_idempotency_key"] is not None:
            raise EventStoreError(
                "CONFLICT", "delivery was acknowledged by another request"
            )
        if row["status"] not in ("pending", "sending"):
            raise EventStoreError(
                "CONFLICT", "delivery is already terminal"
            )
        if (
            row["subscription_active"] != 1
            or row["subscription_generation"] != row["generation"]
        ):
            raise EventStoreError(
                "CONFLICT", "delivery generation is no longer active"
            )
        if check_monotonic:
            previous_row = db.execute(
                """SELECT MAX(CAST(json_extract(e2.data_json,'$.terminal_version') AS INTEGER))
                   FROM event_deliveries d2
                   JOIN event_outbox e2 ON e2.event_id=d2.event_id
                   WHERE d2.subscription_id=?
                     AND d2.status='delivered'
                     AND e2.event_id<>?
                     AND json_extract(e2.data_json,'$.job_id')=?
                     AND json_type(e2.data_json,'$.terminal_version')='integer'""",
                (row["subscription_id"], event_id, job_id_value),
            ).fetchone()
            previous_version = previous_row[0] if previous_row else None
            if previous_version is not None:
                assert_terminal_version_monotonic(
                    int(previous_version), version, job_id=job_id_value
                )


def _validate_bind_pr_inputs(
    principal: Any,
    work_item_id: str,
    repository_full_name: str,
    pull_request_number: int,
    idempotency_key: str,
) -> None:
    if (
        not isinstance(work_item_id, str)
        or re.fullmatch(
            r"wi_[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-"
            r"[89ab][0-9a-f]{3}-[0-9a-f]{12}",
            work_item_id,
        ) is None
        or not isinstance(repository_full_name, str)
        or len(repository_full_name) > 255
        or re.fullmatch(r"[^/\s]+/[^/\s]+", repository_full_name) is None
        or type(pull_request_number) is not int
        or pull_request_number < 1
        or not isinstance(idempotency_key, str)
        or re.fullmatch(
            r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-"
            r"[89ab][0-9a-f]{3}-[0-9a-f]{12}",
            idempotency_key,
        ) is None
        or not isinstance(getattr(principal, "tenant_id", None), str)
        or not isinstance(getattr(principal, "principal_id", None), str)
    ):
        raise ValueError("invalid GitHub pull request binding")


class _EventsGitHubBindingsMixin:
    def ack_event_deliveries(
        self,
        *,
        tenant_id: str,
        principal_id: str,
        event_id: str,
        subscription_id: str | None,
        outcome: str,
        idempotency_key: str,
        authorize: Any = None,
    ) -> dict[str, Any]:
        """Acknowledge existing deliveries without publishing or redelivering."""
        _validate_ack_inputs(
            tenant_id,
            principal_id,
            event_id,
            subscription_id,
            outcome,
            idempotency_key,
            authorize,
        )

        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            event = db.execute(
                "SELECT event_id,name,data_json FROM event_outbox "
                "WHERE event_id=? AND tenant_id=? AND principal_id=?",
                (event_id, tenant_id, principal_id),
            ).fetchone()
            if event is None:
                raise EventStoreError("NOT_FOUND", "event is not available")
            event_data = json.loads(event["data_json"])
            if authorize(
                tenant_id=tenant_id,
                principal_id=principal_id,
                event_name=event["name"],
                job_id=event_data.get("job_id"),
                work_item_id=event_data.get("work_item_id"),
                event_data=event_data,
            ) is not True:
                raise EventStoreError("NOT_FOUND", "event is not available")

            query = (
                "SELECT d.event_id,d.subscription_id,d.status,d.generation,"
                "d.lease_token,d.ack_idempotency_key,d.ack_outcome,"
                "s.active AS subscription_active,s.generation AS subscription_generation "
                "FROM event_deliveries d "
                "JOIN event_subscriptions s ON s.id=d.subscription_id "
                "WHERE d.event_id=?"
            )
            parameters: list[Any] = [event_id]
            if subscription_id is not None:
                query += " AND d.subscription_id=?"
                parameters.append(subscription_id)
            query += " ORDER BY d.subscription_id"
            rows = db.execute(query, parameters).fetchall()

            if subscription_id is not None and not rows:
                raise EventStoreError("NOT_FOUND", "delivery is not available")

            if rows and all(
                row["ack_idempotency_key"] == idempotency_key
                and row["ack_outcome"] == outcome
                for row in rows
            ):
                return {
                    "event_id": event_id,
                    "outcome": outcome,
                    "acknowledged_count": len(rows),
                    "idempotent_replay": True,
                }

            _validate_ack_delivery_rows(db, event_id, event_data, rows)

            acknowledged = 0
            for row in rows:
                updated = db.execute(
                    """UPDATE event_deliveries
                       SET status=?,next_attempt_at=0,lease_until=NULL,lease_token=NULL,
                           ack_idempotency_key=?,ack_outcome=?
                       WHERE event_id=? AND subscription_id=? AND generation=?
                         AND status=? AND lease_token IS ?
                         AND ack_idempotency_key IS NULL""",
                    (
                        outcome,
                        idempotency_key,
                        outcome,
                        event_id,
                        row["subscription_id"],
                        row["generation"],
                        row["status"],
                        row["lease_token"],
                    ),
                )
                if updated.rowcount != 1:
                    raise EventStoreError(
                        "CONFLICT", "delivery lease or generation changed during acknowledgement"
                    )
                acknowledged += 1

        return {
            "event_id": event_id,
            "outcome": outcome,
            "acknowledged_count": acknowledged,
            "idempotent_replay": False,
        }
    def cleanup_expired(
        self,
        *,
        retention_seconds: int = 30 * 24 * 60 * 60,
        batch_limit: int = 1000,
    ) -> dict[str, int]:
        """Expire subscriptions and prune terminal delivery history safely."""
        if isinstance(retention_seconds, bool) or not isinstance(retention_seconds, int) or not 86400 <= retention_seconds <= 365 * 24 * 60 * 60:
            raise ValueError("retention_seconds must be in 1..365 days")
        if isinstance(batch_limit, bool) or not isinstance(batch_limit, int) or not 1 <= batch_limit <= 10000:
            raise ValueError("batch_limit must be in 1..10000")
        now = int(self.clock())
        cutoff = now - retention_seconds
        with self._delivery_lock.unsubscribe(), self._db() as db:
            # Serialize the candidate read with subscription renewals. A renewal
            # committed before this lock is acquired must never be expired here.
            db.execute("BEGIN IMMEDIATE")
            expired = db.execute(
                "SELECT id FROM event_subscriptions "
                "WHERE active=1 AND expires_at IS NOT NULL AND expires_at<=? "
                "ORDER BY expires_at, id LIMIT ?",
                (now, batch_limit),
            ).fetchall()
            candidate_ids = [row["id"] for row in expired]
            expired_ids: list[str] = []
            for subscription_id in candidate_ids:
                changed = db.execute(
                    "UPDATE event_subscriptions "
                    "SET active=0, generation=generation+1 "
                    "WHERE id=? AND active=1 AND expires_at IS NOT NULL AND expires_at<=?",
                    (subscription_id, now),
                ).rowcount
                if changed:
                    expired_ids.append(subscription_id)
            # Fail pending/sending deliveries for expired subscriptions in bounded batches.
            db.execute(
                """UPDATE event_deliveries
                   SET status='failed', last_status=410, lease_until=NULL, lease_token=NULL
                   WHERE rowid IN (
                       SELECT d.rowid FROM event_subscriptions s
                       CROSS JOIN event_deliveries d ON d.subscription_id=s.id
                       WHERE s.active=0 AND s.expires_at IS NOT NULL AND s.expires_at<=?
                         AND d.status IN ('pending','sending') LIMIT ?
                   )""",
                (now, batch_limit),
            )
            # Delete old terminal fan-out rows first to satisfy the event FK.
            # Drive from event_outbox(created_at) to avoid temp B-tree sorting.
            deleted_deliveries = db.execute(
                """DELETE FROM event_deliveries
                   WHERE rowid IN (
                       SELECT d.rowid FROM event_outbox e
                       CROSS JOIN event_deliveries d ON d.event_id=e.event_id
                       WHERE e.created_at<? AND d.status IN ('delivered','failed')
                       ORDER BY e.created_at LIMIT ?
                   )""",
                (cutoff, batch_limit),
            ).rowcount
            deleted_events = db.execute(
                """DELETE FROM event_outbox
                   WHERE event_id IN (
                       SELECT e.event_id FROM event_outbox e
                       WHERE e.created_at<? AND NOT EXISTS (SELECT 1 FROM event_deliveries d WHERE d.event_id=e.event_id)
                       ORDER BY e.created_at LIMIT ?
                   )""",
                (cutoff, batch_limit),
            ).rowcount
            deleted_subscriptions = db.execute(
                """DELETE FROM event_subscriptions
                   WHERE id IN (
                       SELECT s.id FROM event_subscriptions s
                       WHERE s.active=0 AND ((s.expires_at IS NOT NULL AND s.expires_at<=?) OR s.created_at<?)
                         AND NOT EXISTS (SELECT 1 FROM event_deliveries d WHERE d.subscription_id=s.id)
                       LIMIT ?
                   )""",
                (now, cutoff, batch_limit),
            ).rowcount
            deleted_verifications = db.execute(
                """DELETE FROM callback_verifications
                   WHERE rowid IN (
                       SELECT rowid FROM callback_verifications WHERE verified_until<=? LIMIT ?
                   )""",
                (now, batch_limit),
            ).rowcount
        return {
            "expired_subscriptions": len(expired_ids),
            "deleted_deliveries": deleted_deliveries,
            "deleted_events": deleted_events,
            "deleted_subscriptions": deleted_subscriptions,
            "deleted_verifications": deleted_verifications,
        }
    def bind_github_pull_request(
        self,
        principal: Any,
        *,
        work_item_id: str,
        repository_full_name: str,
        pull_request_number: int,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """Atomically authorize and bind one GitHub PR to one WorkItem."""
        _validate_bind_pr_inputs(
            principal,
            work_item_id,
            repository_full_name,
            pull_request_number,
            idempotency_key,
        )

        arguments = {
            "work_item_id": work_item_id,
            "repository_full_name": repository_full_name,
            "pull_request_number": pull_request_number,
        }
        argument_digest = hashlib.sha256(
            _canonical_json(arguments).encode("utf-8")
        ).hexdigest()
        now = float(self.clock())

        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")

            # Ownership and grant checks are performed in this transaction,
            # against the same database as the binding and its receipt.
            authority = db.execute(
                """
                SELECT o.tenant_id, o.owner_principal_id, w.status
                FROM work_item_owners AS o
                JOIN work_items AS w ON w.work_item_id = o.work_item_id
                WHERE o.work_item_id = ?
                """,
                (work_item_id,),
            ).fetchone()
            if authority is None or authority["tenant_id"] != principal.tenant_id:
                raise NotAuthorized()

            is_owner = authority["owner_principal_id"] == principal.principal_id
            has_write_grant = db.execute(
                """
                SELECT 1
                FROM work_item_grants
                WHERE work_item_id = ?
                  AND principal_id = ?
                  AND scope = 'write'
                LIMIT 1
                """,
                (work_item_id, principal.principal_id),
            ).fetchone() is not None
            if not is_owner and not has_write_grant:
                raise NotAuthorized()

            # Replays are authorized before returning their stored result.
            # This allows a committed operation to be replayed even if the
            # WorkItem subsequently became terminal.
            receipt = db.execute(
                """
                SELECT argument_digest, result_json
                FROM authority_operation_receipts
                WHERE tenant_id = ?
                  AND principal_id = ?
                  AND tool_name = 'work_item.pr.bind'
                  AND request_id = ?
                """,
                (
                    principal.tenant_id,
                    principal.principal_id,
                    idempotency_key,
                ),
            ).fetchone()
            if receipt is not None:
                if receipt["argument_digest"] != argument_digest:
                    raise InvalidTransition(
                        "idempotency key conflicts with different binding arguments"
                    )
                if receipt["result_json"] is None:
                    raise InvalidTransition(
                        "binding operation receipt is incomplete"
                    )
                return json.loads(receipt["result_json"])

            if authority["status"] in ("completed", "cancelled"):
                raise InvalidTransition(
                    "terminal WorkItems cannot receive GitHub PR bindings"
                )

            # Use the existing authority operation-receipt contract. The
            # receipt and binding are committed or rolled back together.
            db.execute(
                """
                INSERT INTO authority_operation_receipts (
                    tenant_id, principal_id, tool_name, request_id,
                    argument_digest, state, result_json, created_at,
                    completed_at
                ) VALUES (?, ?, 'work_item.pr.bind', ?, ?,
                          'in_progress', NULL, ?, NULL)
                """,
                (
                    principal.tenant_id,
                    principal.principal_id,
                    idempotency_key,
                    argument_digest,
                    datetime.now(timezone.utc).isoformat(),
                ),
            )

            existing = db.execute(
                """
                SELECT work_item_id
                FROM github_work_item_pr_bindings
                WHERE repository_full_name = ?
                  AND pull_request_number = ?
                """,
                (repository_full_name, pull_request_number),
            ).fetchall()
            if existing:
                if len(existing) != 1 or existing[0]["work_item_id"] != work_item_id:
                    raise InvalidTransition(
                        "GitHub pull request is already bound to another WorkItem"
                    )
                created = False
            else:
                db.execute(
                    """
                    INSERT INTO github_work_item_pr_bindings (
                        repository_full_name, pull_request_number,
                        work_item_id, created_at
                    ) VALUES (?, ?, ?, ?)
                    """,
                    (
                        repository_full_name,
                        pull_request_number,
                        work_item_id,
                        now,
                    ),
                )
                created = True

            result = {
                "work_item_id": work_item_id,
                "repository_full_name": repository_full_name,
                "pull_request_number": pull_request_number,
                "created": created,
            }
            encoded_result = _canonical_json(result)
            changed = db.execute(
                """
                UPDATE authority_operation_receipts
                SET state = 'completed',
                    result_json = ?,
                    completed_at = ?
                WHERE tenant_id = ?
                  AND principal_id = ?
                  AND tool_name = 'work_item.pr.bind'
                  AND request_id = ?
                  AND state = 'in_progress'
                """,
                (
                    encoded_result,
                    datetime.now(timezone.utc).isoformat(),
                    principal.tenant_id,
                    principal.principal_id,
                    idempotency_key,
                ),
            ).rowcount
            if changed != 1:
                raise AuthorityError(
                    "GitHub PR binding receipt could not be completed atomically"
                )
            return result

    def register_github_pull_request(self, repository_full_name: str, pull_request_number: int, work_item_id: str) -> None:
        """Register an explicit PR-to-WorkItem binding; no text inference is used."""
        if (not isinstance(repository_full_name, str) or re.fullmatch(r"[^/\s]+/[^/\s]+", repository_full_name) is None
                or type(pull_request_number) is not int or pull_request_number <= 0
                or not isinstance(work_item_id, str) or re.fullmatch(r"wi_(?:[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}|[0-9a-f]{36})", work_item_id) is None):
            raise ValueError("invalid GitHub pull request binding")
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                """
                SELECT work_item_id
                FROM github_work_item_pr_bindings
                WHERE repository_full_name = ?
                  AND pull_request_number = ?
                """,
                (repository_full_name, pull_request_number),
            ).fetchall()
            if existing:
                if (
                    len(existing) == 1
                    and existing[0]["work_item_id"] == work_item_id
                ):
                    return
                raise InvalidTransition(
                    "GitHub pull request is already bound to another WorkItem"
                )
            db.execute(
                """
                INSERT INTO github_work_item_pr_bindings (
                    repository_full_name, pull_request_number,
                    work_item_id, created_at
                ) VALUES (?, ?, ?, ?)
                """,
                (
                    repository_full_name,
                    pull_request_number,
                    work_item_id,
                    float(self.clock()),
                ),
            )

    def list_work_item_pr_bindings(
        self, work_item_ids: Sequence[str], max_rows: int = 200
    ) -> dict[str, Any]:
        """Return explicit PR bindings only for the supplied visible WorkItems."""
        if (
            type(max_rows) is not int
            or not 1 <= max_rows <= 500
            or isinstance(work_item_ids, (str, bytes))
            or not isinstance(work_item_ids, (list, tuple))
            or len(work_item_ids) > 50
            or any(
                not isinstance(item, str)
                or re.fullmatch(r"wi_[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", item) is None
                for item in work_item_ids
            )
        ):
            raise ValueError("work_item_ids must contain at most 50 valid WorkItem IDs")
        if not work_item_ids:
            return {"bindings": {}, "omitted_count": 0}
        placeholders = ",".join("?" for _ in work_item_ids)
        with self._db() as db:
            total_rows = db.execute(
                f"""
                SELECT COUNT(*) FROM github_work_item_pr_bindings
                WHERE work_item_id IN ({placeholders})
                """,
                list(work_item_ids),
            ).fetchone()[0]
            rows = db.execute(
                f"""
                SELECT work_item_id, repository_full_name,
                       pull_request_number, created_at
                FROM github_work_item_pr_bindings
                WHERE work_item_id IN ({placeholders})
                ORDER BY work_item_id, created_at, repository_full_name,
                         pull_request_number
                LIMIT ?
                """,
                (*work_item_ids, max_rows),
            ).fetchall()
        result: dict[str, list[dict[str, Any]]] = {
            work_item_id: [] for work_item_id in work_item_ids
        }
        for row in rows:
            result[row["work_item_id"]].append({
                "repository_full_name": row["repository_full_name"],
                "pull_request_number": row["pull_request_number"],
                "created_at": row["created_at"],
            })
        return {
            "bindings": result,
            "omitted_count": max(0, int(total_rows) - len(rows)),
        }

    def resolve_github_work_item(self, repository_full_name: str, pull_request_number: int) -> str:
        """Resolve an exact PR binding and reject zero or ambiguous matches."""
        with self._db() as db:
            rows = db.execute("SELECT work_item_id FROM github_work_item_pr_bindings WHERE repository_full_name=? AND pull_request_number=? ORDER BY work_item_id",
                              (repository_full_name, pull_request_number)).fetchall()
        if len(rows) == 0:
            raise ValueError("github_work_item_match_count:0")
        if len(rows) > 1:
            raise EventStoreConflictError(
                "ambiguous_work_item",
                "github_work_item_match_count:%d" % len(rows),
            )
        return str(rows[0]["work_item_id"])

    def audit_github_webhook(self, delivery_id: str | None, event_name: str | None, outcome: str, reason: str) -> None:
        with self._db() as db:
            db.execute("INSERT INTO github_webhook_audit(audit_id,delivery_id,event_name,outcome,reason,created_at) VALUES(?,?,?,?,?,?)",
                       ("gwa_" + uuid.uuid4().hex, delivery_id, event_name, outcome, reason[:200], float(self.clock())))

    def publish_github_event(self, event: Mapping[str, Any]) -> bool:
        """Atomically insert a normalized GitHub event and matching deliveries."""
        event_type, work_item_id = event.get("event_type"), event.get("work_item_id")
        if event_type not in {"pr.check_completed", "review.submitted"} or not isinstance(work_item_id, str):
            raise ValueError("invalid normalized GitHub event")
        canonical = _canonical_json(dict(event))
        event_key = str(event.get("idempotency_key", ""))
        if re.fullmatch(r"[0-9a-f]{64}", event_key) is None:
            raise ValueError("invalid GitHub idempotency key")
        event_id = "evt_" + hashlib.sha256(event_key.encode("ascii")).hexdigest()[:32]
        now = float(self.clock())
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            owner_table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='work_item_owners'").fetchone()
            if owner_table is None:
                raise EventStoreConflictError(
                    "ownership_conflict",
                    "WorkItem ownership authority is unavailable",
                )
            owners = db.execute("SELECT tenant_id,owner_principal_id FROM work_item_owners WHERE work_item_id=?", (work_item_id,)).fetchall()
            if len(owners) != 1:
                raise EventStoreConflictError(
                    "ownership_conflict",
                    "WorkItem owner is missing or ambiguous",
                )
            tenant_id, principal_id = owners[0]["tenant_id"], owners[0]["owner_principal_id"]
            existing = db.execute("SELECT event_id,tenant_id,principal_id,name,data_json FROM event_outbox WHERE event_key=?", (event_key,)).fetchone()
            expected = (event_id, tenant_id, principal_id, event_type, canonical)
            if existing is not None:
                actual = tuple(existing[k] for k in ("event_id", "tenant_id", "principal_id", "name", "data_json"))
                if actual != expected:
                    raise EventStoreConflictError(
                        "integrity_conflict",
                        "github_event_integrity_conflict",
                    )
                return False
            db.execute("INSERT INTO event_outbox(event_id,event_key,tenant_id,principal_id,name,data_json,created_at) VALUES(?,?,?,?,?,?,?)",
                       (event_id, event_key, tenant_id, principal_id, event_type, canonical, now))
            subscriptions = db.execute("SELECT id,arguments_json,generation FROM event_subscriptions WHERE tenant_id=? AND principal_id=? AND name=? AND active=1 AND (expires_at IS NULL OR expires_at>?)",
                                       (tenant_id, principal_id, event_type, int(now))).fetchall()
            for sub in subscriptions:
                filters = json.loads(sub["arguments_json"])
                if filters.get("work_item_id") not in (None, work_item_id):
                    continue
                db.execute("INSERT INTO event_deliveries(event_id,subscription_id,status,generation) VALUES(?,?,'pending',?)",
                           (event_id, sub["id"], sub["generation"]))
        self.notify_dispatcher()
        return True
