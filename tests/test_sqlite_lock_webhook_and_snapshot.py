"""Real SQLite lock and asyncio concurrency tests for snapshot refresh polling and GitHub webhook ingress."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path

from src.session_ops.direct_client_pkg.snapshot_sessions import SnapshotSessionsMixin
from src.session_ops.github_webhook_ingress import GitHubWebhookIngress


def _sign(secret: bytes, body: bytes) -> str:
    return "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest()


def _make_scope_receive_send(body: bytes, headers: dict[str, str], path: str = "/webhooks/github"):
    scope = {
        "type": "http",
        "method": "POST",
        "path": path,
        "headers": [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in headers.items()],
    }
    sent_body = False

    async def receive():
        nonlocal sent_body
        if not sent_body:
            sent_body = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    responses: list[dict] = []

    async def send(message):
        responses.append(message)

    return scope, receive, send, responses


class _MinimalSnapshotHarness(SnapshotSessionsMixin):
    def __init__(self, db_path: Path) -> None:
        self.execution_mode = "worker"
        self._closed = False
        self._db_lock = threading.RLock()
        self._harvest_in_flight_lock = threading.Lock()
        self._snapshot_refresh_in_flight_conversations: set[str] = set()
        self._db_path = db_path

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path), timeout=0.05)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=50")
        return conn


    def _run_with_sqlite_cantopen_retry(
        self,
        op,
        *,
        with_db_lock: bool = False,
        begin_immediate: bool = False,
        retry_delays=None,
    ):
        def _invoke():
            with self._connect() as conn:
                if begin_immediate:
                    conn.execute("BEGIN IMMEDIATE")
                return op(conn)

        if with_db_lock:
            with self._db_lock:
                return _invoke()
        return _invoke()

class SnapshotRefreshLockContentionTests(unittest.TestCase):
    def test_poll_due_snapshot_refresh_does_not_block_on_active_wal_writer(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "work-items.sqlite3"
            setup = sqlite3.connect(str(db_path))
            setup.execute("PRAGMA journal_mode=WAL")
            setup.execute(
                """
                CREATE TABLE chatgpt_snapshot_refresh_requests (
                    conversation_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    principal_id TEXT NOT NULL,
                    account TEXT NOT NULL,
                    status TEXT NOT NULL,
                    request_gen INTEGER NOT NULL DEFAULT 1,
                    completed_gen INTEGER NOT NULL DEFAULT 0,
                    failed_gen INTEGER NOT NULL DEFAULT 0,
                    claim_token TEXT,
                    lease_expires_at TEXT,
                    rerun_requested INTEGER NOT NULL DEFAULT 0,
                    error_code TEXT,
                    error_detail TEXT,
                    retryable INTEGER NOT NULL DEFAULT 0,
                    requested_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT
                )
                """
            )
            setup.commit()
            setup.close()

            # Hold a real SQLite WAL write lock on a separate connection.
            writer = sqlite3.connect(str(db_path), isolation_level=None, timeout=5.0)
            writer.execute("BEGIN IMMEDIATE")
            try:
                harness = _MinimalSnapshotHarness(db_path)
                # Must succeed without acquiring a write lock or raising OperationalError.
                processed = harness._process_snapshot_refresh_requests()
                self.assertEqual(processed, 0)
            finally:
                writer.execute("ROLLBACK")
                writer.close()


class _RealLockedAuditStore:
    """Minimal events_store backed by a real SQLite WAL database."""

    def __init__(self, db_path: Path, *, busy_timeout_ms: int = 50) -> None:
        self.db_path = db_path
        self.busy_timeout_ms = busy_timeout_ms
        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS github_webhook_audit (
                audit_id TEXT PRIMARY KEY,
                delivery_id TEXT,
                event_name TEXT,
                outcome TEXT NOT NULL,
                reason TEXT NOT NULL,
                created_at REAL NOT NULL
            )
            """
        )
        conn.commit()
        conn.close()

    def resolve_github_work_item(self, repo: str, pr_number: int) -> str:
        raise ValueError("github_work_item_match_count:0")

    def publish_github_event(self, event: dict) -> bool:
        return True

    def audit_github_webhook(
        self, delivery_id: str | None, event_name: str | None, outcome: str, reason: str
    ) -> None:
        conn = sqlite3.connect(str(self.db_path), timeout=self.busy_timeout_ms / 1000.0)
        try:
            conn.execute(f"PRAGMA busy_timeout={self.busy_timeout_ms}")
            conn.execute(
                "INSERT INTO github_webhook_audit(audit_id,delivery_id,event_name,outcome,reason,created_at) VALUES(?,?,?,?,?,?)",
                ("gwa_test", delivery_id, event_name, outcome, reason[:200], time.time()),
            )
            conn.commit()
        finally:
            conn.close()


class GitHubWebhookIngressLockAndConcurrencyTests(unittest.IsolatedAsyncioTestCase):
    async def test_unbound_pr_returns_422_even_when_sqlite_write_locked(self) -> None:
        secret = b"test-webhook-secret"
        payload = json.dumps(
            {
                "action": "completed",
                "repository": {"full_name": "oahcom/AiMemoryBrainArchitecture"},
                "check_run": {
                    "id": 42,
                    "name": "unit-tests",
                    "status": "completed",
                    "conclusion": "success",
                    "head_sha": "a" * 40,
                    "pull_requests": [{"number": 9999}],
                },
            }
        ).encode("utf-8")

        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "events.sqlite3"
            store = _RealLockedAuditStore(db_path, busy_timeout_ms=50)
            ingress = GitHubWebhookIngress(store, secret)

            writer = sqlite3.connect(str(db_path), isolation_level=None, timeout=5.0)
            writer.execute("BEGIN IMMEDIATE")
            try:
                scope, receive, send, responses = _make_scope_receive_send(
                    payload,
                    {
                        "X-GitHub-Event": "check_run",
                        "X-GitHub-Delivery": "11111111-2222-3333-4444-555555555555",
                        "X-Hub-Signature-256": _sign(secret, payload),
                    },
                )
                await ingress(scope, receive, send)
            finally:
                writer.execute("ROLLBACK")
                writer.close()

            start = next(m for m in responses if m["type"] == "http.response.start")
            self.assertEqual(start["status"], 422)

    async def test_webhook_sqlite_wait_does_not_freeze_asyncio_event_loop(self) -> None:
        secret = b"test-webhook-secret"
        payload = json.dumps({"zen": "keep it moving"}).encode("utf-8")
        entered = threading.Event()
        release = threading.Event()

        class _SlowAuditStore:
            def audit_github_webhook(self, delivery_id, event_name, outcome, reason):
                entered.set()
                release.wait(timeout=2.0)

        ingress = GitHubWebhookIngress(_SlowAuditStore(), secret)
        scope, receive, send, responses = _make_scope_receive_send(
            payload,
            {
                "X-GitHub-Event": "ping",
                "X-GitHub-Delivery": "11111111-2222-3333-4444-555555555556",
                "X-Hub-Signature-256": _sign(secret, payload),
            },
        )

        webhook_task = asyncio.create_task(ingress(scope, receive, send))
        ticks = 0
        # Wait until the worker thread is blocked inside audit_github_webhook,
        # while verifying the event loop keeps ticking smoothly.
        deadline = time.monotonic() + 2.0
        while not entered.is_set() and time.monotonic() < deadline:
            await asyncio.sleep(0.005)
        self.assertTrue(entered.is_set(), "audit_github_webhook did not run")

        for _ in range(5):
            await asyncio.sleep(0.01)
            ticks += 1
        self.assertEqual(ticks, 5)
        self.assertFalse(webhook_task.done())

        release.set()
        await webhook_task
        start = next(m for m in responses if m["type"] == "http.response.start")
        self.assertEqual(start["status"], 202)

    async def test_publish_sqlite_lock_returns_503_and_non_lock_propagates(self) -> None:
        secret = b"test-webhook-secret"
        payload = json.dumps(
            {
                "action": "completed",
                "repository": {"full_name": "oahcom/AiMemoryBrainArchitecture"},
                "check_run": {
                    "id": 43,
                    "name": "unit-tests",
                    "status": "completed",
                    "conclusion": "success",
                    "head_sha": "b" * 40,
                    "pull_requests": [{"number": 1001}],
                },
            }
        ).encode("utf-8")

        class _LockedPublishStore:
            def resolve_github_work_item(self, repo: str, pr_number: int) -> str:
                return "wi_test_123"

            def publish_github_event(self, event: dict) -> bool:
                raise sqlite3.OperationalError("database is locked")

            def audit_github_webhook(self, delivery_id, event_name, outcome, reason):
                pass

        ingress = GitHubWebhookIngress(_LockedPublishStore(), secret)
        scope, receive, send, responses = _make_scope_receive_send(
            payload,
            {
                "X-GitHub-Event": "check_run",
                "X-GitHub-Delivery": "11111111-2222-3333-4444-555555555557",
                "X-Hub-Signature-256": _sign(secret, payload),
            },
        )
        await ingress(scope, receive, send)
        start = next(m for m in responses if m["type"] == "http.response.start")
        self.assertEqual(start["status"], 503)

        class _BrokenSchemaStore:
            def audit_github_webhook(self, delivery_id, event_name, outcome, reason):
                raise sqlite3.OperationalError("no such table: github_webhook_audit")

        broken_ingress = GitHubWebhookIngress(_BrokenSchemaStore(), secret)
        scope2, receive2, send2, _ = _make_scope_receive_send(
            b"{}",
            {
                "X-GitHub-Event": "ping",
                "X-GitHub-Delivery": "11111111-2222-3333-4444-555555555558",
                "X-Hub-Signature-256": _sign(secret, b"{}"),
            },
        )
        with self.assertRaises(sqlite3.OperationalError):
            await broken_ingress(scope2, receive2, send2)


if __name__ == "__main__":
    unittest.main()
