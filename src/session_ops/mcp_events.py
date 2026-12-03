"""SQLite-backed MCP Events subscription and webhook delivery implementation.

The service launcher enables this module only when a private encryption key
file is explicitly configured. WorkItem terminal transitions insert completion
events into this same SQLite database and transaction; delivery is handled by
the in-process dispatcher.
"""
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

MAX_EVENT_BYTES = 256 * 1024
MAX_CALLBACK_RESPONSE_BYTES = 4096
DEFAULT_TTL_SECONDS = 7 * 24 * 60 * 60
MAX_TTL_SECONDS = 90 * 24 * 60 * 60
MAX_DELIVERY_ATTEMPTS = 5
EVENT_SCHEMA_VERSION = 8
DELIVERY_LEASE_SECONDS = 30

SESSION_WAKEUP_PREPARED = "prepared"
SESSION_WAKEUP_SENDING = "sending"
SESSION_WAKEUP_ACCEPTED = "accepted"
SESSION_WAKEUP_DELIVERED = "delivered"
SESSION_WAKEUP_UNCERTAIN = "uncertain"
SESSION_WAKEUP_DEAD = "dead"

SESSION_FAILURE_STATUS = {
    "AUTH_INVALID": 401,
    "SESSION_NOT_FOUND": 404,
    "RATE_LIMIT": 429,
    "TIMEOUT": 599,
    "CONTENT_TOO_LARGE": 413,
    "CHAIN_DEPTH_EXCEEDED": 460,
    "QUOTA_EXHAUSTED": 461,
}
_KEY_CHECK_CONTEXT = b"chatgpt-session-ops:mcp-events:encryption-key-check:v1"
_DELIVERY_LOCKS_GUARD = threading.Lock()
_DELIVERY_LOCKS: weakref.WeakValueDictionary[str, Any] = weakref.WeakValueDictionary()


class _DeliveryBarrier:
    """Shared-reader delivery barrier; unsubscribe waits for all in-flight callbacks."""

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._readers = 0
        self._writer = False
        self._waiting_writers = 0

    @contextmanager
    def delivery(self):
        with self._condition:
            while self._writer or self._waiting_writers:
                self._condition.wait()
            self._readers += 1
        try:
            yield
        finally:
            with self._condition:
                self._readers -= 1
                if self._readers == 0:
                    self._condition.notify_all()

    @contextmanager
    def unsubscribe(self):
        with self._condition:
            self._waiting_writers += 1
            try:
                while self._writer or self._readers:
                    self._condition.wait()
                self._writer = True
            finally:
                self._waiting_writers -= 1
        try:
            yield
        finally:
            with self._condition:
                self._writer = False
                self._condition.notify_all()


def _delivery_lock_for_database(database: str) -> _DeliveryBarrier:
    """Return one shared delivery/unsubscribe barrier for this database."""
    key = os.path.realpath(os.path.abspath(database))
    with _DELIVERY_LOCKS_GUARD:
        lock = _DELIVERY_LOCKS.get(key)
        if lock is None:
            lock = _DeliveryBarrier()
            _DELIVERY_LOCKS[key] = lock
        return lock


class CallbackEndpointError(Exception):
    """A callback could not be verified; mapped to MCP CallbackEndpointError."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
def _encode_events_cursor(payload: Mapping[str, Any]) -> str:
    raw = _canonical_json(payload).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_events_cursor(value: str) -> dict[str, Any]:
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= 2048
        or re.fullmatch(r"[A-Za-z0-9_-]+", value) is None
    ):
        raise ValueError("events cursor is malformed")
    try:
        raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("events cursor is malformed") from exc
    if not isinstance(payload, dict) or _canonical_json(payload).encode("utf-8") != raw:
        raise ValueError("events cursor is not canonical")
    return payload


class EventStoreError(Exception):
    """An event-store error carrying a stable MCP error code."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


def assert_terminal_version_monotonic(
    previous: int,
    current: int,
    *,
    job_id: str,
) -> None:
    """Require the next observed terminal version to be exactly previous + 1."""
    if (
        isinstance(previous, bool)
        or not isinstance(previous, int)
        or previous < 0
        or isinstance(current, bool)
        or not isinstance(current, int)
        or current < 1
        or not isinstance(job_id, str)
        or not job_id
    ):
        raise ValueError("terminal version inputs are malformed")
    if current <= previous:
        raise EventStoreError(
            "TERMINAL_VERSION_REGRESSION",
            "Job %s terminal_version did not advance" % job_id,
        )
    if current != previous + 1:
        raise EventStoreError(
            "TERMINAL_VERSION_GAP",
            "Job %s terminal_version has a gap" % job_id,
        )


def _secret_key(secret: str) -> bytes:
    if not isinstance(secret, str) or not secret.startswith("whsec_"):
        raise ValueError("delivery.secret must use the whsec_ prefix")
    encoded = secret[6:]
    try:
        key = base64.b64decode(encoded, validate=True)
    except (ValueError, base64.binascii.Error) as exc:
        raise ValueError("delivery.secret is not valid base64") from exc
    if not 24 <= len(key) <= 64:
        raise ValueError("delivery.secret must decode to 24..64 bytes")
    return key


def _signed_headers(
    subscription_id: str,
    secret: str,
    event_id: str,
    body: bytes,
    *,
    previous_secret: str | None = None,
) -> dict[str, str]:
    timestamp = str(int(time.time()))
    signed = event_id.encode("utf-8") + b"." + timestamp.encode("ascii") + b"." + body
    signatures = [base64.b64encode(hmac.digest(_secret_key(secret), signed, "sha256")).decode("ascii")]
    if previous_secret is not None:
        signatures.append(base64.b64encode(hmac.digest(_secret_key(previous_secret), signed, "sha256")).decode("ascii"))
    return {
        "Content-Type": "application/json",
        "webhook-id": event_id,
        "webhook-timestamp": timestamp,
        "webhook-signature": " ".join("v1," + item for item in signatures),
        "X-MCP-Subscription-Id": subscription_id,
    }


def _post_public_https(
    url: str,
    body: bytes,
    headers: Mapping[str, str],
    timeout: float = 5.0,
) -> tuple[int, bytes]:
    """POST to a pinned public HTTPS address within one end-to-end deadline."""
    deadline = time.monotonic() + timeout
    pinned_ip = _resolve_validated_address(
        url, "MCP Events callback", deadline=deadline
    )
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("callback request exceeded its total deadline")
    request_headers = dict(headers)
    if not any(key.lower() == "user-agent" for key in request_headers):
        request_headers["User-Agent"] = "chatgpt-session-ops-events/0.1"
    request = urllib.request.Request(
        url, data=body, headers=request_headers, method="POST"
    )

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, response_headers, newurl):
            return None

    pinned_handler = _PinnedHTTPSHandler(pinned_ip, deadline=deadline)
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        NoRedirect(),
        pinned_handler,
    )
    try:
        with opener.open(request, timeout=remaining) as response:
            if response.geturl() != url:
                raise OSError("callback redirect is forbidden")
            return int(response.status), response.read(MAX_CALLBACK_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        # HTTPError is the response object for 3xx/4xx/5xx; no redirect is followed.
        try:
            return int(exc.code), exc.read(MAX_CALLBACK_RESPONSE_BYTES + 1)
        finally:
            try:
                exc.close()
            except Exception:
                # Preserve the HTTP status/body result if transport cleanup
                # itself fails; the response has already been consumed.
                pass
    finally:
        pinned_handler.cancel_deadlines()


class MCPEventsStore:
    """SQLite-backed subscriptions and transactional completion-event delivery."""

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
            db.executescript(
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
            )
            # Run all upgrades of an existing database under one explicit
            # transaction. executescript() is limited to the idempotent
            # bootstrap above; it is not used for transactional migrations.
            db.execute("BEGIN IMMEDIATE")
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
        with self._db() as db:
            delivery_rows = db.execute(
                "SELECT status, count(*) AS count FROM event_deliveries GROUP BY status"
            ).fetchall()
            delivery_counts = {row["status"]: int(row["count"]) for row in delivery_rows}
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
            attempts = db.execute(
                "SELECT COALESCE(SUM(attempts), 0) FROM event_deliveries"
            ).fetchone()[0]
            exhausted = db.execute(
                "SELECT count(*) FROM event_deliveries WHERE status='failed' AND attempts>=?",
                (MAX_DELIVERY_ATTEMPTS,),
            ).fetchone()[0]
            last_status_rows = db.execute(
                """SELECT CASE
                     WHEN last_status BETWEEN 200 AND 299 THEN '2xx'
                     WHEN last_status BETWEEN 300 AND 399 THEN '3xx'
                     WHEN last_status BETWEEN 400 AND 499 THEN '4xx'
                     WHEN last_status BETWEEN 500 AND 599 THEN '5xx'
                     ELSE 'other' END AS status_class, count(*) AS count
                   FROM event_deliveries WHERE last_status IS NOT NULL
                   GROUP BY status_class"""
            ).fetchall()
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
        return {
            "outbox": {
                "events": outbox_count,
                "events_without_subscribers": events_without_subscribers,
                "pending": delivery_counts.get("pending", 0),
                "sending": delivery_counts.get("sending", 0),
                "delivered": delivery_counts.get("delivered", 0),
                "failed": delivery_counts.get("failed", 0),
                "dead_letter": delivery_counts.get("failed", 0),
                "retry_exhausted": int(exhausted),
                "attempts": int(attempts),
                "oldest_pending_age_seconds": (
                    max(0, int(now - float(oldest))) if oldest is not None else 0
                ),
                "last_status_class": {
                    row["status_class"]: int(row["count"]) for row in last_status_rows
                },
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
        delivery = params.get("delivery")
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
        if not isinstance(delivery, dict):
            raise ValueError("delivery is required")
        target_kind = delivery.get("mode")
        callback_url = None
        secret = None
        target_account = None
        target_role = None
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
        canonical_arguments = _canonical_json(arguments)
        identity = _canonical_json([
            tenant_id, principal_id, name, canonical_arguments, target_identity
        ])
        subscription_id = "sub_" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:32]
        ttl_ms = params.get("ttlMs", "__omitted__")
        if ttl_ms == "__omitted__":
            expires_at = int(self.clock()) + DEFAULT_TTL_SECONDS
        elif ttl_ms is None:
            expires_at = None
        else:
            if isinstance(ttl_ms, bool) or not isinstance(ttl_ms, int) or not 60_000 <= ttl_ms <= MAX_TTL_SECONDS * 1000:
                raise ValueError("ttlMs is outside the supported range")
            expires_at = int(self.clock()) + ttl_ms // 1000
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
                filter_key = "work_item_id" if name.startswith("chatgpt.work_item.") else "job_id"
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
        if not isinstance(db, sqlite3.Connection) or not db.in_transaction:
            raise ValueError("an active SQLite transaction is required")
        main_path = next(
            (row[2] for row in db.execute("PRAGMA database_list") if row[1] == "main"), ""
        )
        if not main_path or os.path.realpath(main_path) != os.path.realpath(self.database):
            raise ValueError("Job terminal event and Job must share the same SQLite database")
        if status not in ("succeeded", "failed", "cancelled"):
            raise ValueError("invalid Job terminal status")
        if type(terminal_version) is not int or terminal_version < 1:
            raise ValueError("terminal_version must be a positive integer")
        if not all(isinstance(value, str) and value for value in (tenant_id, principal_id, job_id, completed_at)):
            raise ValueError("Job terminal event identity and timestamp are required")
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
        if not isinstance(db, sqlite3.Connection) or not db.in_transaction:
            raise ValueError("an active SQLite transaction is required")
        main_path = next(
            (row[2] for row in db.execute("PRAGMA database_list") if row[1] == "main"), ""
        )
        if not main_path or os.path.realpath(main_path) != os.path.realpath(self.database):
            raise ValueError("WorkItem event and WorkItem must share the same SQLite database")
        if not isinstance(work_item_id, str) or not work_item_id:
            raise ValueError("WorkItem identity is required")
        if source_conversation_ids is not None:
            if not isinstance(source_conversation_ids, list):
                raise ValueError("source_conversation_ids must be a list")
            validated_ids: list[str] = []
            for conversation_id in source_conversation_ids:
                if not isinstance(conversation_id, str) or not conversation_id:
                    raise ValueError("source conversation IDs must be non-empty strings")
                validated_ids.append(validate_conversation_id(conversation_id))
            if len(validated_ids) != len(set(validated_ids)):
                raise ValueError("source conversation IDs must be unique")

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
        if not isinstance(tenant_id, str) or not tenant_id:
            raise ValueError("tenant_id is required")
        if not isinstance(principal_id, str) or not principal_id:
            raise ValueError("principal_id is required")
        if isinstance(page_size, bool) or not isinstance(page_size, int) or not 1 <= page_size <= 50:
            raise ValueError("page_size must be in 1..50")
        if name is not None and (
            not isinstance(name, str) or not name or len(name) > 128
        ):
            raise ValueError("name is invalid")
        if job_id is not None and (
            not isinstance(job_id, str) or not job_id or len(job_id) > 128
        ):
            raise ValueError("job_id is invalid")
        if work_item_id is not None and (
            not isinstance(work_item_id, str)
            or not work_item_id
            or len(work_item_id) > 128
        ):
            raise ValueError("work_item_id is invalid")
        if status is not None and status not in (
            "pending", "sending", "delivered", "failed"
        ):
            raise ValueError("status is invalid")
        if after_created_at is not None and (
            isinstance(after_created_at, bool)
            or not isinstance(after_created_at, (int, float))
            or after_created_at < 0
        ):
            raise ValueError("after_created_at must be a non-negative Unix timestamp")
        if not callable(authorize):
            raise PermissionError("event listing requires resource authorization")

        filters = {
            "name": name,
            "job_id": job_id,
            "work_item_id": work_item_id,
            "status": status,
            "after_created_at": (
                float(after_created_at) if after_created_at is not None else None
            ),
        }
        last: tuple[float, str, str] | None = None
        if cursor is not None:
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

        where = [
            "e.tenant_id=?",
            "e.principal_id=?",
        ]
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
            where.append(
                "(e.created_at,e.event_id,COALESCE(d.subscription_id,''))>(?,?,?)"
            )
            parameters.extend(last)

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

                version = event_data.get("terminal_version")
                job_id_value = event_data.get("job_id")
                if (
                    isinstance(version, int)
                    and not isinstance(version, bool)
                    and isinstance(job_id_value, str)
                ):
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
    def cleanup_expired(self, *, retention_seconds: int = 30 * 24 * 60 * 60) -> dict[str, int]:
        """Expire subscriptions and prune terminal delivery history safely."""
        if isinstance(retention_seconds, bool) or not isinstance(retention_seconds, int) or not 86400 <= retention_seconds <= 365 * 24 * 60 * 60:
            raise ValueError("retention_seconds must be in 1..365 days")
        now = int(self.clock())
        cutoff = now - retention_seconds
        with self._db() as db:
            expired = db.execute(
                "SELECT id FROM event_subscriptions WHERE active=1 AND expires_at IS NOT NULL AND expires_at<=?",
                (now,),
            ).fetchall()
            expired_ids = [row["id"] for row in expired]
            if expired_ids:
                placeholders = ",".join("?" for _ in expired_ids)
                db.execute(
                    f"UPDATE event_subscriptions SET active=0, generation=generation+1 WHERE id IN ({placeholders})",
                    expired_ids,
                )
                db.execute(
                    f"UPDATE event_deliveries SET status='failed', last_status=410, lease_until=NULL, lease_token=NULL WHERE subscription_id IN ({placeholders}) AND status IN ('pending','sending')",
                    expired_ids,
                )
            # Delete old terminal fan-out rows first to satisfy the event FK.
            deleted_deliveries = db.execute(
                """DELETE FROM event_deliveries
                   WHERE status IN ('delivered','failed')
                     AND event_id IN (SELECT event_id FROM event_outbox WHERE created_at<?)""",
                (cutoff,),
            ).rowcount
            deleted_events = db.execute(
                """DELETE FROM event_outbox AS e
                   WHERE e.created_at<?
                     AND NOT EXISTS (SELECT 1 FROM event_deliveries d WHERE d.event_id=e.event_id)""",
                (cutoff,),
            ).rowcount
            deleted_subscriptions = db.execute(
                """DELETE FROM event_subscriptions AS s
                   WHERE ((s.expires_at IS NOT NULL AND s.expires_at<=?)
                       OR (s.active=0 AND s.created_at<?))
                     AND NOT EXISTS (SELECT 1 FROM event_deliveries d WHERE d.subscription_id=s.id)""",
                (now, cutoff),
            ).rowcount
            deleted_verifications = db.execute(
                "DELETE FROM callback_verifications WHERE verified_until<=?",
                (now,),
            ).rowcount
        return {
            "expired_subscriptions": len(expired_ids),
            "deleted_deliveries": deleted_deliveries,
            "deleted_events": deleted_events,
            "deleted_subscriptions": deleted_subscriptions,
            "deleted_verifications": deleted_verifications,
        }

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

    def set_dispatcher_wakeup(self, wakeup: Callable[[], None] | None) -> None:
        self._dispatcher_wakeup = wakeup

    def notify_dispatcher(self) -> None:
        """Wake the dispatcher after the caller's outbox transaction commits."""
        wakeup = self._dispatcher_wakeup
        if callable(wakeup):
            wakeup()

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
        if len(rows) != 1:
            raise ValueError("github_work_item_match_count:%d" % len(rows))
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
        inserted = False
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            owner_table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='work_item_owners'").fetchone()
            if owner_table is None:
                raise ValueError("WorkItem ownership authority is unavailable")
            owners = db.execute("SELECT tenant_id,owner_principal_id FROM work_item_owners WHERE work_item_id=?", (work_item_id,)).fetchall()
            if len(owners) != 1:
                raise ValueError("WorkItem owner is missing or ambiguous")
            tenant_id, principal_id = owners[0]["tenant_id"], owners[0]["owner_principal_id"]
            existing = db.execute("SELECT event_id,tenant_id,principal_id,name,data_json FROM event_outbox WHERE event_key=?", (event_key,)).fetchone()
            expected = (event_id, tenant_id, principal_id, event_type, canonical)
            if existing is not None:
                actual = tuple(existing[k] for k in ("event_id", "tenant_id", "principal_id", "name", "data_json"))
                if actual != expected:
                    raise ValueError("github_event_integrity_conflict")
            else:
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
                inserted = True
        if inserted:
            self.notify_dispatcher()
        return inserted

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
    def get_wakeup_hop(self, hop_id: str) -> dict[str, Any] | None:
        """Return a durable Hop snapshot without treating expired receipts as valid."""
        if type(hop_id) is not str or not hop_id:
            raise ValueError("hop_id is required")
        with self._db() as db:
            row = db.execute("SELECT * FROM so_wakeup_hops WHERE hop_id=?", (hop_id,)).fetchone()
        return dict(row) if row is not None else None

    @staticmethod
    def _research_gate_present_for_planner(gate: dict[str, Any] | None) -> bool:
        if type(gate) is not dict or gate.get("classification") not in {
            "SKIP_RESEARCH", "LIGHT_RESEARCH", "DEEP_RESEARCH"
        }:
            return False
        return not (
            gate.get("classification") == "DEEP_RESEARCH"
            and gate.get("decision_status") != "READY"
        )

    @staticmethod
    def _research_gate_ready_for_implementer(gate: dict[str, Any] | None) -> bool:
        return (
            type(gate) is dict
            and gate.get("classification") in {"SKIP_RESEARCH", "LIGHT_RESEARCH", "DEEP_RESEARCH"}
            and gate.get("decision_status") == "READY"
        )

    def _load_research_gate(self, work_item_id: str, *, conn: sqlite3.Connection | None = None) -> dict[str, Any] | None:
        """Read the authoritative persisted research gate from the WorkItem DB."""
        from src.session_ops.authority import SecureWorkItemStore
        try:
            authority = SecureWorkItemStore(Path(self.database))
            if conn is not None:
                return authority.get_research_gate_for_current_scope_on_connection(conn, work_item_id)
            return authority.get_research_gate_for_current_scope(work_item_id)
        except (sqlite3.OperationalError, AuthorityError, ValueError):
            # An absent gate table or invalid/unknown WorkItem record is
            # equivalent to an absent persisted gate; every protected boundary
            # rejects the Implementer handoff in that case.
            return None

    def _prior_hop_research_gate_valid(self, prior: Mapping[str, Any], now: int, *, conn: sqlite3.Connection | None = None) -> bool:
        from src.session_ops.wakeup import parse_decision_receipt
        gate = self._load_research_gate(prior["work_item_id"], conn=conn)
        if prior["target_role"] == "Implementer" and not self._research_gate_ready_for_implementer(gate):
            return False
        if prior["target_role"] == "Planner" and not self._research_gate_present_for_planner(gate):
            return False
        try:
            parse_decision_receipt(
                prior["receipt_json"], expected_wakeup_id=prior["wakeup_event_id"],
                expected_event_id=prior["event_id"], expected_work_item_id=prior["work_item_id"],
                target_role=prior["target_role"], chain_depth=prior["chain_depth"],
                now=now, expires_at=prior["receipt_expires_at"], research_gate=gate,
            )
            return True
        except (ValueError, TypeError):
            return False

    def get_wakeup_hop_receipt(self, hop_id: str) -> dict[str, Any]:
        """Load a receipt only while its persisted TTL remains valid."""
        row = self.get_wakeup_hop(hop_id)
        if row is None or row["receipt_json"] is None:
            raise ValueError("wakeup Hop has no accepted receipt")
        now = int(self.clock())
        expires = row["receipt_expires_at"]
        if type(expires) is not int or expires <= row["created_at"] or expires <= now:
            raise ValueError("wakeup receipt has expired")
        from src.session_ops.wakeup import parse_decision_receipt
        research_gate = self._load_research_gate(row["work_item_id"])
        if row["target_role"] == "Implementer" and not self._research_gate_ready_for_implementer(research_gate):
            raise ValueError("persisted research gate is missing or not READY; Implementer resume rejected")
        if row["target_role"] == "Planner" and not self._research_gate_present_for_planner(research_gate):
            raise ValueError("persisted ShouldResearch decision is missing; Planner resume rejected")
        return parse_decision_receipt(
            row["receipt_json"], expected_wakeup_id=row["wakeup_event_id"],
            expected_event_id=row["event_id"],
            expected_work_item_id=row["work_item_id"],
            target_role=row["target_role"], chain_depth=row["chain_depth"],
            now=now, expires_at=expires, research_gate=research_gate,
        )

    def reconcile_wakeup_hop(self, hop_id: str, *, runner=subprocess.run) -> dict[str, Any] | None:
        """GET-only recovery of an uncertain original session; never creates a session."""
        from src.session_ops import wakeup

        hop = self.get_wakeup_hop(hop_id)
        if hop is None:
            raise ValueError("unknown wakeup Hop")
        if hop["dispatch_state"] == "SENT" and hop["receipt_json"] is not None:
            try:
                return self.get_wakeup_hop_receipt(hop_id)
            except ValueError:
                return None
        if hop["dispatch_state"] not in ("OUTCOME_UNKNOWN", "SENT_WITH_LINK_ERROR"):
            return None
        session_id = hop["session_id"]
        if not session_id:
            return None
        try:
            validate_conversation_id(session_id)
        except (TypeError, ValueError):
            return None
        root = Path(__file__).resolve().parents[2]
        script = root / "scripts" / "chatgpt_send.py"
        command = [sys.executable, str(script), "--account", hop["account"], "--tail", session_id]
        try:
            completed = runner(command, cwd=str(root), text=True, capture_output=True,
                               timeout=90, check=False)
        except (OSError, subprocess.SubprocessError):
            return None
        if completed.returncode != 0:
            return None
        output = completed.stdout or ""
        if isinstance(output, bytes):
            output = output.decode("utf-8", "replace")
        decoder = json.JSONDecoder()
        candidate = None
        for match in re.finditer(r"\{", output):
            try:
                value, _end = decoder.raw_decode(output[match.start():])
            except (ValueError, json.JSONDecodeError):
                continue
            if isinstance(value, dict) and set(value) == wakeup.RECEIPT_FIELDS:
                candidate = value
                break
        if candidate is None:
            return None
        try:
            research_gate = self._load_research_gate(hop["work_item_id"])
            if hop["target_role"] == "Implementer" and not self._research_gate_ready_for_implementer(research_gate):
                return None
            if hop["target_role"] == "Planner" and not self._research_gate_present_for_planner(research_gate):
                return None
            receipt = wakeup.parse_decision_receipt(
                candidate, expected_wakeup_id=hop["wakeup_event_id"],
                expected_event_id=hop["event_id"], expected_work_item_id=hop["work_item_id"],
                target_role=hop["target_role"], chain_depth=hop["chain_depth"],
                now=int(self.clock()), research_gate=research_gate,
            )
        except (ValueError, TypeError):
            return None
        now = int(self.clock())
        expires_at = now + wakeup.DEFAULT_WAKEUP_RECEIPT_TTL_SECONDS
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("SELECT dispatch_state,session_id FROM so_wakeup_hops WHERE hop_id=?", (hop_id,)).fetchone()
            if current is None or current["session_id"] != session_id or current["dispatch_state"] not in ("OUTCOME_UNKNOWN", "SENT_WITH_LINK_ERROR"):
                return None
            db.execute(
                """UPDATE so_wakeup_hops SET dispatch_state='SENT', session_create_state='RECONCILED',
                   session_send_state='RECONCILED', next_role=?, expected_state=?, result_ref=?,
                   receipt_json=?, receipt_expires_at=?, updated_at=? WHERE hop_id=?""",
                (receipt["next_role"], receipt["expected_state"], receipt["result_ref"],
                 _canonical_json(receipt), expires_at, now, hop_id),
            )
            inflight = db.execute("SELECT event_id,subscription_id FROM session_wakeup_inflight WHERE wakeup_id=?", (hop["wakeup_event_id"],)).fetchone()
            if inflight is not None:
                db.execute("UPDATE session_wakeup_inflight SET state='accepted', updated_at=? WHERE wakeup_id=?", (now, hop["wakeup_event_id"]))
                db.execute("UPDATE event_deliveries SET status='delivered',last_status=200,next_attempt_at=0,lease_until=NULL,lease_token=NULL WHERE event_id=? AND subscription_id=?", (inflight["event_id"], inflight["subscription_id"]))
            db.commit()
        return dict(receipt)

    def _deliver_session_wakeup(
        self, row: Mapping[str, Any], event_data: Mapping[str, Any]
    ) -> bool:
        """Deliver one session wakeup with durable, fail-closed send reconciliation."""
        from src.session_ops import wakeup

        event_id = str(row["event_id"])
        subscription_id = str(row["subscription_id"])
        work_item_id = event_data.get("work_item_id")
        if not isinstance(work_item_id, str) or not work_item_id:
            self._finish_session_delivery(
                row, status="failed", last_status=422, error_code="WORK_ITEM_ID_MISSING"
            )
            return False

        chain_depth = event_data.get("chain_depth", 0)
        if type(chain_depth) is not int or chain_depth >= wakeup.MAX_CHAIN_DEPTH:
            self._finish_session_delivery(
                row, status="dead", last_status=422, error_code="CHAIN_DEPTH_LIMIT"
            )
            return False

        wakeup_id = str(uuid.uuid5(
            uuid.NAMESPACE_URL,
            "session-wakeup:%s:%s" % (event_id, subscription_id),
        ))
        created_at = datetime.fromtimestamp(
            row["created_at"], timezone.utc
        ).isoformat().replace("+00:00", "Z")
        work_item_context = {"work_item_id": work_item_id}
        if row["name"].startswith("chatgpt.work_item."):
            if event_data.get("status") is not None:
                work_item_context["status"] = event_data["status"]
        if event_data.get("summary") is not None:
            work_item_context["summary"] = event_data["summary"]

        def nested_event_object(name):
            value = event_data.get(name, {})
            if value is None:
                value = {}
            if type(value) is not dict:
                raise ValueError(name + " event context must be an object")
            return {key: item for key, item in value.items() if item is not None}

        execution_context = nested_event_object("execution")
        if event_data.get("job_id") is not None and "job_id" in execution_context and event_data["job_id"] != execution_context["job_id"]:
            raise ValueError("job_id correlation mismatch in wakeup event")
        if event_data.get("job_id") is not None and "job_id" not in execution_context:
            execution_context["job_id"] = event_data["job_id"]
        if row["name"].startswith("chatgpt.job."):
            if event_data.get("status") is not None:
                if event_data["status"] not in {"queued", "running", "succeeded", "failed"}:
                    raise ValueError("job event status is invalid")
                execution_context.setdefault("status", event_data["status"])
        # Optional null-valued fields are omitted, never serialized as a
        # permissive nullable value into the closed nested protocol.
        github_context = nested_event_object("github")
        memory_context = nested_event_object("memory")
        routing_context = nested_event_object("routing")
        payload = {
            "schema_version": wakeup.SCHEMA_VERSION,
            "wakeup_id": wakeup_id,
            "event_id": event_id,
            "causation_id": event_data.get("causation_id") or event_id,
            "event_type": row["name"],
            "source_event_type": row["name"],
            "created_at": created_at,
            "work_item": work_item_context,
            "execution": execution_context,
            "github": github_context,
            "memory": memory_context,
            "routing": {
                **routing_context,
                "target_role": row["target_role"],
                "chain_depth": chain_depth + 1,
            },
            "decision": nested_event_object("decision"),
        }
        try:
            payload = wakeup.validate_wakeup_state(payload)
        except (ValueError, TypeError):
            self._finish_session_delivery(
                row, status="dead", last_status=422, error_code="INVALID_WAKEUP_SCHEMA"
            )
            return False

        now = int(self.clock())
        hop_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "so-wakeup-hop:" + wakeup_id))
        delivery_id = event_id + ":" + subscription_id
        execution = payload.get("execution") or {}
        source_job_id = execution.get("job_id") if isinstance(execution, Mapping) else None
        source_execution_attempt_id = execution.get("execution_attempt_id") if isinstance(execution, Mapping) else None
        if source_job_id is not None and (type(source_job_id) is not str or not source_job_id.strip()):
            raise ValueError("job_id correlation must be a non-empty string")
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """INSERT INTO session_wakeup_inflight
                   (event_id, subscription_id, wakeup_id, state, created_at, updated_at)
                   VALUES (?, ?, ?, 'prepared', ?, ?)
                   ON CONFLICT(event_id, subscription_id) DO NOTHING""",
                (event_id, subscription_id, wakeup_id, now, now),
            )
            inflight = db.execute(
                """SELECT wakeup_id, state FROM session_wakeup_inflight
                   WHERE event_id=? AND subscription_id=?""",
                (event_id, subscription_id),
            ).fetchone()
            if inflight is None or inflight["wakeup_id"] != wakeup_id:
                raise RuntimeError("session wakeup intent identity mismatch")
            hop_insert = db.execute(
                """INSERT INTO so_wakeup_hops
                   (hop_id, wakeup_event_id, event_id, causation_id, idempotency_key,
                    work_item_id, delivery_id, target_role, chain_depth, execution_attempt_id, job_id, account,
                    dispatch_state, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'ACCEPTED', ?, ?)
                   ON CONFLICT(wakeup_event_id) DO NOTHING""",
                (hop_id, wakeup_id, event_id, payload["causation_id"],
                 wakeup.idempotency_key("session", wakeup_id, work_item_id, row["name"]),
                 work_item_id, delivery_id, row["target_role"], payload["routing"]["chain_depth"],
                 source_execution_attempt_id, source_job_id, row["target_account"], now, now),
            )
            created_new_hop = hop_insert.rowcount == 1
            hop = db.execute(
                "SELECT * FROM so_wakeup_hops WHERE wakeup_event_id=?", (wakeup_id,)
            ).fetchone()
            if hop is None or hop["hop_id"] != hop_id or hop["work_item_id"] != work_item_id:
                raise RuntimeError("durable Hop identity mismatch")
            prior = db.execute(
                "SELECT * FROM so_wakeup_hops WHERE work_item_id=? AND hop_id<>? ORDER BY created_at DESC, hop_id DESC LIMIT 1",
                (work_item_id, hop_id),
            ).fetchone()
            if prior is not None:
                prior_reconciled = (
                    prior["terminal_disposition"] is not None
                    and prior["terminal_reason"]
                    and prior["terminal_evidence_json"]
                    and prior["session_create_state"] == "RECONCILED"
                    and prior["session_send_state"] == "RECONCILED"
                    and prior["receipt_json"] is not None
                    and prior["receipt_expires_at"] is not None
                    and prior["receipt_expires_at"] > prior["created_at"]
                    and prior["receipt_expires_at"] > now
                    and prior["execution_state"] in ("COMPLETED", "SAFE_TERMINATED", "NOT_STARTED")
                    and prior["so_lease_state"] == "NO_STALE_WRITER"
                    and prior["scheduler_lease_state"] == "NO_STALE_WRITER"
                    and prior["publication_state"] in ("RECONCILED", "BLOCKED", "NOT_APPLICABLE")
                    and prior["ci_state"] in ("RECONCILED", "NOT_APPLICABLE")
                    and prior["github_reconciliation_state"] in ("RECONCILED", "NOT_APPLICABLE")
                    and prior["work_item_version_verified"] == 1
                    and prior["work_item_eligible"] == 1
                    and prior["expected_work_item_version"] is not None
                    and prior["objective_digest"]
                    and prior["fresh_authority_available"] == 1
                    and prior["eligibility_hold"] == 0
                    and prior["publication_state"] != "BLOCKED"
                    and prior["reconciliation_state"] == "RECONCILED"
                    and (prior["candidate_sha"] is None or all(prior[k] for k in (
                        "candidate_tree_sha", "changed_path_digest", "evidence_bundle_id",
                        "evidence_bundle_digest", "verification_receipt_id", "verification_receipt_digest",
                    )))
                )
                if prior_reconciled:
                    prior_reconciled = self._prior_hop_research_gate_valid(prior, now, conn=db)
                if not prior_reconciled:
                    if created_new_hop:
                        db.execute("DELETE FROM so_wakeup_hops WHERE hop_id=?", (hop_id,))
                    db.execute("UPDATE event_deliveries SET status='pending', attempts=MAX(0,attempts-1), last_status=461, next_attempt_at=?, lease_until=NULL, lease_token=NULL WHERE event_id=? AND subscription_id=? AND generation=? AND lease_token=?", (now + 3600, event_id, subscription_id, row["generation"], row["lease_token"]))
                    db.commit()
                    return False
            if hop["dispatch_state"] in ("OUTCOME_UNKNOWN", "SENT", "SENT_WITH_LINK_ERROR", "FAILED_FINAL"):
                return False
            if hop["dispatch_state"] == "DISPATCHING":
                db.execute("UPDATE so_wakeup_hops SET dispatch_state='OUTCOME_UNKNOWN', updated_at=? WHERE hop_id=?", (now, hop_id))
                db.execute("UPDATE session_wakeup_inflight SET state='uncertain', updated_at=? WHERE wakeup_id=?", (now, wakeup_id))
                return False
            if int(hop["attempt_count"]) >= wakeup.MAX_ATTEMPTS:
                db.execute("UPDATE so_wakeup_hops SET dispatch_state='FAILED_FINAL', updated_at=? WHERE hop_id=?", (now, hop_id))
                return False
            total_hops = db.execute("SELECT count(*) FROM so_wakeup_hops WHERE work_item_id=?", (work_item_id,)).fetchone()[0]
            if total_hops > self.max_hops_per_work_item:
                quota_blocked = True
            else:
                quota_blocked = False
            nonprogress = {"FAILED_EXECUTION", "EVIDENCE_REJECTED", "MANUAL_REVIEW_REQUIRED", "PUBLICATION_RECONCILIATION_BLOCKED"}
            recent = db.execute(
                "SELECT terminal_disposition FROM so_wakeup_hops WHERE work_item_id=? AND terminal_disposition IS NOT NULL ORDER BY created_at DESC, hop_id DESC LIMIT ?",
                (work_item_id, self.max_consecutive_non_progress_hops),
            ).fetchall()
            if len(recent) == self.max_consecutive_non_progress_hops and all(item["terminal_disposition"] in nonprogress for item in recent):
                quota_blocked = True
            other_inflight = db.execute(
                """SELECT count(*) FROM so_wakeup_hops WHERE work_item_id=? AND hop_id<>?
                   AND dispatch_state IN ('ACCEPTED','DISPATCHING','SENT','SENT_WITH_LINK_ERROR','OUTCOME_UNKNOWN','FAILED_FINAL')
                   AND terminal_disposition IS NULL""",
                (work_item_id, hop_id),
            ).fetchone()[0]
            if other_inflight >= self.max_inflight_hops_per_work_item:
                quota_blocked = True
            if quota_blocked:
                if created_new_hop:
                    db.execute("DELETE FROM so_wakeup_hops WHERE hop_id=?", (hop_id,))
                db.execute("UPDATE event_deliveries SET status='pending', attempts=MAX(0,attempts-1), last_status=461, next_attempt_at=?, lease_until=NULL, lease_token=NULL WHERE event_id=? AND subscription_id=? AND generation=? AND lease_token=?", (now + 3600, event_id, subscription_id, row["generation"], row["lease_token"]))
                db.commit()
                return False
            if hop["dispatch_state"] == "CONFIRMED_NOT_SENT" and int(hop["attempt_count"]) >= wakeup.MAX_ATTEMPTS:
                db.execute("UPDATE so_wakeup_hops SET dispatch_state='FAILED_FINAL', updated_at=? WHERE hop_id=?", (now, hop_id))
                return False
            db.execute(
                "UPDATE so_wakeup_hops SET dispatch_state='DISPATCHING', attempt_count=attempt_count+1, updated_at=? WHERE hop_id=?",
                (now, hop_id),
            )
            db.execute(
                """UPDATE session_wakeup_inflight SET state='sending', updated_at=?
                   WHERE event_id=? AND subscription_id=? AND state='prepared'""",
                (now, event_id, subscription_id),
            )
            db.commit()

        try:
            research_gate = self._load_research_gate(work_item_id)
            receipt = wakeup.send_session_wakeup(
                payload,
                work_item_id=work_item_id,
                account=row["target_account"],
                target_role=row["target_role"],
                artifact_dir=Path(self.database).parent / "session-wakeup" / wakeup_id,
                research_gate=research_gate,
            )
        except wakeup.TransportFailure as exc:
            code = exc.code
            failure_time = int(self.clock())
            if code == wakeup.FAIL_RATE_LIMIT:
                # Explicit rate-limit rejection proves no POST acceptance.
                rate_limit_exhausted = int(row["attempts"]) >= MAX_DELIVERY_ATTEMPTS
                with self._db() as db:
                    db.execute(
                        "UPDATE so_wakeup_hops SET dispatch_state=?, updated_at=? WHERE hop_id=?",
                        ("FAILED_FINAL" if rate_limit_exhausted else "CONFIRMED_NOT_SENT", failure_time, hop_id),
                    )
                    db.execute(
                        """UPDATE session_wakeup_inflight
                           SET state='prepared', last_error=?, updated_at=?
                           WHERE event_id=? AND subscription_id=?""",
                        (code, failure_time, event_id, subscription_id),
                    )
                    db.execute(
                        """UPDATE event_deliveries
                           SET status=?, last_status=429, next_attempt_at=?,
                               lease_until=NULL, lease_token=NULL
                           WHERE event_id=? AND subscription_id=? AND generation=?
                             AND status='sending' AND lease_token=?""",
                        ("failed" if rate_limit_exhausted else "pending",
                         0 if rate_limit_exhausted else failure_time + 3600,
                         event_id, subscription_id, row["generation"], row["lease_token"]),
                    )
                return False

            if code in (wakeup.FAIL_AUTH_INVALID, wakeup.FAIL_ARCHIVE_MISSING):
                state = "dead" if not exc.retryable else "pending"
                status_code = 401
            elif code == wakeup.FAIL_CONTENT_TOO_LARGE:
                state, status_code = "dead", 413
            elif (code == wakeup.FAIL_NOT_SENT and exc.retryable) or (
                exc.delivery_status == "CONFIRMED_NOT_SENT" and exc.retryable
            ):
                # A retry is permitted only after positive non-delivery evidence.
                state, status_code = "pending", 599
            elif code in (
                wakeup.FAIL_TIMEOUT, wakeup.FAIL_IN_FLIGHT,
                wakeup.FAIL_TRUNCATED, wakeup.FAIL_OUTCOME_UNKNOWN,
            ):
                state, status_code = "uncertain", 599
            elif code == wakeup.FAIL_SENT_LINK_ERROR:
                # The remote message exists; missing local correlation/reply
                # evidence must never create another session.
                state, status_code = "dead", 502
            elif not exc.retryable:
                state, status_code = "dead", 422
            else:
                # Unknown failure classes are ambiguous by default. Do not
                # convert them into permission for a second --new POST.
                state, status_code = "uncertain", 599

            attempts = int(row["attempts"])
            exhausted = attempts >= MAX_DELIVERY_ATTEMPTS
            hop_state = (
                "OUTCOME_UNKNOWN" if state == "uncertain" else
                "SENT_WITH_LINK_ERROR" if exc.delivery_status == "SENT_WITH_LINK_ERROR" or code == wakeup.FAIL_SENT_LINK_ERROR else
                "FAILED_FINAL" if exhausted and state == "pending" else
                "CONFIRMED_NOT_SENT" if state == "pending" else "FAILED_FINAL"
            )
            with self._db() as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    "UPDATE so_wakeup_hops SET dispatch_state=?, session_id=COALESCE(?, session_id), updated_at=? WHERE hop_id=?",
                    (hop_state, getattr(exc, "session_id", None), failure_time, hop_id),
                )
                db.execute(
                    """UPDATE session_wakeup_inflight SET state=?, last_error=?, updated_at=?
                       WHERE event_id=? AND subscription_id=?""",
                    (state if state in ("dead", "uncertain") else "prepared",
                     code, failure_time, event_id, subscription_id),
                )
                delivery_state = (
                    "dead" if state == "dead" else
                    "failed" if state == "uncertain" else
                    "failed" if exhausted and state == "pending" else
                    "pending"
                )
                db.execute(
                    """UPDATE event_deliveries
                       SET status=?, last_status=?, next_attempt_at=?,
                           lease_until=?, lease_token=?
                       WHERE event_id=? AND subscription_id=? AND generation=?
                         AND status='sending' AND lease_token=?""",
                    (
                        delivery_state, status_code,
                        failure_time + wakeup.RETRY_BACKOFF_SECONDS[
                            min(max(attempts - 1, 0), len(wakeup.RETRY_BACKOFF_SECONDS) - 1)
                        ] if delivery_state == "pending" else 0,
                        row["lease_until"] if delivery_state == "sending" else None,
                        row["lease_token"] if delivery_state == "sending" else None,
                        event_id, subscription_id, row["generation"], row["lease_token"],
                    ),
                )
            return False

        accepted_at = int(self.clock())
        receipt_json = _canonical_json(dict(receipt))
        receipt_expires_at = accepted_at + wakeup.DEFAULT_WAKEUP_RECEIPT_TTL_SECONDS
        if receipt_expires_at <= now:
            raise RuntimeError("wakeup receipt expiry must follow Hop creation")
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """UPDATE so_wakeup_hops SET dispatch_state='SENT', session_id=?,
                   session_create_state='RECONCILED', session_send_state='RECONCILED',
                   next_role=?, expected_state=?, result_ref=?, receipt_json=?,
                   receipt_expires_at=?, updated_at=? WHERE hop_id=?""",
                (getattr(receipt, "session_id", None), receipt.get("next_role"),
                 receipt.get("expected_state"), receipt.get("result_ref"),
                 receipt_json, receipt_expires_at, accepted_at, hop_id),
            )
            db.execute(
                """UPDATE session_wakeup_inflight SET state='accepted', updated_at=?
                   WHERE event_id=? AND subscription_id=?""",
                (accepted_at, event_id, subscription_id),
            )
            updated = db.execute(
                """UPDATE event_deliveries
                   SET status='delivered', last_status=200, next_attempt_at=0,
                       lease_until=NULL, lease_token=NULL
                   WHERE event_id=? AND subscription_id=? AND generation=?
                     AND status='sending' AND lease_token=?""",
                (event_id, subscription_id, row["generation"], row["lease_token"]),
            )
        return updated.rowcount == 1

    def _finish_session_delivery(
        self, row: Mapping[str, Any], *, status: str,
        last_status: int, error_code: str,
    ) -> None:
        with self._db() as db:
            db.execute(
                """UPDATE event_deliveries
                   SET status=?, last_status=?, next_attempt_at=0,
                       lease_until=NULL, lease_token=NULL
                   WHERE event_id=? AND subscription_id=? AND generation=?
                     AND status='sending' AND lease_token=?""",
                (status, last_status, row["event_id"], row["subscription_id"],
                 row["generation"], row["lease_token"]),
            )
            db.execute(
                """UPDATE session_wakeup_inflight
                   SET state='dead', last_error=?, updated_at=?
                   WHERE event_id=? AND subscription_id=?""",
                (error_code, int(self.clock()), row["event_id"], row["subscription_id"]),
            )

    def _deliver_pending_locked(self, *, limit: int = 100, authorize: Any = None) -> int:
        """Deliver bounded work with generation-fenced leases."""
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 128:
            raise ValueError("limit must be in 1..128")
        # Bound the sequential batch to the 30s lease / 10s callback budget.
        now = int(self.clock())
        claimed: list[dict[str, Any]] = []
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """UPDATE event_deliveries
                   SET status=CASE WHEN attempts>=? THEN 'failed' ELSE 'pending' END,
                       last_status=CASE WHEN attempts>=? THEN 599 ELSE last_status END,
                       next_attempt_at=0, lease_until=NULL, lease_token=NULL
                   WHERE status='sending' AND lease_until<=?""",
                (MAX_DELIVERY_ATTEMPTS, MAX_DELIVERY_ATTEMPTS, now),
            )
            db.execute(
                """UPDATE event_deliveries
                   SET status='failed', last_status=599,
                       next_attempt_at=0, lease_until=NULL, lease_token=NULL
                   WHERE status='pending' AND attempts>=?""",
                (MAX_DELIVERY_ATTEMPTS,),
            )
            db.execute(
                """UPDATE event_deliveries SET status='failed', last_status=410,
                       next_attempt_at=0, lease_until=NULL, lease_token=NULL
                   WHERE status='pending' AND EXISTS (
                       SELECT 1 FROM event_subscriptions s WHERE s.id=event_deliveries.subscription_id
                         AND (s.active=0 OR s.generation!=event_deliveries.generation
                              OR (s.expires_at IS NOT NULL AND s.expires_at<=?)))""",
                (now,),
            )
            # Expired webhook leases may be retried. Session deliveries are
            # recovered only while their durable intent is still "prepared".
            # A possibly submitted session send is deliberately never replayed.
            db.execute(
                """UPDATE event_deliveries
                   SET status=CASE WHEN attempts>=? THEN 'failed' ELSE 'pending' END,
                       last_status=CASE WHEN attempts>=? THEN 599 ELSE last_status END,
                       next_attempt_at=0, lease_until=NULL, lease_token=NULL
                   WHERE status='sending' AND lease_until<=?
                     AND NOT EXISTS (
                         SELECT 1 FROM session_wakeup_inflight i
                         WHERE i.event_id=event_deliveries.event_id
                           AND i.subscription_id=event_deliveries.subscription_id
                           AND i.state IN ('sending','accepted','uncertain')
                     )""",
                (MAX_DELIVERY_ATTEMPTS, MAX_DELIVERY_ATTEMPTS, now),
            )
            rows = db.execute(
                """WITH candidates AS (
                     SELECT d.event_id, d.subscription_id, d.attempts, d.generation,
                            s.callback_url, s.secret_enc, s.secret_prev_enc, s.secret_prev_until,
                            s.target_kind, s.target_account, s.target_role,
                            e.name, e.data_json, e.created_at, e.tenant_id, e.principal_id,
                            e.rowid AS outbox_rowid,
                            ROW_NUMBER() OVER (PARTITION BY d.subscription_id ORDER BY e.rowid) AS subscriber_rank,
                            (SELECT COUNT(*) FROM event_deliveries inflight
                             WHERE inflight.subscription_id=d.subscription_id
                               AND inflight.status='sending') AS in_flight
                     FROM event_deliveries d JOIN event_subscriptions s ON s.id=d.subscription_id
                     JOIN event_outbox e ON e.event_id=d.event_id
                     WHERE d.status='pending' AND d.next_attempt_at<=? AND s.active=1
                       AND d.generation=s.generation AND d.attempts<?
                       AND (s.expires_at IS NULL OR s.expires_at>?)
                       AND NOT EXISTS (
                           SELECT 1 FROM session_wakeup_inflight i
                           WHERE i.event_id=d.event_id
                             AND i.subscription_id=d.subscription_id
                             AND i.state IN ('sending','accepted','uncertain')
                       )
                       AND NOT EXISTS (
                           SELECT 1 FROM event_deliveries earlier
                           JOIN event_outbox earlier_event ON earlier_event.event_id=earlier.event_id
                           WHERE earlier.subscription_id=d.subscription_id
                             AND earlier.status IN ('pending','sending')
                             AND earlier_event.rowid<e.rowid
                             AND COALESCE(json_extract(earlier_event.data_json,'$.job_id'),
                                          json_extract(earlier_event.data_json,'$.work_item_id'),
                                          earlier.event_id)
                                 = COALESCE(json_extract(e.data_json,'$.job_id'),
                                            json_extract(e.data_json,'$.work_item_id'),d.event_id)
                       )
                   )
                   SELECT * FROM candidates WHERE subscriber_rank <= 2-in_flight
                   ORDER BY outbox_rowid, subscription_id LIMIT ?""",
                (now, MAX_DELIVERY_ATTEMPTS, now, limit),
            ).fetchall()
            for row in rows:
                token = uuid.uuid4().hex
                attempts = int(row["attempts"]) + 1
                cur = db.execute(
                    """UPDATE event_deliveries SET status='sending', attempts=?, lease_until=?, lease_token=?
                       WHERE event_id=? AND subscription_id=? AND generation=? AND status='pending'""",
                    (attempts, now + DELIVERY_LEASE_SECONDS, token, row["event_id"], row["subscription_id"], row["generation"]),
                )
                if cur.rowcount == 1:
                    item = dict(row)
                    item["attempts"] = attempts
                    item["lease_token"] = token
                    claimed.append(item)

        delivered = 0
        for row in claimed:
            event_data = json.loads(row["data_json"])
            if row["target_kind"] == "session":
                if self._deliver_session_wakeup(row, event_data):
                    delivered += 1
                continue

            status = 599
            # The ChatGPT-provided callback URL routes this event to the
            # subscribed Work chat. Payload fields are data, never routing.
            event = {
                "eventId": row["event_id"], "name": row["name"],
                "timestamp": datetime.fromtimestamp(row["created_at"], timezone.utc).isoformat().replace("+00:00", "Z"),
                "data": event_data, "cursor": None,
            }
            body = _canonical_json(event).encode("utf-8")
            if len(body) > MAX_EVENT_BYTES:
                status = 413
            else:
                try:
                    if authorize is not None and authorize(
                        tenant_id=row["tenant_id"], principal_id=row["principal_id"],
                        event_name=row["name"],
                        job_id=event["data"].get("job_id"),
                        work_item_id=event["data"].get("work_item_id"),
                        event_data=event["data"],
                    ) is not True:
                        raise PermissionError("event resource is no longer accessible")
                    current_time = int(self.clock())
                    with self._db() as db:
                        # Validate and renew in one conditional write. A
                        # SELECT followed by UPDATE leaves a race where a
                        # second worker can reclaim the expired lease between
                        # those statements while this worker still proceeds
                        # to external callback I/O using its stale snapshot.
                        renewed = db.execute(
                            """UPDATE event_deliveries SET lease_until=?
                               WHERE event_id=? AND subscription_id=? AND generation=?
                                 AND status='sending' AND lease_token=? AND lease_until>?
                                 AND EXISTS (
                                     SELECT 1 FROM event_subscriptions s
                                      WHERE s.id=event_deliveries.subscription_id
                                        AND s.active=1 AND s.generation=event_deliveries.generation
                                        AND (s.expires_at IS NULL OR s.expires_at>?)
                                 )""",
                            (current_time + DELIVERY_LEASE_SECONDS, row["event_id"],
                             row["subscription_id"], row["generation"], row["lease_token"],
                             current_time, current_time),
                        )
                        valid = renewed.rowcount == 1
                    if not valid:
                        # If this exact lease is still ours but the subscription
                        # expired during authorization, terminalize it. A lease
                        # stolen or invalidated by another lifecycle is untouched.
                        with self._db() as db:
                            db.execute(
                                """UPDATE event_deliveries SET status='failed', last_status=410,
                                          lease_until=NULL, lease_token=NULL
                                   WHERE event_id=? AND subscription_id=? AND generation=?
                                     AND status='sending' AND lease_token=?
                                     AND EXISTS (SELECT 1 FROM event_subscriptions s
                                                 WHERE s.id=? AND s.active=1
                                                   AND s.generation=? AND s.expires_at<=?)""",
                                (row["event_id"], row["subscription_id"], row["generation"],
                                 row["lease_token"], row["subscription_id"], row["generation"], current_time),
                            )
                        continue
                    try:
                        secret = self._decrypt_secret(row["subscription_id"], row["secret_enc"])
                        previous = None
                        if row["secret_prev_enc"] is not None and row["secret_prev_until"] is not None and row["secret_prev_until"] > current_time:
                            previous = self._decrypt_secret(row["subscription_id"], row["secret_prev_enc"])
                    except (InvalidTag, ValueError, UnicodeDecodeError):
                        self._increment_metric("secret_decryption_failures")
                        raise
                    headers = _signed_headers(row["subscription_id"], secret, row["event_id"], body, previous_secret=previous)
                    status, _ = self._post_with_metrics(row["callback_url"], body, headers)
                except PermissionError:
                    status = 403
                except Exception:
                    status = 599

            retryable = status not in (403, 410, 413) and (status == 599 or status in (408, 429) or status >= 500)
            attempts = int(row["attempts"])
            state = "delivered" if 200 <= status < 300 else (
                "pending" if retryable and attempts < MAX_DELIVERY_ATTEMPTS else "failed"
            )
            failure_time = int(self.clock())
            next_attempt = failure_time + min(3600, 2 ** attempts) if state == "pending" else 0
            with self._db() as db:
                updated = db.execute(
                    """UPDATE event_deliveries SET status=?, next_attempt_at=?, last_status=?,
                              lease_until=NULL, lease_token=NULL
                       WHERE event_id=? AND subscription_id=? AND generation=?
                         AND status='sending' AND lease_token=?""",
                    (state, next_attempt, status, row["event_id"], row["subscription_id"], row["generation"], row["lease_token"]),
                )
                if status == 410 and updated.rowcount == 1:
                    invalidated = db.execute(
                        """UPDATE event_subscriptions SET active=0, generation=generation+1
                           WHERE id=? AND active=1 AND generation=?""",
                        (row["subscription_id"], row["generation"]),
                    )
                    if invalidated.rowcount == 1:
                        db.execute(
                            """UPDATE event_deliveries SET status='failed', next_attempt_at=0, last_status=410,
                                      lease_until=NULL, lease_token=NULL
                               WHERE subscription_id=? AND generation=? AND status IN ('pending','sending')""",
                            (row["subscription_id"], row["generation"]),
                        )
            if state == "delivered":
                delivered += 1
        return delivered


def build_event_request_models() -> tuple[type, type, type]:
    """Create SDK request models lazily so the core package stays SDK-optional."""
    from pydantic import BaseModel, ConfigDict, Field
    from mcp.types import RequestParams
    class Delivery(BaseModel):
        model_config = ConfigDict(extra="forbid")
        mode: str
        url: str
        secret: str | None = None

    class EventsListParams(RequestParams):
        model_config = ConfigDict(extra="forbid")
        cursor: str | None = None

    class EventsSubscribeParams(RequestParams):
        model_config = ConfigDict(extra="forbid", populate_by_name=True)
        name: str
        arguments: dict[str, Any] = Field(default_factory=dict)
        delivery: Delivery
        cursor: str | None = None
        ttl_ms: int | None = Field(default=None, alias="ttlMs", ge=60000, le=MAX_TTL_SECONDS * 1000)

    class EventsUnsubscribeParams(RequestParams):
        model_config = ConfigDict(extra="forbid")
        name: str
        arguments: dict[str, Any] = Field(default_factory=dict)
        delivery: Delivery

    return EventsListParams, EventsSubscribeParams, EventsUnsubscribeParams
