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


class _EventsSubscriptionsOutboxMixin:
    @staticmethod
    def event_catalog() -> list[dict[str, Any]]:
        job_events = []
        for name, status, description in (
            ("chatgpt.job.completed", "succeeded", "A ChatGPT execution Job succeeded."),
            ("chatgpt.job.failed", "failed", "A ChatGPT execution Job failed."),
            ("chatgpt.job.cancelled", "cancelled", "A ChatGPT execution Job was cancelled."),
        ):
            job_events.append({
                "name": name,
                "description": description + " Delivery is to the Work chat that created the subscription.",
                "delivery": ["webhook"],
                "inputSchema": {"type": "object", "properties": {
                    "job_id": {"type": "string", "description": "Optional ChatGPT Job ID filter."}
                }, "additionalProperties": False},
                "payloadSchema": {"type": "object", "properties": {
                    "job_id": {"type": "string"}, "status": {"type": "string", "enum": [status]},
                    "terminal_version": {"type": "integer", "minimum": 1},
                    "summary": {"type": "string"},
                    "completed_at": {"type": "string", "format": "date-time"},
                    "error_code": {"type": "string"}, "outcome_unknown": {"type": "boolean"},
                }, "required": ["job_id", "status", "terminal_version", "summary", "completed_at"],
                    "additionalProperties": False},
            })
        for status in ("completed", "cancelled"):
            job_events.append({
                "name": "chatgpt.work_item." + status,
                "description": "An independently terminal WorkItem notification; it is not a ChatGPT Job event. ChatGPT delivers the webhook to the Work chat that created the subscription.",
                "delivery": ["webhook"],
                "inputSchema": {"type": "object", "properties": {
                    "work_item_id": {"type": "string", "description": "Optional WorkItem ID filter."}
                }, "additionalProperties": False},
                "payloadSchema": {"type": "object", "properties": {
                    "work_item_id": {"type": "string"}, "status": {"type": "string", "enum": [status]},
                    "summary": {"type": "string"},
                    "completed_at": {"type": "string", "format": "date-time"},
                    "source_conversation_ids": {"type": "array", "items": {"type": "string"}, "uniqueItems": True},
                }, "required": ["work_item_id", "status", "summary", "completed_at"],
                    "additionalProperties": False},
            })
        return job_events

    def _verify_callback(self, tenant_id: str, principal_id: str, callback_url: str, secret: str, subscription_id: str) -> None:
        now = int(self.clock())
        verification_fingerprint = hmac.digest(
            self._verification_fingerprint_key,
            subscription_id.encode("utf-8") + b"\0" + _secret_key(secret),
            "sha256",
        ).hex()
        with self._db() as db:
            row = db.execute(
                "SELECT verified_until, verification_fingerprint FROM callback_verifications WHERE tenant_id=? AND principal_id=? AND callback_url=?",
                (tenant_id, principal_id, callback_url),
            ).fetchone()
            if (
                row
                and row["verified_until"] > now
                and isinstance(row["verification_fingerprint"], str)
                and hmac.compare_digest(row["verification_fingerprint"], verification_fingerprint)
            ):
                return
        challenge = secrets.token_urlsafe(32)
        body = _canonical_json({"type": "verification", "challenge": challenge}).encode("utf-8")
        webhook_id = "msg_verification_" + uuid.uuid4().hex
        headers = _signed_headers(subscription_id, secret, webhook_id, body)
        try:
            status, response_body = self._post_with_metrics(callback_url, body, headers)
        except (TimeoutError, OSError) as exc:
            self._increment_metric("callback_verification_failures")
            raise CallbackEndpointError("timeout" if isinstance(exc, TimeoutError) else "unreachable") from exc
        except Exception as exc:
            self._increment_metric("callback_verification_failures")
            raise CallbackEndpointError("unreachable") from exc
        if not 200 <= status < 300 or len(response_body) > MAX_CALLBACK_RESPONSE_BYTES:
            self._increment_metric("callback_verification_failures")
            raise CallbackEndpointError("challenge_failed")
        try:
            echoed = json.loads(response_body.decode("utf-8")).get("challenge")
        except (UnicodeError, ValueError, AttributeError) as exc:
            self._increment_metric("callback_verification_failures")
            raise CallbackEndpointError("challenge_failed") from exc
        if not isinstance(echoed, str) or not hmac.compare_digest(echoed, challenge):
            self._increment_metric("callback_verification_failures")
            raise CallbackEndpointError("challenge_failed")
        with self._db() as db:
            db.execute(
                "INSERT INTO callback_verifications "
                "(tenant_id, principal_id, callback_url, verified_until, verification_fingerprint) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(tenant_id, principal_id, callback_url) DO UPDATE SET "
                "verified_until=excluded.verified_until, verification_fingerprint=excluded.verification_fingerprint",
                (tenant_id, principal_id, callback_url, now + 24 * 60 * 60, verification_fingerprint),
            )

    def subscribe(self, auth: Any, params: Mapping[str, Any]) -> dict[str, Any]:
        request_started_at = float(self.clock())
        tenant_id, principal_id = self._identity(auth)
        name = params.get("name")
        arguments = params.get("arguments") or {}
        filter_key = self._validate_subscribe_event_filter(
            tenant_id, principal_id, name, arguments
        )
        (
            target_kind, callback_url, secret, target_account, target_role,
            target_identity, expires_at,
        ) = self._parse_subscribe_delivery_and_ttl(params)
        canonical_arguments = _canonical_json(arguments)
        identity = _canonical_json([
            tenant_id, principal_id, name, canonical_arguments, target_identity
        ])
        subscription_id = "sub_" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:32]
        if target_kind == "webhook":
            self._verify_callback(tenant_id, principal_id, callback_url, secret, subscription_id)
        else:
            # callback_url is NOT NULL and participates in the existing UNIQUE
            # constraint. A deterministic non-HTTPS sentinel preserves that
            # schema and cannot collide with a validated webhook destination.
            secret = ""
            callback_url = "session://" + hashlib.sha256(
                _canonical_json([target_account, target_role]).encode("utf-8")
            ).hexdigest()
        encrypted_secret = self._encrypt_secret(subscription_id, secret)
        now = int(self.clock())
        previous_secret_enc = None
        previous_secret_until = None
        generation = 1
        refreshed = False
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                "SELECT secret_enc, secret_prev_enc, secret_prev_until, active, generation FROM event_subscriptions WHERE id=?",
                (subscription_id,),
            ).fetchone()
            if existing is not None:
                refreshed = True
                generation = int(existing["generation"])
                if existing["active"] == 0:
                    # Unsubscribe already advanced the generation.
                    db.execute(
                        """UPDATE event_deliveries SET status='failed', last_status=410,
                           next_attempt_at=0, lease_until=NULL, lease_token=NULL
                           WHERE subscription_id=? AND status IN ('pending','sending')""",
                        (subscription_id,),
                    )
                existing_secret = self._decrypt_secret(subscription_id, existing["secret_enc"])
                if not hmac.compare_digest(existing_secret, secret):
                    previous_secret_enc = existing["secret_enc"]
                    previous_secret_until = now + 24 * 60 * 60
                elif existing["secret_prev_until"] is not None and existing["secret_prev_until"] > now:
                    previous_secret_enc = existing["secret_prev_enc"]
                    previous_secret_until = existing["secret_prev_until"]
            db.execute(
                """INSERT INTO event_subscriptions
                (id, tenant_id, principal_id, name, arguments_json, callback_url, secret_enc,
                 secret_prev_enc, secret_prev_until, expires_at, active, generation, created_at,
                 target_kind, target_account, target_role)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?)
                ON CONFLICT(tenant_id, principal_id, name, arguments_json, callback_url)
                DO UPDATE SET secret_enc=excluded.secret_enc,
                              secret_prev_enc=excluded.secret_prev_enc,
                              secret_prev_until=excluded.secret_prev_until,
                              expires_at=excluded.expires_at, active=1,
                              generation=excluded.generation,
                              target_kind=excluded.target_kind,
                              target_account=excluded.target_account,
                              target_role=excluded.target_role""",
                (
                    subscription_id, tenant_id, principal_id, name,
                    canonical_arguments, callback_url, encrypted_secret,
                    previous_secret_enc, previous_secret_until, expires_at,
                    generation, now, target_kind, target_account, target_role,
                ),
            )
            # Recover only completions racing with this subscribe request.
            recent_events = db.execute(
                """SELECT event_id, data_json FROM event_outbox
                   WHERE tenant_id=? AND principal_id=? AND name=? AND created_at>=?
                   ORDER BY created_at""",
                (tenant_id, principal_id, name, request_started_at),
            ).fetchall()
            for event in recent_events:
                event_data = json.loads(event["data_json"])
                # ChatGPT's callback URL is bound to the subscribed Work chat;
                # event arguments are filters only, never routing instructions.
                # With no job_id filter, this subscription receives every
                # completion event for the authenticated principal.
                if arguments.get(filter_key) not in (None, event_data.get(filter_key)):
                    continue
                db.execute(
                    """INSERT OR IGNORE INTO event_deliveries(event_id, subscription_id, status, generation)
                       VALUES (?, ?, 'pending', ?)""",
                    (event["event_id"], subscription_id, generation),
                )
        if refreshed:
            self._increment_metric("subscription_refreshes")
        return {"id": subscription_id, "refreshBefore": (datetime.fromtimestamp(expires_at, timezone.utc).isoformat().replace("+00:00", "Z") if expires_at is not None else None), "cursor": None, "truncated": False}

    def unsubscribe(self, auth: Any, params: Mapping[str, Any]) -> dict[str, Any]:
        with self._delivery_lock.unsubscribe():
            return self._unsubscribe_locked(auth, params)

    def _unsubscribe_locked(self, auth: Any, params: Mapping[str, Any]) -> dict[str, Any]:
        tenant_id, principal_id = self._identity(auth)
        delivery = params.get("delivery") or {}
        arguments = _canonical_json(params.get("arguments") or {})
        target_kind = delivery.get("mode", "webhook")
        if target_kind == "session":
            target_account = delivery.get("account")
            target_role = delivery.get("target_role")
            if not isinstance(target_account, str) or not target_account:
                raise ValueError("delivery.account is required")
            from src.session_ops.wakeup import VALID_ROLES
            if type(target_role) is not str or target_role not in VALID_ROLES:
                raise ValueError("delivery.target_role is not an allowed wakeup role")
            callback_url = "session://" + hashlib.sha256(
                _canonical_json([target_account, target_role]).encode("utf-8")
            ).hexdigest()
        elif target_kind == "webhook":
            callback_url = delivery.get("url")
            if not isinstance(callback_url, str):
                raise ValueError("delivery.url is required")
        else:
            raise ValueError("delivery.mode must be webhook or session")
        with self._db() as db:
            row = db.execute(
                """SELECT id FROM event_subscriptions
                   WHERE tenant_id=? AND principal_id=? AND name=? AND arguments_json=?
                     AND callback_url=? AND target_kind=?""",
                (
                    tenant_id, principal_id, params.get("name"), arguments,
                    callback_url, target_kind,
                ),
            ).fetchone()
            if row is not None:
                db.execute("UPDATE event_subscriptions SET active=0, generation=generation+1 WHERE id=?", (row["id"],))
                db.execute(
                    """UPDATE event_deliveries SET status='failed', last_status=410,
                       next_attempt_at=0, lease_until=NULL, lease_token=NULL
                       WHERE subscription_id=? AND status IN ('pending','sending')""",
                    (row["id"],),
                )
        return {}

    def publish_job_completed(self, *args: Any, **kwargs: Any) -> str:
        """Disabled legacy publisher; Job events require authoritative terminal state."""
        raise RuntimeError(
            "legacy Job completion publishing is disabled; use "
            "publish_job_terminal_in_transaction within the Job state transaction"
        )

    def publish_job_completed_in_transaction(self, *args: Any, **kwargs: Any) -> str:
        """Disabled legacy publisher; it cannot create noncanonical Job events."""
        raise RuntimeError(
            "legacy Job completion publishing is disabled; use "
            "publish_job_terminal_in_transaction within the Job state transaction"
        )

    def publish_job_terminal_in_transaction(
        self,
        db: sqlite3.Connection,
        *,
        tenant_id: str,
        principal_id: str,
        job_id: str,
        terminal_version: int,
        status: str,
        completed_at: str,
        summary: str = "",
        error_code: str | None = None,
        outcome_unknown: bool = False,
    ) -> str:
        """Validate legacy caller claims, then refuse all explicit Job publication.

        The SQLite trigger is the sole producer for terminal Job transitions.
        This compatibility entry point remains only for authoritative-row
        validation diagnostics; it never writes event_outbox or deliveries.
        """
        self._require_shared_transaction(
            db, "Job terminal event and Job must share the same SQLite database"
        )
        self._validate_job_terminal_claim_args(
            status=status, terminal_version=terminal_version,
            tenant_id=tenant_id, principal_id=principal_id,
            job_id=job_id, completed_at=completed_at,
        )
        # The caller owns the transaction.  Validate the authoritative row on
        # this exact connection before looking up idempotency or writing outbox.
        job_columns = {row["name"] for row in db.execute("PRAGMA table_info(chatgpt_jobs)")}
        required_job_columns = {
            "job_id", "tenant_id", "principal_id", "status", "terminal_version", "error_json"
        }
        if not required_job_columns.issubset(job_columns):
            raise ValueError("chatgpt_jobs authority schema is incomplete")
        job = db.execute(
            "SELECT job_id,tenant_id,principal_id,status,terminal_version,error_json "
            "FROM chatgpt_jobs WHERE job_id=?", (job_id,),
        ).fetchone()
        if job is None or job["job_id"] != job_id:
            raise ValueError("authoritative Job row does not exist or identity does not match")
        if job["tenant_id"] != tenant_id:
            raise ValueError("Job tenant ownership does not match proposed event")
        if job["principal_id"] != principal_id:
            raise ValueError("Job principal ownership does not match proposed event")
        persisted_version = job["terminal_version"]
        if type(persisted_version) is not int or persisted_version < 1 or persisted_version != terminal_version:
            raise ValueError("persisted Job terminal_version does not match proposed event")
        if job["status"] not in ("succeeded", "failed"):
            raise ValueError("persisted Job is not in an allowed terminal state")
        try:
            persisted_error = json.loads(job["error_json"] or "{}")
        except (TypeError, ValueError):
            persisted_error = None
        persisted_cancelled = (
            job["status"] == "failed" and isinstance(persisted_error, dict)
            and persisted_error.get("code") == "CANCELLED"
        )
        persisted_status = "cancelled" if persisted_cancelled else job["status"]
        if status != persisted_status:
            raise ValueError("proposed Job terminal status does not match persisted Job state")
        raise RuntimeError("Job terminal event publication is trigger-only; explicit publisher is disabled")

    def install_job_terminal_event_triggers_in_transaction(
        self, db: sqlite3.Connection
    ) -> None:
        """Install database-enforced atomic Job terminal event publication."""
        if not isinstance(db, sqlite3.Connection) or not db.in_transaction:
            raise ValueError("an active SQLite transaction is required")
        main_path = next(
            (row[2] for row in db.execute("PRAGMA database_list") if row[1] == "main"), ""
        )
        if not main_path or os.path.realpath(main_path) != os.path.realpath(self.database):
            raise ValueError("Job terminal trigger and event outbox must share one SQLite database")
        columns = {row["name"] for row in db.execute("PRAGMA table_info(chatgpt_jobs)")}
        if not {"terminal_version", "job_id", "tenant_id", "principal_id", "status", "completed_at", "error_json", "outcome_unknown"}.issubset(columns):
            raise RuntimeError("chatgpt_jobs terminal event schema is incomplete")
        db.execute("DROP TRIGGER IF EXISTS trg_chatgpt_jobs_terminal_event")
        db.execute(
            """CREATE TRIGGER trg_chatgpt_jobs_terminal_event
               AFTER UPDATE OF status ON chatgpt_jobs
               WHEN NEW.status IN ('succeeded','failed') AND (
                 OLD.status NOT IN ('succeeded','failed') OR (
                   OLD.status='failed' AND NEW.status='succeeded'
                   AND json_valid(OLD.error_json)
                   AND json_extract(OLD.error_json,'$.code')='FINALIZATION_PENDING'
                 )
               )
               BEGIN
                 UPDATE chatgpt_jobs
                    SET terminal_version=OLD.terminal_version+1
                  WHERE job_id=NEW.job_id;
                 INSERT INTO event_outbox(
                   event_id,event_key,tenant_id,principal_id,name,data_json,created_at
                 ) VALUES (
                   'evt_' || lower(hex(randomblob(16))),
                   'chatgpt.job.terminal:' || NEW.job_id || ':' || (OLD.terminal_version+1),
                   NEW.tenant_id,NEW.principal_id,
                   CASE WHEN NEW.status='succeeded' THEN 'chatgpt.job.completed'
                        WHEN json_valid(NEW.error_json) AND json_extract(NEW.error_json,'$.code')='CANCELLED'
                          THEN 'chatgpt.job.cancelled'
                        ELSE 'chatgpt.job.failed' END,
                   json_patch(
                     json_object(
                       'job_id',NEW.job_id,
                       'status',CASE WHEN NEW.status='failed' AND json_valid(NEW.error_json)
                                          AND json_extract(NEW.error_json,'$.code')='CANCELLED'
                                     THEN 'cancelled' ELSE NEW.status END,
                       'terminal_version',OLD.terminal_version+1,
                       'summary',CASE WHEN NEW.status='succeeded' THEN 'Job completed'
                                      WHEN json_valid(NEW.error_json) AND json_extract(NEW.error_json,'$.code')='CANCELLED'
                                        THEN 'Job cancelled' ELSE 'Job failed' END,
                       'completed_at',NEW.completed_at,
                       'outcome_unknown',CASE WHEN NEW.outcome_unknown=1 THEN json('true') ELSE json('false') END
                     ),
                     CASE WHEN json_valid(NEW.error_json)
                               AND json_type(NEW.error_json,'$.code')='text'
                          THEN json_object('error_code',json_extract(NEW.error_json,'$.code'))
                          ELSE '{}' END
                   ),
                   CAST(strftime('%s','now') AS REAL)
                 );
                 INSERT OR IGNORE INTO event_deliveries(event_id,subscription_id,status,generation)
                 SELECT e.event_id,s.id,'pending',s.generation
                   FROM event_outbox e
                   JOIN event_subscriptions s
                     ON s.tenant_id=e.tenant_id AND s.principal_id=e.principal_id
                    AND s.name=e.name AND s.active=1
                    AND (s.expires_at IS NULL OR s.expires_at>CAST(strftime('%s','now') AS INTEGER))
                  WHERE e.event_key='chatgpt.job.terminal:' || NEW.job_id || ':' || (OLD.terminal_version+1)
                    AND (json_extract(s.arguments_json,'$.job_id') IS NULL
                         OR json_extract(s.arguments_json,'$.job_id')=NEW.job_id);
               END"""
        )

    def publish_work_item_terminal_in_transaction(
        self,
        db: sqlite3.Connection,
        *,
        tenant_id: str,
        principal_id: str,
        work_item_id: str,
        status: str,
        completed_at: str,
        source_conversation_ids: list[str] | None = None,
    ) -> str:
        """Persist a WorkItem event with its own identity, never as a Job event."""
        self._require_shared_transaction(
            db, "WorkItem event and WorkItem must share the same SQLite database"
        )
        if not isinstance(work_item_id, str) or not work_item_id:
            raise ValueError("WorkItem identity is required")
        validated_ids = self._validate_source_conversation_ids(source_conversation_ids)

        # Read WorkItem identity and terminal facts on the caller's exact
        # connection. The caller retains transaction ownership and commit.
        authoritative = db.execute(
            """SELECT w.work_item_id,w.status,w.updated_at,
                      o.tenant_id,o.owner_principal_id
               FROM work_items w JOIN work_item_owners o
                 ON o.work_item_id=w.work_item_id
               WHERE w.work_item_id=?""",
            (work_item_id,),
        ).fetchone()
        if authoritative is None or authoritative["work_item_id"] != work_item_id:
            raise ValueError("authoritative WorkItem row does not exist")
        if authoritative["tenant_id"] != tenant_id:
            raise ValueError("WorkItem tenant ownership does not match proposed event")
        if authoritative["owner_principal_id"] != principal_id:
            raise ValueError("WorkItem owner principal does not match proposed event")
        persisted_status = authoritative["status"]
        if persisted_status not in ("completed", "cancelled"):
            raise ValueError("persisted WorkItem is not terminal")
        if status != persisted_status:
            raise ValueError("proposed WorkItem status does not match persisted status")
        if not isinstance(authoritative["updated_at"], str) or not authoritative["updated_at"]:
            raise ValueError("authoritative WorkItem terminal timestamp is missing")
        completed_at = authoritative["updated_at"]
        authoritative_conversations = [
            validate_conversation_id(row["session_id"])
            for row in db.execute(
                "SELECT session_id FROM session_links WHERE work_item_id=? AND unlinked_at IS NULL ORDER BY linked_at,session_id",
                (work_item_id,),
            ).fetchall()
        ]
        if source_conversation_ids is not None and set(validated_ids) != set(authoritative_conversations):
            raise ValueError("proposed source conversation IDs do not match authoritative links")
        event_name = "chatgpt.work_item." + status
        event_key = "chatgpt.work_item.terminal:" + work_item_id
        event_id = "evt_" + uuid.uuid5(
            uuid.NAMESPACE_URL, "chatgpt-session-ops:%s" % work_item_id
        ).hex
        data = {
            "work_item_id": work_item_id,
            "status": status,
            "summary": "Work item " + status,
            "completed_at": completed_at,
        }
        if authoritative_conversations:
            data["source_conversation_ids"] = authoritative_conversations
        canonical_data = _canonical_json(data)
        existing = db.execute(
            "SELECT event_id,tenant_id,principal_id,name,data_json FROM event_outbox WHERE event_key=?",
            (event_key,),
        ).fetchone()
        if existing is not None:
            if (existing["event_id"], existing["tenant_id"], existing["principal_id"], existing["name"], existing["data_json"]) != (
                event_id, tenant_id, principal_id, event_name, canonical_data
            ):
                raise ValueError("WorkItem terminal event key was reused with different data")
            return event_id
        now = float(self.clock())
        db.execute(
            "INSERT INTO event_outbox(event_id,event_key,tenant_id,principal_id,name,data_json,created_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (event_id, event_key, tenant_id, principal_id, event_name, canonical_data, now),
        )
        subscriptions = db.execute(
            "SELECT id,arguments_json,generation FROM event_subscriptions "
            "WHERE tenant_id=? AND principal_id=? AND name=? AND active=1 "
            "AND (expires_at IS NULL OR expires_at>?)",
            (tenant_id, principal_id, event_name, int(now)),
        ).fetchall()
        for subscription in subscriptions:
            filters = json.loads(subscription["arguments_json"])
            if filters.get("work_item_id") not in (None, work_item_id):
                continue
            db.execute(
                "INSERT INTO event_deliveries(event_id,subscription_id,status,generation) "
                "VALUES(?,?,'pending',?)",
                (event_id, subscription["id"], subscription["generation"]),
            )
        return event_id

    def list_events(
        self,
        *,
        tenant_id: str,
        principal_id: str,
        page_size: int = 25,
        cursor: str | None = None,
        name: str | None = None,
        job_id: str | None = None,
        work_item_id: str | None = None,
        status: str | None = None,
        after_created_at: float | None = None,
        authorize: Any = None,
    ) -> dict[str, Any]:
        """List caller-owned outbox events and delivery snapshots, read-only."""
        filters = self._validate_list_events_args(
            tenant_id=tenant_id, principal_id=principal_id, page_size=page_size,
            name=name, job_id=job_id, work_item_id=work_item_id,
            status=status, after_created_at=after_created_at, authorize=authorize,
        )
        last = self._decode_list_events_cursor(
            cursor, tenant_id=tenant_id, principal_id=principal_id, filters=filters
        )
        where, parameters = self._build_list_events_where(
            tenant_id=tenant_id, principal_id=principal_id,
            name=name, job_id=job_id, work_item_id=work_item_id,
            status=status, after_created_at=after_created_at, last=last,
        )

        query = (
            "SELECT e.event_id,e.event_key,e.name,e.data_json,e.created_at,"
            "d.subscription_id,d.status AS delivery_status,d.attempts,"
            "d.last_status,d.next_attempt_at,d.lease_until,d.lease_token,"
            "d.generation "
            "FROM event_outbox e "
            "LEFT JOIN event_deliveries d ON d.event_id=e.event_id "
            "WHERE " + " AND ".join(where) +
            " ORDER BY e.created_at,e.event_id,COALESCE(d.subscription_id,'') "
            "LIMIT ?"
        )
        scan_limit = page_size * 10
        parameters.append(scan_limit + 1)

        with self._db() as db:
            rows = db.execute(query, parameters).fetchall()

        scanned = rows[:scan_limit]
        authorized: list[tuple[Any, dict[str, Any]]] = []
        for row in scanned:
            try:
                event_data = json.loads(row["data_json"])
            except (TypeError, ValueError) as exc:
                raise EventStoreError(
                    "INTERNAL", "stored event payload is malformed"
                ) from exc
            if not isinstance(event_data, dict):
                raise EventStoreError("INTERNAL", "stored event payload is malformed")
            if authorize(
                tenant_id=tenant_id,
                principal_id=principal_id,
                event_name=row["name"],
                job_id=event_data.get("job_id"),
                work_item_id=event_data.get("work_item_id"),
                event_data=event_data,
            ) is not True:
                continue
            authorized.append((row, event_data))
            if len(authorized) == page_size + 1:
                break

        has_more = len(authorized) > page_size or len(rows) > scan_limit
        visible = authorized[:page_size]
        items: list[dict[str, Any]] = []
        for row, event_data in visible:
            version = event_data.get("terminal_version")
            if isinstance(version, bool) or not isinstance(version, int):
                version = None
            delivery_status = row["delivery_status"]
            items.append({
                "event_id": row["event_id"],
                "event_key": row["event_key"],
                "name": row["name"],
                "created_at": float(row["created_at"]),
                "terminal_version": version,
                "delivery_status": delivery_status,
                "attempts": int(row["attempts"] or 0),
                "last_status": row["last_status"],
                "next_attempt_at": (
                    int(row["next_attempt_at"])
                    if row["next_attempt_at"] is not None else None
                ),
                "lease_until": (
                    int(row["lease_until"])
                    if row["lease_until"] is not None else None
                ),
                "is_dead_letter": delivery_status == "failed",
                "subscription_id": row["subscription_id"],
                "generation": (
                    int(row["generation"])
                    if row["generation"] is not None else None
                ),
                "lease_token": row["lease_token"],
            })

        next_cursor = None
        if has_more and scanned:
            # Keep the next authorized row reachable; otherwise all scanned
            # rows were checked, so advancing to the batch end is safe.
            row = (
                visible[-1][0]
                if len(authorized) > page_size
                else scanned[-1]
            )
            next_cursor = _encode_events_cursor({
                "v": 1,
                "tenant_id": tenant_id,
                "principal_id": principal_id,
                "filters": filters,
                "last_created_at": float(row["created_at"]),
                "last_event_id": row["event_id"],
                "last_subscription_id": row["subscription_id"] or "",
            })

        return {
            "items": items,
            "next_cursor": next_cursor,
            "has_more": has_more,
        }

    def _validate_subscribe_event_filter(
        self, tenant_id: str, principal_id: str, name: Any, arguments: Any
    ) -> str:
        github_work_item_event = name in {"pr.check_completed", "review.submitted"}
        if name not in {
            "chatgpt.job.completed", "chatgpt.job.failed", "chatgpt.job.cancelled",
            "chatgpt.work_item.completed", "chatgpt.work_item.cancelled",
            "pr.check_completed", "review.submitted",
        } or not isinstance(arguments, dict):
            raise ValueError("unsupported event or invalid arguments")
        work_item_event = name.startswith("chatgpt.work_item.") or github_work_item_event
        filter_key = "work_item_id" if work_item_event else "job_id"
        if set(arguments) - {filter_key} or (
            filter_key in arguments
            and (not isinstance(arguments[filter_key], str) or not arguments[filter_key])
        ):
            raise ValueError("only an optional %s filter is supported for this event" % filter_key)
        resource_id = arguments.get(filter_key)
        if work_item_event and resource_id is not None:
            # WorkItem terminal events are owner-scoped; delegated writers
            # cannot subscribe to another owner's terminal notifications.
            with self._db() as db:
                authority_schema = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='work_item_owners'"
                ).fetchone()
                owner = (
                    db.execute(
                        "SELECT tenant_id, owner_principal_id FROM work_item_owners WHERE work_item_id=?",
                        (resource_id,),
                    ).fetchone()
                    if authority_schema is not None else None
                )
            if authority_schema is not None and (
                owner is None
                or owner["tenant_id"] != tenant_id
                or owner["owner_principal_id"] != principal_id
            ):
                raise ValueError("work_item_id filter must reference a WorkItem owned by the subscriber")
        return filter_key

    def _parse_subscribe_delivery_and_ttl(
        self, params: Mapping[str, Any]
    ) -> tuple[str, str | None, str | None, str | None, str | None, list[str], int | None]:
        delivery = params.get("delivery")
        if not isinstance(delivery, dict):
            raise ValueError("delivery is required")
        target_kind = delivery.get("mode")
        callback_url = secret = target_account = target_role = None
        if target_kind == "webhook":
            callback_url, secret = delivery.get("url"), delivery.get("secret")
            if not isinstance(callback_url, str):
                raise ValueError("delivery.url is required")
            # _post_public_https resolves and validates under the callback's single
            # absolute deadline, then pins that address through TCP/TLS/body I/O.
            _secret_key(secret)
            target_identity = ["webhook", callback_url]
        elif target_kind == "session":
            target_account = delivery.get("account")
            target_role = delivery.get("target_role")
            if not isinstance(target_account, str) or not target_account:
                raise ValueError("delivery.account is required")
            from src.session_ops.wakeup import VALID_ROLES
            if type(target_role) is not str or target_role not in VALID_ROLES:
                raise ValueError("delivery.target_role is not an allowed wakeup role")
            target_identity = ["session", target_account, target_role]
        else:
            raise ValueError("delivery.mode must be webhook or session")
        ttl_ms = params.get("ttlMs", "__omitted__")
        if ttl_ms == "__omitted__":
            expires_at = int(self.clock()) + DEFAULT_TTL_SECONDS
        elif ttl_ms is None:
            expires_at = None
        else:
            if isinstance(ttl_ms, bool) or not isinstance(ttl_ms, int) or not 60_000 <= ttl_ms <= MAX_TTL_SECONDS * 1000:
                raise ValueError("ttlMs is outside the supported range")
            expires_at = int(self.clock()) + ttl_ms // 1000
        return (
            target_kind, callback_url, secret, target_account, target_role,
            target_identity, expires_at,
        )

    def _require_shared_transaction(
        self, db: sqlite3.Connection, mismatch_message: str
    ) -> None:
        if not isinstance(db, sqlite3.Connection) or not db.in_transaction:
            raise ValueError("an active SQLite transaction is required")
        main_path = next(
            (row[2] for row in db.execute("PRAGMA database_list") if row[1] == "main"), ""
        )
        if not main_path or os.path.realpath(main_path) != os.path.realpath(self.database):
            raise ValueError(mismatch_message)

    @staticmethod
    def _validate_job_terminal_claim_args(
        *, status: str, terminal_version: int, tenant_id: str,
        principal_id: str, job_id: str, completed_at: str,
    ) -> None:
        if status not in ("succeeded", "failed", "cancelled"):
            raise ValueError("invalid Job terminal status")
        if type(terminal_version) is not int or terminal_version < 1:
            raise ValueError("terminal_version must be a positive integer")
        if not all(isinstance(value, str) and value for value in (tenant_id, principal_id, job_id, completed_at)):
            raise ValueError("Job terminal event identity and timestamp are required")

    @staticmethod
    def _validate_source_conversation_ids(
        source_conversation_ids: list[str] | None,
    ) -> list[str] | None:
        if source_conversation_ids is None:
            return None
        if not isinstance(source_conversation_ids, list):
            raise ValueError("source_conversation_ids must be a list")
        validated_ids: list[str] = []
        for conversation_id in source_conversation_ids:
            if not isinstance(conversation_id, str) or not conversation_id:
                raise ValueError("source conversation IDs must be non-empty strings")
            validated_ids.append(validate_conversation_id(conversation_id))
        if len(validated_ids) != len(set(validated_ids)):
            raise ValueError("source conversation IDs must be unique")
        return validated_ids

    @staticmethod
    def _validate_list_events_args(
        *, tenant_id: str, principal_id: str, page_size: int,
        name: str | None, job_id: str | None, work_item_id: str | None,
        status: str | None, after_created_at: float | None, authorize: Any,
    ) -> dict[str, Any]:
        for field_name, value in (("tenant_id", tenant_id), ("principal_id", principal_id)):
            if not isinstance(value, str) or not value:
                raise ValueError(f"{field_name} is required")
        if isinstance(page_size, bool) or not isinstance(page_size, int) or not 1 <= page_size <= 50:
            raise ValueError("page_size must be in 1..50")
        for field_name, value in (("name", name), ("job_id", job_id), ("work_item_id", work_item_id)):
            if value is not None and (not isinstance(value, str) or not value or len(value) > 128):
                raise ValueError(f"{field_name} is invalid")
        if status is not None and status not in ("pending", "sending", "delivered", "failed"):
            raise ValueError("status is invalid")
        if after_created_at is not None and (
            isinstance(after_created_at, bool)
            or not isinstance(after_created_at, (int, float))
            or after_created_at < 0
        ):
            raise ValueError("after_created_at must be a non-negative Unix timestamp")
        if not callable(authorize):
            raise PermissionError("event listing requires resource authorization")
        return {
            "name": name, "job_id": job_id, "work_item_id": work_item_id,
            "status": status,
            "after_created_at": float(after_created_at) if after_created_at is not None else None,
        }

    @staticmethod
    def _decode_list_events_cursor(
        cursor: str | None, *, tenant_id: str, principal_id: str, filters: dict[str, Any],
    ) -> tuple[float, str, str] | None:
        if cursor is None:
            return None
        payload = _decode_events_cursor(cursor)
        if (
            payload.get("v") != 1
            or payload.get("tenant_id") != tenant_id
            or payload.get("principal_id") != principal_id
            or payload.get("filters") != filters
        ):
            raise ValueError("events cursor does not match caller or filters")
        try:
            last = (
                float(payload["last_created_at"]),
                str(payload["last_event_id"]),
                str(payload["last_subscription_id"]),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("events cursor position is malformed") from exc
        if (
            not last[1]
            or not isinstance(payload.get("last_created_at"), (int, float))
            or isinstance(payload.get("last_created_at"), bool)
        ):
            raise ValueError("events cursor position is malformed")
        return last

    @staticmethod
    def _build_list_events_where(
        *, tenant_id: str, principal_id: str, name: str | None,
        job_id: str | None, work_item_id: str | None, status: str | None,
        after_created_at: float | None, last: tuple[float, str, str] | None,
    ) -> tuple[list[str], list[Any]]:
        where = ["e.tenant_id=?", "e.principal_id=?"]
        parameters: list[Any] = [tenant_id, principal_id]
        if name is not None:
            where.append("e.name=?")
            parameters.append(name)
        if job_id is not None:
            where.append("json_extract(e.data_json,'$.job_id')=?")
            parameters.append(job_id)
        if work_item_id is not None:
            where.append("json_extract(e.data_json,'$.work_item_id')=?")
            parameters.append(work_item_id)
        if status is not None:
            where.append("d.status=?")
            parameters.append(status)
        if after_created_at is not None:
            where.append("e.created_at>=?")
            parameters.append(float(after_created_at))
        if last is not None:
            where.append("(e.created_at,e.event_id,COALESCE(d.subscription_id,''))>(?,?,?)")
            parameters.extend(last)
        return where, parameters
