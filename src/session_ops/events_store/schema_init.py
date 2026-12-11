from __future__ import annotations
import base64
import hashlib
import hmac
import json
import logging
import os
import random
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
from urllib.parse import quote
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

_LOGGER = logging.getLogger(__name__)
_STARTUP_LOCK_RETRY_DELAYS: tuple[float, ...] = (0.1, 0.25, 0.5, 1.0, 2.0)


class _EventsSchemaInitMixin:
    def __init__(
        self,
        database: str,
        *,
        post_json: Callable[[str, bytes, Mapping[str, str]], tuple[int, bytes]] | None = None,
        clock: Callable[[], float] = time.time,
        encryption_key: bytes | None = None,
        max_hops_per_work_item: int = 16,
        max_consecutive_non_progress_hops: int = 4,
        max_inflight_hops_per_work_item: int = 1,
        recover_inflight: bool = True,
    ) -> None:
        for name, value in (
            ("max_hops_per_work_item", max_hops_per_work_item),
            ("max_consecutive_non_progress_hops", max_consecutive_non_progress_hops),
            ("max_inflight_hops_per_work_item", max_inflight_hops_per_work_item),
        ):
            if type(value) is not int or value < 1:
                raise ValueError(name + " must be a positive integer")
        self.max_hops_per_work_item = max_hops_per_work_item
        self.max_consecutive_non_progress_hops = max_consecutive_non_progress_hops
        self.max_inflight_hops_per_work_item = max_inflight_hops_per_work_item
        self._recover_inflight = bool(recover_inflight)
        if database == ":memory:":
            raise ValueError("MCP Events requires a file-backed SQLite database")
        self.database = (
            database
            if database == ":memory:"
            else os.path.abspath(os.path.expanduser(database))
        )
        # All store instances using this DB share the unsubscribe/delivery
        # barrier. This guarantee is process-local; multi-process MCP is not
        # supported until a cross-process barrier exists.
        self._delivery_lock = _delivery_lock_for_database(database)
        self._dispatcher_wakeup: Callable[[], None] | None = None
        self._enqueue_bridge: Any = None
        self.post_json = post_json or _post_public_https
        self.clock = clock
        self._metrics_lock = threading.Lock()
        self._process_metrics = {
            "callback_count": 0,
            "callback_latency_ms_total": 0,
            "callback_latency_ms_max": 0,
            "callback_status_2xx": 0,
            "callback_status_3xx": 0,
            "callback_status_4xx": 0,
            "callback_status_5xx": 0,
            "callback_status_410": 0,
            "callback_status_413": 0,
            "callback_verification_failures": 0,
            "subscription_refreshes": 0,
            "secret_decryption_failures": 0,
            "sqlite_busy_errors": 0,
        }
        if encryption_key is None or not isinstance(encryption_key, bytes) or len(encryption_key) != 32:
            raise ValueError("a 32-byte encryption_key is required for subscription secret storage")
        self._cipher = AESGCM(encryption_key)
        self._verification_fingerprint_key = hmac.digest(
            encryption_key,
            b"session-ops-mcp-events-callback-verification-fingerprint-v1",
            "sha256",
        )
        self._key_check = hmac.digest(encryption_key, _KEY_CHECK_CONTEXT, "sha256")
        prepare_private_sqlite_path(self.database)
        with self._db() as db:
            self._run_sqlite_lock_retry(lambda: db.executescript(
                """
                PRAGMA journal_mode=WAL;
                PRAGMA synchronous=FULL;
                CREATE TABLE IF NOT EXISTS event_key_metadata (
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                    key_check BLOB NOT NULL
                );
                CREATE TABLE IF NOT EXISTS event_schema_metadata (
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                    version INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS event_subscriptions (
                    id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    principal_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    arguments_json TEXT NOT NULL,
                    callback_url TEXT NOT NULL,
                    secret_enc BLOB NOT NULL,
                    secret_prev_enc BLOB,
                    secret_prev_until INTEGER,
                    expires_at INTEGER,
                    active INTEGER NOT NULL DEFAULT 1,
                    generation INTEGER NOT NULL DEFAULT 1,
                    created_at INTEGER NOT NULL,
                    UNIQUE(tenant_id, principal_id, name, arguments_json, callback_url)
                );
                CREATE TABLE IF NOT EXISTS callback_verifications (
                    tenant_id TEXT NOT NULL,
                    principal_id TEXT NOT NULL,
                    callback_url TEXT NOT NULL,
                    verified_until INTEGER NOT NULL,
                    verification_fingerprint TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY(tenant_id, principal_id, callback_url)
                );
                CREATE TABLE IF NOT EXISTS event_outbox (
                    event_id TEXT PRIMARY KEY,
                    event_key TEXT,
                    tenant_id TEXT NOT NULL,
                    principal_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    data_json TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS event_deliveries (
                    event_id TEXT NOT NULL,
                    subscription_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    next_attempt_at INTEGER NOT NULL DEFAULT 0,
                    last_status INTEGER,
                    lease_until INTEGER,
                    lease_token TEXT,
                    generation INTEGER NOT NULL DEFAULT 1,
                    PRIMARY KEY(event_id, subscription_id),
                    FOREIGN KEY(event_id) REFERENCES event_outbox(event_id),
                    FOREIGN KEY(subscription_id) REFERENCES event_subscriptions(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS github_work_item_pr_bindings (
                    repository_full_name TEXT NOT NULL,
                    pull_request_number INTEGER NOT NULL CHECK(pull_request_number > 0),
                    work_item_id TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    PRIMARY KEY(repository_full_name, pull_request_number, work_item_id)
                );
                CREATE INDEX IF NOT EXISTS idx_github_pr_binding_lookup
                    ON github_work_item_pr_bindings(repository_full_name, pull_request_number);
                CREATE TABLE IF NOT EXISTS github_webhook_audit (
                    audit_id TEXT PRIMARY KEY, delivery_id TEXT, event_name TEXT,
                    outcome TEXT NOT NULL, reason TEXT NOT NULL, created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS session_wakeup_inflight (
                    wakeup_id TEXT PRIMARY KEY,
                    event_id TEXT NOT NULL,
                    subscription_id TEXT NOT NULL,
                    state TEXT NOT NULL CHECK(state IN (
                        'prepared', 'sending', 'accepted',
                        'delivered', 'uncertain', 'dead'
                    )),
                    last_error TEXT,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    UNIQUE(event_id, subscription_id),
                    FOREIGN KEY(event_id, subscription_id)
                        REFERENCES event_deliveries(event_id, subscription_id)
                        ON DELETE CASCADE
                );
                """
            ), "schema_ddl")
            # Run all upgrades of an existing database under one explicit
            # transaction. executescript() is limited to the idempotent
            # bootstrap above; it is not used for transactional migrations.
            self._run_sqlite_lock_retry(lambda: db.execute("BEGIN IMMEDIATE"), "begin_immediate")
            # Older installations may contain ambiguous bindings created by
            # the legacy registration API. Preserve those rows (the resolver
            # already fails closed for them), but enforce PR uniqueness on
            # clean databases. bind_github_pull_request() also checks this
            # invariant under BEGIN IMMEDIATE on every database.
            ambiguous_pr = db.execute(
                """
                SELECT 1
                FROM github_work_item_pr_bindings
                GROUP BY repository_full_name, pull_request_number
                HAVING COUNT(DISTINCT work_item_id) > 1
                LIMIT 1
                """
            ).fetchone()
            if ambiguous_pr is None:
                db.execute(
                    """
                    CREATE UNIQUE INDEX IF NOT EXISTS
                        ux_github_pr_binding_one_work_item
                    ON github_work_item_pr_bindings(
                        repository_full_name, pull_request_number
                    )
                    """
                )
            subscription_columns = {row["name"] for row in db.execute("PRAGMA table_info(event_subscriptions)")}
            if "generation" not in subscription_columns:
                db.execute("ALTER TABLE event_subscriptions ADD COLUMN generation INTEGER NOT NULL DEFAULT 1")
            delivery_columns = {row["name"] for row in db.execute("PRAGMA table_info(event_deliveries)")}
            if "generation" not in delivery_columns:
                db.execute("ALTER TABLE event_deliveries ADD COLUMN generation INTEGER NOT NULL DEFAULT 1")
            if "ack_idempotency_key" not in delivery_columns:
                db.execute(
                    "ALTER TABLE event_deliveries "
                    "ADD COLUMN ack_idempotency_key TEXT"
                )
            if "ack_outcome" not in delivery_columns:
                db.execute(
                    "ALTER TABLE event_deliveries "
                    "ADD COLUMN ack_outcome TEXT"
                )
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_event_deliveries_ack_key "
                "ON event_deliveries(ack_idempotency_key) "
                "WHERE ack_idempotency_key IS NOT NULL"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_event_deliveries_status_event "
                "ON event_deliveries(status, event_id)"
            )
            for ddl in (
                "CREATE INDEX IF NOT EXISTS idx_event_deliveries_sub_status ON event_deliveries(subscription_id, status)",
                "CREATE INDEX IF NOT EXISTS idx_event_subscriptions_active_expiry ON event_subscriptions(active, expires_at, id)",
                "CREATE INDEX IF NOT EXISTS idx_event_subscriptions_active_created ON event_subscriptions(active, created_at, id)",
                "CREATE INDEX IF NOT EXISTS idx_callback_verifications_verified_until ON callback_verifications(verified_until)",
            ):
                db.execute(ddl)
            key_metadata = db.execute(
                "SELECT key_check FROM event_key_metadata WHERE singleton=1"
            ).fetchone()
            if key_metadata is None:
                # Upgrade older event databases only after proving that the
                # supplied key can decrypt every existing subscription secret.
                encrypted_rows = db.execute(
                    "SELECT id, secret_enc, secret_prev_enc FROM event_subscriptions"
                ).fetchall()
                try:
                    for encrypted_row in encrypted_rows:
                        self._decrypt_secret(encrypted_row["id"], encrypted_row["secret_enc"])
                        if encrypted_row["secret_prev_enc"] is not None:
                            self._decrypt_secret(encrypted_row["id"], encrypted_row["secret_prev_enc"])
                except (InvalidTag, ValueError, UnicodeDecodeError) as exc:
                    raise RuntimeError(
                        "MCP Events encryption key does not decrypt existing subscriptions; "
                        "restore the matching key or require re-subscription"
                    ) from exc
                db.execute(
                    "INSERT INTO event_key_metadata(singleton, key_check) VALUES (1, ?)",
                    (self._key_check,),
                )
            elif (
                not isinstance(key_metadata["key_check"], bytes)
                or len(key_metadata["key_check"]) != 32
                or not hmac.compare_digest(key_metadata["key_check"], self._key_check)
            ):
                raise RuntimeError(
                    "MCP Events encryption key does not match the database; "
                    "restore the matching key or require re-subscription"
                )
            schema_metadata = db.execute(
                "SELECT version FROM event_schema_metadata WHERE singleton=1"
            ).fetchone()
            current_schema_version = int(schema_metadata["version"]) if schema_metadata else 1
            if current_schema_version > EVENT_SCHEMA_VERSION:
                raise RuntimeError("MCP Events database schema is newer than this server")
            if current_schema_version < 2:
                # Version 2 removes the application-defined destination
                # conversation_id filter. ChatGPT's callback URL is the
                # destination bound to the subscribed Work chat. Old
                # subscriptions used the former, misleading filter semantics;
                # deactivate them and require ChatGPT to subscribe again.
                legacy_ids = db.execute(
                    "SELECT id FROM event_subscriptions WHERE active=1"
                ).fetchall()
                for legacy in legacy_ids:
                    db.execute(
                        "UPDATE event_subscriptions SET active=0, generation=generation+1 WHERE id=?",
                        (legacy["id"],),
                    )
                    db.execute(
                        "UPDATE event_deliveries SET status='failed', last_status=410, next_attempt_at=0, lease_until=NULL, lease_token=NULL WHERE subscription_id=? AND status IN ('pending','sending')",
                        (legacy["id"],),
                    )
            if current_schema_version < 4:
                # Version 4 binds the 24-hour callback verification cache to
                # the exact subscription ID and signing secret. Version 3
                # stored only secret_fingerprint; add a new column rather
                # than renaming/dropping it so existing v3 databases migrate
                # without losing their historical cache evidence. The new
                # column defaults empty, forcing one fresh challenge.
                verification_columns = {
                    row["name"] for row in db.execute("PRAGMA table_info(callback_verifications)")
                }
                if "verification_fingerprint" not in verification_columns:
                    db.execute(
                        "ALTER TABLE callback_verifications ADD COLUMN verification_fingerprint TEXT NOT NULL DEFAULT ''"
                    )
                db.execute(
                    "INSERT INTO event_schema_metadata(singleton, version) VALUES (1, ?) "
                    "ON CONFLICT(singleton) DO UPDATE SET version=excluded.version",
                    (4,),
                )
            else:
                verification_columns = {
                    row["name"] for row in db.execute("PRAGMA table_info(callback_verifications)")
                }
                if "verification_fingerprint" not in verification_columns:
                    raise RuntimeError("MCP Events callback verification schema is incomplete")
            # Version 6 adds session delivery targets and durable
            # reconciliation records. Existing webhook subscriptions
            # remain webhook subscriptions.
            if current_schema_version < 6:
                subscription_columns = {
                    row["name"]
                    for row in db.execute("PRAGMA table_info(event_subscriptions)")
                }
                for column, declaration in (
                    ("target_kind", "TEXT NOT NULL DEFAULT 'webhook'"),
                    ("target_account", "TEXT"),
                    ("target_role", "TEXT"),
                ):
                    if column not in subscription_columns:
                        db.execute(
                            "ALTER TABLE event_subscriptions ADD COLUMN "
                            + column + " " + declaration
                        )

                db.execute("""
                    CREATE TABLE IF NOT EXISTS session_wakeup_inflight (
                        wakeup_id TEXT PRIMARY KEY,
                        event_id TEXT NOT NULL,
                        subscription_id TEXT NOT NULL,
                        state TEXT NOT NULL CHECK(state IN (
                            'prepared', 'sending', 'accepted',
                            'delivered', 'uncertain', 'dead'
                        )),
                        last_error TEXT,
                        created_at INTEGER NOT NULL,
                        updated_at INTEGER NOT NULL,
                        UNIQUE(event_id, subscription_id),
                        FOREIGN KEY(event_id, subscription_id)
                            REFERENCES event_deliveries(event_id, subscription_id)
                            ON DELETE CASCADE
                    )
                """)

                db.execute("""
                    CREATE INDEX IF NOT EXISTS
                    idx_session_wakeup_recovery
                    ON session_wakeup_inflight(state, updated_at)
                """)

                db.execute(
                    "UPDATE event_schema_metadata SET version=6 WHERE singleton=1"
                )

            # Version 5 adds stable logical identity without changing any
            # existing external event_id. Historical events are assigned a
            # non-replay namespace based on their already-persisted ID.
            outbox_columns = {
                row["name"] for row in db.execute("PRAGMA table_info(event_outbox)")
            }
            if "event_key" not in outbox_columns:
                db.execute("ALTER TABLE event_outbox ADD COLUMN event_key TEXT")
            db.execute(
                "UPDATE event_outbox SET event_key='legacy:event:' || event_id "
                "WHERE event_key IS NULL OR event_key=''"
            )
            db.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_event_outbox_event_key "
                "ON event_outbox(event_key)"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_event_outbox_name_event_id "
                "ON event_outbox(name, event_id)"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_event_outbox_created_at "
                "ON event_outbox(created_at)"
            )
            db.execute(
                "CREATE TRIGGER IF NOT EXISTS trg_event_outbox_event_key_required "
                "BEFORE INSERT ON event_outbox WHEN NEW.event_key IS NULL OR NEW.event_key='' "
                "BEGIN SELECT RAISE(ABORT, 'event_outbox.event_key is required'); END"
            )
            if current_schema_version < 7:
                inflight_columns = {
                    row["name"]
                    for row in db.execute("PRAGMA table_info(session_wakeup_inflight)")
                }
                if "created_at" not in inflight_columns:
                    db.execute(
                        "ALTER TABLE session_wakeup_inflight "
                        "ADD COLUMN created_at INTEGER NOT NULL DEFAULT 0"
                    )

                # Rebuild the legacy table: prompt_path, send_log_path and
                # conversation_id are unused, and their NOT NULL constraints
                # prevent inserting a durable wakeup intent.
                db.execute("""
                    CREATE TABLE session_wakeup_inflight_new (
                        wakeup_id TEXT PRIMARY KEY,
                        event_id TEXT NOT NULL,
                        subscription_id TEXT NOT NULL,
                        state TEXT NOT NULL CHECK(state IN (
                            'prepared', 'sending', 'accepted',
                            'delivered', 'uncertain', 'dead'
                        )),
                        last_error TEXT,
                        created_at INTEGER NOT NULL,
                        updated_at INTEGER NOT NULL,
                        UNIQUE(event_id, subscription_id),
                        FOREIGN KEY(event_id, subscription_id)
                            REFERENCES event_deliveries(event_id, subscription_id)
                            ON DELETE CASCADE
                    )
                """)
                db.execute("""
                    INSERT INTO session_wakeup_inflight_new
                        (wakeup_id, event_id, subscription_id, state,
                         last_error, created_at, updated_at)
                    SELECT wakeup_id, event_id, subscription_id, state,
                           last_error, created_at, updated_at
                    FROM session_wakeup_inflight
                """)
                db.execute("DROP TABLE session_wakeup_inflight")
                db.execute(
                    "ALTER TABLE session_wakeup_inflight_new "
                    "RENAME TO session_wakeup_inflight"
                )
                db.execute(
                    "CREATE INDEX IF NOT EXISTS idx_session_wakeup_recovery "
                    "ON session_wakeup_inflight(state, updated_at)"
                )

            # Version 8: SO-MCP-owned durable Hop identity. This is additive;
            # legacy session_wakeup_inflight remains the dispatcher compatibility
            # surface while the Hop row preserves the durable correlation.
            db.execute("""
                CREATE TABLE IF NOT EXISTS so_wakeup_hops (
                    hop_id TEXT PRIMARY KEY,
                    wakeup_event_id TEXT NOT NULL UNIQUE,
                    event_id TEXT NOT NULL,
                    causation_id TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL UNIQUE,
                    work_item_id TEXT NOT NULL,
                    expected_work_item_version INTEGER,
                    delivery_id TEXT,
                    execution_attempt_id TEXT,
                    repository TEXT,
                    branch TEXT,
                    base_sha TEXT,
                    target_revision TEXT,
                    objective_digest TEXT,
                    allowed_action_set_digest TEXT,
                    authenticated_principal TEXT,
                    capability_grant_id TEXT,
                    capability_epoch INTEGER,
                    so_lease_id TEXT,
                    so_fencing_epoch INTEGER,
                    scheduler_lease_id TEXT,
                    scheduler_lease_epoch INTEGER,
                    context_request_id TEXT,
                    context_digest TEXT,
                    prompt_digest TEXT,
                    policy_version TEXT,
                    session_create_request_id TEXT,
                    session_create_idempotency_key TEXT,
                    session_create_state TEXT,
                    session_send_request_id TEXT,
                    session_send_idempotency_key TEXT,
                    session_send_state TEXT,
                    execution_state TEXT,
                    so_lease_state TEXT,
                    scheduler_lease_state TEXT,
                    ci_state TEXT,
                    github_reconciliation_state TEXT,
                    work_item_version_verified INTEGER NOT NULL DEFAULT 0 CHECK(work_item_version_verified IN (0,1)),
                    work_item_eligible INTEGER NOT NULL DEFAULT 0 CHECK(work_item_eligible IN (0,1)),
                    fresh_authority_available INTEGER NOT NULL DEFAULT 0 CHECK(fresh_authority_available IN (0,1)),
                    eligibility_hold INTEGER NOT NULL DEFAULT 1 CHECK(eligibility_hold IN (0,1)),
                    candidate_sha TEXT,
                    candidate_tree_sha TEXT,
                    changed_path_digest TEXT,
                    evidence_bundle_id TEXT,
                    evidence_bundle_digest TEXT,
                    verification_receipt_id TEXT,
                    verification_receipt_digest TEXT,
                    publication_reservation_id TEXT,
                    publication_attempt_id TEXT,
                    publication_state TEXT,
                    reconciliation_state TEXT,
                    repair_round INTEGER,
                    execution_attempt_count INTEGER,
                    target_role TEXT NOT NULL,
                    chain_depth INTEGER NOT NULL DEFAULT 0 CHECK(chain_depth >= 0 AND chain_depth <= 4),
                    next_role TEXT,
                    expected_state TEXT,
                    result_ref TEXT,
                    session_id TEXT,
                    job_id TEXT,
                    account TEXT NOT NULL,
                    dispatch_state TEXT NOT NULL CHECK(dispatch_state IN (
                        'ACCEPTED', 'DISPATCHING', 'SENT', 'SENT_WITH_LINK_ERROR',
                        'CONFIRMED_NOT_SENT', 'OUTCOME_UNKNOWN', 'FAILED_FINAL'
                    )),
                    terminal_disposition TEXT CHECK(terminal_disposition IS NULL OR terminal_disposition IN (
                        'COMPLETED_AND_RECONCILED', 'FAILED_EXECUTION', 'REJECTED_BY_POLICY',
                        'CANCELLED', 'REPAIR_BUDGET_EXHAUSTED',
                        'PUBLICATION_RECONCILIATION_BLOCKED', 'EVIDENCE_REJECTED',
                        'AUTHORITY_EXPIRED', 'MANUAL_REVIEW_REQUIRED'
                    )),
                    terminal_reason TEXT,
                    terminal_evidence_json TEXT,
                    receipt_json TEXT,
                    receipt_expires_at INTEGER CHECK(receipt_expires_at IS NULL OR receipt_expires_at > created_at),
                    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK(attempt_count >= 0),
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                )
            """)
            db.execute("CREATE INDEX IF NOT EXISTS idx_so_wakeup_hops_work_item ON so_wakeup_hops(work_item_id, created_at)")
            db.execute("CREATE INDEX IF NOT EXISTS idx_so_wakeup_hops_dispatch ON so_wakeup_hops(dispatch_state, updated_at)")
            db.execute("CREATE INDEX IF NOT EXISTS idx_so_wakeup_hops_job ON so_wakeup_hops(job_id) WHERE job_id IS NOT NULL")
            terminal_guard = """
                SELECT CASE WHEN NEW.terminal_disposition IS NOT NULL AND (
                    NEW.terminal_reason IS NULL OR length(trim(NEW.terminal_reason))=0 OR
                    NEW.terminal_evidence_json IS NULL OR json_valid(NEW.terminal_evidence_json)=0 OR
                    COALESCE(json_type(NEW.terminal_evidence_json), '') <> 'object' OR
                    NOT EXISTS (SELECT 1 FROM json_each(NEW.terminal_evidence_json)) OR
                    COALESCE(NEW.session_create_state, '') <> 'RECONCILED' OR
                    COALESCE(NEW.session_send_state, '') <> 'RECONCILED' OR
                    COALESCE(NEW.execution_state, '') NOT IN ('COMPLETED','SAFE_TERMINATED','NOT_STARTED') OR
                    COALESCE(NEW.so_lease_state, '') <> 'NO_STALE_WRITER' OR
                    COALESCE(NEW.scheduler_lease_state, '') <> 'NO_STALE_WRITER' OR
                    COALESCE(NEW.publication_state, '') NOT IN ('RECONCILED','BLOCKED','NOT_APPLICABLE') OR
                    COALESCE(NEW.ci_state, '') NOT IN ('RECONCILED','NOT_APPLICABLE') OR
                    COALESCE(NEW.github_reconciliation_state, '') NOT IN ('RECONCILED','NOT_APPLICABLE') OR
                    COALESCE(NEW.work_item_version_verified, 0) <> 1 OR
                    (COALESCE(NEW.work_item_eligible, 0) <> 1 AND NEW.terminal_disposition NOT IN ('AUTHORITY_EXPIRED','PUBLICATION_RECONCILIATION_BLOCKED','MANUAL_REVIEW_REQUIRED')) OR
                    NEW.expected_work_item_version IS NULL OR NEW.objective_digest IS NULL OR
                    (COALESCE(NEW.fresh_authority_available, 0) <> 1 AND NEW.terminal_disposition NOT IN ('AUTHORITY_EXPIRED','PUBLICATION_RECONCILIATION_BLOCKED','MANUAL_REVIEW_REQUIRED')) OR
                    (COALESCE(NEW.eligibility_hold, 1) <> 0 AND NEW.terminal_disposition NOT IN ('AUTHORITY_EXPIRED','PUBLICATION_RECONCILIATION_BLOCKED','MANUAL_REVIEW_REQUIRED')) OR
                    (COALESCE(NEW.publication_state, '') = 'BLOCKED' AND NEW.terminal_disposition <> 'PUBLICATION_RECONCILIATION_BLOCKED') OR
                    COALESCE(NEW.reconciliation_state, '') <> 'RECONCILED' OR
                    (NEW.candidate_sha IS NOT NULL AND (
                        NEW.candidate_tree_sha IS NULL OR NEW.changed_path_digest IS NULL OR
                        NEW.evidence_bundle_id IS NULL OR NEW.evidence_bundle_digest IS NULL OR
                        NEW.verification_receipt_id IS NULL OR NEW.verification_receipt_digest IS NULL
                    ))
                ) THEN RAISE(ABORT, 'Hop terminal disposition requires complete authoritative reconciliation') END;
            """
            db.execute("DROP TRIGGER IF EXISTS trg_so_wakeup_hop_terminal_update")
            db.execute("CREATE TRIGGER trg_so_wakeup_hop_terminal_update BEFORE UPDATE OF terminal_disposition ON so_wakeup_hops BEGIN " + terminal_guard + " END")
            # Once terminal disposition is committed, its reconciliation
            # checkpoints are immutable. Otherwise a later UPDATE could
            # rewrite the evidence that originally justified terminality.
            terminal_checkpoint_fields = (
                "execution_state", "so_lease_state", "scheduler_lease_state",
                "publication_state", "ci_state", "github_reconciliation_state",
                "expected_work_item_version", "work_item_version_verified",
                "work_item_eligible", "objective_digest", "fresh_authority_available",
                "eligibility_hold", "reconciliation_state", "terminal_disposition",
                "terminal_reason", "terminal_evidence_json",
            )
            terminal_checkpoint_changed = " OR ".join(
                "OLD.{0} IS NOT NEW.{0}".format(column)
                for column in terminal_checkpoint_fields
            )
            db.execute("DROP TRIGGER IF EXISTS trg_so_wakeup_hop_terminal_checkpoint_immutable")
            db.execute(
                "CREATE TRIGGER trg_so_wakeup_hop_terminal_checkpoint_immutable "
                "BEFORE UPDATE ON so_wakeup_hops "
                "WHEN OLD.terminal_disposition IS NOT NULL AND (" +
                terminal_checkpoint_changed + ") "
                "BEGIN SELECT RAISE(ABORT, 'terminal Hop reconciliation checkpoints are immutable'); END"
            )
            db.execute("DROP TRIGGER IF EXISTS trg_so_wakeup_hop_terminal_insert")
            db.execute("CREATE TRIGGER trg_so_wakeup_hop_terminal_insert BEFORE INSERT ON so_wakeup_hops BEGIN " + terminal_guard + " END")
            db.execute("DROP TRIGGER IF EXISTS trg_so_wakeup_hop_dispatch_transition")
            db.execute("""
                CREATE TRIGGER trg_so_wakeup_hop_dispatch_transition
                BEFORE UPDATE OF dispatch_state ON so_wakeup_hops
                WHEN NOT (
                    OLD.dispatch_state=NEW.dispatch_state OR
                    (OLD.dispatch_state='ACCEPTED' AND NEW.dispatch_state IN ('DISPATCHING','CONFIRMED_NOT_SENT','FAILED_FINAL')) OR
                    (OLD.dispatch_state='DISPATCHING' AND NEW.dispatch_state IN ('SENT','SENT_WITH_LINK_ERROR','CONFIRMED_NOT_SENT','OUTCOME_UNKNOWN','FAILED_FINAL')) OR
                    (OLD.dispatch_state='CONFIRMED_NOT_SENT' AND NEW.dispatch_state IN ('DISPATCHING','FAILED_FINAL')) OR
                    (OLD.dispatch_state='OUTCOME_UNKNOWN' AND NEW.dispatch_state='SENT') OR
                    (OLD.dispatch_state='SENT_WITH_LINK_ERROR' AND NEW.dispatch_state='SENT')
                )
                BEGIN SELECT RAISE(ABORT, 'invalid durable Hop dispatch-state transition'); END
            """)
            db.execute("DROP TRIGGER IF EXISTS trg_so_wakeup_hop_identity_immutable")
            db.execute("""
                CREATE TRIGGER trg_so_wakeup_hop_identity_immutable
                BEFORE UPDATE ON so_wakeup_hops
                WHEN OLD.hop_id IS NOT NEW.hop_id OR OLD.wakeup_event_id IS NOT NEW.wakeup_event_id OR
                     OLD.event_id IS NOT NEW.event_id OR OLD.causation_id IS NOT NEW.causation_id OR
                     OLD.idempotency_key IS NOT NEW.idempotency_key OR OLD.work_item_id IS NOT NEW.work_item_id OR
                     OLD.delivery_id IS NOT NEW.delivery_id OR OLD.target_role IS NOT NEW.target_role OR
                     OLD.chain_depth IS NOT NEW.chain_depth OR
                     OLD.execution_attempt_id IS NOT NEW.execution_attempt_id OR OLD.job_id IS NOT NEW.job_id OR
                     OLD.account IS NOT NEW.account OR OLD.created_at IS NOT NEW.created_at OR
                     (OLD.session_id IS NOT NULL AND OLD.session_id IS NOT NEW.session_id) OR
                     (OLD.receipt_json IS NOT NULL AND OLD.receipt_json IS NOT NEW.receipt_json) OR
                     (OLD.receipt_expires_at IS NOT NULL AND OLD.receipt_expires_at IS NOT NEW.receipt_expires_at) OR
                     (OLD.terminal_disposition IS NOT NULL AND OLD.terminal_disposition IS NOT NEW.terminal_disposition) OR
                     (OLD.terminal_reason IS NOT NULL AND OLD.terminal_reason IS NOT NEW.terminal_reason) OR
                     (OLD.terminal_evidence_json IS NOT NULL AND OLD.terminal_evidence_json IS NOT NEW.terminal_evidence_json) OR
                     NEW.attempt_count < OLD.attempt_count OR NEW.attempt_count > OLD.attempt_count + 1
                BEGIN SELECT RAISE(ABORT, 'durable Hop identity/checkpoint is immutable'); END
            """)
            # A DISPATCHING row at process startup has no recorded result; it
            # may have crossed the remote acceptance boundary. Never replay it.
            if self._recover_inflight:
                db.execute(
                    "UPDATE so_wakeup_hops "
                    "SET dispatch_state='OUTCOME_UNKNOWN', "
                    "updated_at=strftime('%s','now') "
                    "WHERE dispatch_state='DISPATCHING'"
                )
            db.execute(
                "INSERT INTO event_schema_metadata(singleton, version) VALUES (1, ?) "
                "ON CONFLICT(singleton) DO UPDATE SET version=excluded.version",
                (EVENT_SCHEMA_VERSION,),
            )
            db.commit()

    @staticmethod
    def _is_sqlite_lock_error(exc: BaseException) -> bool:
        if not isinstance(exc, sqlite3.OperationalError):
            return False
        message = str(exc).lower()
        return "locked" in message or "busy" in message

    def _run_sqlite_lock_retry(self, operation: Callable[[], Any], label: str) -> None:
        max_attempts = len(_STARTUP_LOCK_RETRY_DELAYS) + 1
        for attempt in range(max_attempts):
            try:
                operation()
                return
            except sqlite3.OperationalError as exc:
                if not self._is_sqlite_lock_error(exc) or attempt >= len(_STARTUP_LOCK_RETRY_DELAYS):
                    raise
                base_delay = _STARTUP_LOCK_RETRY_DELAYS[attempt]
                delay = base_delay + random.uniform(0.0, base_delay * 0.25)
                _LOGGER.warning(
                    "mcp_events_startup_sqlite_locked_retrying step=%s attempt=%d/%d delay_s=%.3f error=%s",
                    label,
                    attempt + 1,
                    max_attempts,
                    delay,
                    exc,
                )
                time.sleep(delay)

    def _connect(self) -> sqlite3.Connection:
        prepare_private_sqlite_path(self.database)
        db = sqlite3.connect(self.database, timeout=10.0)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA busy_timeout=10000")
            secure_sqlite_artifacts(self.database)
            return db
        except BaseException:
            db.close()
            raise

    @contextmanager
    def _db(self):
        db = self._connect()
        try:
            yield db
            db.commit()
        except Exception as exc:
            if isinstance(exc, sqlite3.OperationalError) and (
                "locked" in str(exc).lower() or "busy" in str(exc).lower()
            ):
                self._increment_metric("sqlite_busy_errors")
            db.rollback()
            raise
        finally:
            try:
                # The first WAL transition or a later write may create
                # sidecars after _connect() has returned.
                secure_sqlite_artifacts(self.database)
            finally:
                db.close()

    @contextmanager
    def _readonly_db(self):
        # Read paths must not create directories, tighten file permissions, or
        # create a missing database. Initialization and writes own those
        # filesystem responsibilities through __init__/_connect/_db.
        database_uri = "file:%s?mode=ro" % quote(self.database, safe="/")
        db = sqlite3.connect(database_uri, timeout=10.0, uri=True)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA busy_timeout=10000")
            db.execute("PRAGMA query_only=ON")
            yield db
        except Exception as exc:
            if isinstance(exc, sqlite3.OperationalError) and (
                "locked" in str(exc).lower() or "busy" in str(exc).lower()
            ):
                self._increment_metric("sqlite_busy_errors")
            raise
        finally:
            db.close()

    def _increment_metric(self, name: str, amount: int = 1) -> None:
        with self._metrics_lock:
            self._process_metrics[name] = self._process_metrics.get(name, 0) + amount

    def _post_with_metrics(
        self, url: str, body: bytes, headers: Mapping[str, str]
    ) -> tuple[int, bytes]:
        started = time.monotonic()
        status = 599
        try:
            status, response = self.post_json(url, body, headers)
            return status, response
        finally:
            elapsed_ms = max(0, int((time.monotonic() - started) * 1000))
            with self._metrics_lock:
                self._process_metrics["callback_count"] += 1
                self._process_metrics["callback_latency_ms_total"] += elapsed_ms
                self._process_metrics["callback_latency_ms_max"] = max(
                    self._process_metrics["callback_latency_ms_max"], elapsed_ms
                )
                status_code = status if isinstance(status, int) and not isinstance(status, bool) else 599
                status_class = status_code // 100
                metric = "callback_status_%dxx" % status_class
                if metric in self._process_metrics:
                    self._process_metrics[metric] += 1
                if status_code == 410:
                    self._process_metrics["callback_status_410"] += 1
                elif status_code == 413:
                    self._process_metrics["callback_status_413"] += 1

    def health_snapshot(self) -> dict[str, Any]:
        """Return bounded aggregate health data; never expose IDs, URLs, or payloads."""
        now = float(self.clock())
        with self._readonly_db() as db:
            delivery_row = db.execute(
                """SELECT
                     COALESCE(SUM(CASE WHEN status='pending' THEN 1 ELSE 0 END), 0) AS pending,
                     COALESCE(SUM(CASE WHEN status='sending' THEN 1 ELSE 0 END), 0) AS sending,
                     COALESCE(SUM(CASE WHEN status='delivered' THEN 1 ELSE 0 END), 0) AS delivered,
                     COALESCE(SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END), 0) AS failed,
                     COALESCE(SUM(attempts), 0) AS attempts,
                     COALESCE(SUM(CASE WHEN status='failed' AND attempts>=? THEN 1 ELSE 0 END), 0) AS retry_exhausted,
                     COALESCE(SUM(CASE WHEN last_status BETWEEN 200 AND 299 THEN 1 ELSE 0 END), 0) AS status_2xx,
                     COALESCE(SUM(CASE WHEN last_status BETWEEN 300 AND 399 THEN 1 ELSE 0 END), 0) AS status_3xx,
                     COALESCE(SUM(CASE WHEN last_status BETWEEN 400 AND 499 THEN 1 ELSE 0 END), 0) AS status_4xx,
                     COALESCE(SUM(CASE WHEN last_status BETWEEN 500 AND 599 THEN 1 ELSE 0 END), 0) AS status_5xx,
                     COALESCE(SUM(CASE WHEN last_status IS NOT NULL AND (last_status < 200 OR last_status > 599) THEN 1 ELSE 0 END), 0) AS status_other
                   FROM event_deliveries""",
                (MAX_DELIVERY_ATTEMPTS,),
            ).fetchone()
            subscription_row = db.execute(
                """SELECT
                     SUM(CASE WHEN active=1 AND (expires_at IS NULL OR expires_at>?) THEN 1 ELSE 0 END) AS active,
                     SUM(CASE WHEN active=1 AND expires_at IS NOT NULL AND expires_at<=? THEN 1 ELSE 0 END) AS expired,
                     SUM(CASE WHEN active=0 THEN 1 ELSE 0 END) AS inactive
                   FROM event_subscriptions""",
                (int(now), int(now)),
            ).fetchone()
            oldest_row = db.execute(
                """SELECT MIN(e.created_at) AS oldest
                   FROM event_deliveries d JOIN event_outbox e ON e.event_id=d.event_id
                   WHERE d.status IN ('pending','sending')"""
            ).fetchone()
            outbox_count = int(db.execute("SELECT count(*) FROM event_outbox").fetchone()[0])
            events_without_subscribers = int(
                db.execute(
                    """SELECT count(*) FROM event_outbox e
                       WHERE e.name='chatgpt.job.completed'
                         AND NOT EXISTS (
                             SELECT 1 FROM event_deliveries d WHERE d.event_id=e.event_id
                         )"""
                ).fetchone()[0]
            )
        database_path = Path(self.database)
        try:
            database_bytes = database_path.stat().st_size
        except OSError:
            database_bytes = 0
        try:
            wal_bytes = Path(str(database_path) + "-wal").stat().st_size
        except OSError:
            wal_bytes = 0
        with self._metrics_lock:
            process_metrics = dict(self._process_metrics)
        oldest = oldest_row["oldest"]
        failed_count = int(delivery_row["failed"])
        last_status_class = {
            label: int(delivery_row[col])
            for label, col in (
                ("2xx", "status_2xx"),
                ("3xx", "status_3xx"),
                ("4xx", "status_4xx"),
                ("5xx", "status_5xx"),
                ("other", "status_other"),
            )
            if int(delivery_row[col]) > 0
        }
        return {
            "outbox": {
                "events": outbox_count,
                "events_without_subscribers": events_without_subscribers,
                "pending": int(delivery_row["pending"]),
                "sending": int(delivery_row["sending"]),
                "delivered": int(delivery_row["delivered"]),
                "failed": failed_count,
                "dead_letter": failed_count,
                "retry_exhausted": int(delivery_row["retry_exhausted"]),
                "attempts": int(delivery_row["attempts"]),
                "oldest_pending_age_seconds": (
                    max(0, int(now - float(oldest))) if oldest is not None else 0
                ),
                "last_status_class": last_status_class,
            },
            "subscriptions": {
                "active": int(subscription_row["active"] or 0),
                "expired": int(subscription_row["expired"] or 0),
                "inactive": int(subscription_row["inactive"] or 0),
            },
            "callbacks": process_metrics,
            "storage": {
                "database_bytes": database_bytes,
                "wal_bytes": wal_bytes,
            },
        }

    def _encrypt_secret(self, subscription_id: str, secret: str) -> bytes:
        nonce = secrets.token_bytes(12)
        ciphertext = self._cipher.encrypt(nonce, secret.encode("utf-8"), subscription_id.encode("utf-8"))
        return nonce + ciphertext

    def _decrypt_secret(self, subscription_id: str, encrypted: bytes) -> str:
        if not isinstance(encrypted, bytes) or len(encrypted) < 29:
            raise ValueError("stored webhook secret is malformed")
        plaintext = self._cipher.decrypt(encrypted[:12], encrypted[12:], subscription_id.encode("utf-8"))
        return plaintext.decode("utf-8")

    @staticmethod
    def _identity(auth: Any) -> tuple[str, str]:
        principal = getattr(auth, "principal", None)
        tenant_id = getattr(principal, "tenant_id", None)
        principal_id = getattr(principal, "principal_id", None)
        if not isinstance(tenant_id, str) or not tenant_id or not isinstance(principal_id, str) or not principal_id:
            raise PermissionError("verified MCP principal is required")
        return tenant_id, principal_id
