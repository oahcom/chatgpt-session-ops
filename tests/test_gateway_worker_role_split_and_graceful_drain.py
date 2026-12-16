import asyncio
import json
import os
import sqlite3
from datetime import datetime, timezone
import threading
import time
import uuid
try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None
import scripts.run_mcp_server as run_mcp_server
from scripts.run_mcp_server import run_worker
from pathlib import Path
from unittest.mock import Mock, patch
from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient

import pytest

from scripts.run_mcp_server import (
    DeploymentASGI,
    load_service_role,
)
from tests.test_so_mcp_p2_speed import ClientTestCase


class TestGatewayWorkerRoleSplitAndGracefulDrain(ClientTestCase):
    def _seed_acct1(self):
        account_dir = self.accounts / "acct1"
        account_dir.mkdir(parents=True, exist_ok=True)
        (account_dir / "access_token.txt").write_text(
            "test-access-token",
            encoding="utf-8",
        )
        (account_dir / "cookies.json").write_text(
            "{}",
            encoding="utf-8",
        )

    def test_wait_jobs_returns_gracefully_with_cursor_on_stop(self):
        client = self.make_client(
            execution_mode="worker",
            enable_async_harvest=False,
        )
        self.addCleanup(client.stop)

        principal_id = "graceful-stop-principal"
        tenant_id = "graceful-stop-tenant"

        execute_patch = patch.object(
            client,
            "_execute_job",
            return_value=None,
        )
        execute_patch.start()
        self.addCleanup(execute_patch.stop)

        accounts_patch = patch.object(
            client,
            "_active_accounts",
            return_value=["acct1"],
        )
        accounts_patch.start()
        self.addCleanup(accounts_patch.stop)

        result = client.enqueue(
            principal_id=principal_id,
            tenant_id=tenant_id,
            operation="session.create",
            arguments={},
            idempotency_key=str(uuid.uuid4()),
        )
        job_id = result["job_id"]

        outcome = {}

        def wait():
            started_at = time.monotonic()
            try:
                outcome["result"] = client.wait_jobs(
                    principal_id=principal_id,
                    tenant_id=tenant_id,
                    job_ids=[job_id],
                    timeout_seconds=60,
                )
            except Exception as exc:
                outcome["error"] = exc
            finally:
                outcome["elapsed"] = time.monotonic() - started_at

        thread = threading.Thread(target=wait, daemon=True)
        thread.start()

        time.sleep(0.1)
        client.stop()
        thread.join(timeout=2)

        assert not thread.is_alive()
        assert "error" not in outcome, outcome.get("error")
        assert outcome["elapsed"] < 1.0

        response = outcome["result"]
        assert response["timed_out"] is True
        assert response["wait_cursor"]
        assert response["next_poll_after_ms"] == 1000

    def test_deployment_asgi_healthz_and_readyz_return_503_when_draining(self):
        class BackgroundTask:
            def __init__(self):
                self.started = False
                self.stopped = False

            def start(self):
                self.started = True

            def stop(self, wait_timeout=None):
                self.stopped = True

        task = BackgroundTask()

        async def inner(scope, receive, send):
            if scope["type"] == "lifespan":
                while True:
                    message = await receive()
                    if message["type"] == "lifespan.startup":
                        await send({"type": "lifespan.startup.complete"})
                    elif message["type"] == "lifespan.shutdown":
                        await send({"type": "lifespan.shutdown.complete"})
                        return
            else:
                await receive()

        app = DeploymentASGI(
            inner,
            issuer="https://issuer.example",
            audience="https://so-mcp.example/so-mcp",
            background_tasks=[task],
            readiness_snapshot=lambda: {
                "role": "gateway",
                "store": {
                    "outbox": {
                        "pending": 0,
                        "oldest_pending_age_seconds": 0,
                        "retry_exhausted": 0,
                    }
                },
            },
        )

        async def exercise():
            lifespan_messages = iter(
                [
                    {"type": "lifespan.startup"},
                    {"type": "lifespan.shutdown"},
                ]
            )
            lifespan_responses = []

            async def lifespan_receive():
                return next(lifespan_messages)

            async def lifespan_send(message):
                lifespan_responses.append(message)

            await app(
                {"type": "lifespan"},
                lifespan_receive,
                lifespan_send,
            )

            assert task.started
            assert task.stopped
            assert app._draining is True

            async def request(path):
                messages = []

                async def receive():
                    return {
                        "type": "http.request",
                        "body": b"",
                        "more_body": False,
                    }

                async def send(message):
                    messages.append(message)

                await app(
                    {
                        "type": "http",
                        "method": "GET",
                        "path": path,
                        "headers": [],
                        "query_string": b"",
                        "server": ("localhost", 8000),
                        "scheme": "http",
                    },
                    receive,
                    send,
                )
                return messages

            for path in ("/healthz", "/readyz"):
                messages = await request(path)
                assert messages[0]["status"] == 503
                assert json.loads(messages[1]["body"]) == {
                    "status": "draining"
                }

        asyncio.run(exercise())

    def test_gateway_and_worker_coexist_on_same_db_and_runtime_dir_and_process_queued_job(self):
        worker = self.make_client(
            execution_mode="worker",
            enable_async_harvest=False,
        )
        gateway = self.make_client(
            execution_mode="gateway",
            enable_async_harvest=False,
        )

        self.addCleanup(worker.stop)
        self.addCleanup(gateway.stop)

        assert gateway._executor is None
        assert not gateway._process_cli_owner_acquired

        principal_id = "coexist-principal"
        tenant_id = "coexist-tenant"

        accounts_patch = patch.object(
            gateway,
            "_active_accounts",
            return_value=["acct1"],
        )
        accounts_patch.start()
        self.addCleanup(accounts_patch.stop)

        result = gateway.enqueue(
            principal_id=principal_id,
            tenant_id=tenant_id,
            operation="session.create",
            arguments={},
            idempotency_key=str(uuid.uuid4()),
        )
        job_id = result["job_id"]

        with gateway._connect() as conn:
            row = conn.execute(
                "SELECT status FROM chatgpt_jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()

        assert row is not None
        assert row["status"] == "queued"

        submitted = []
        submitted_event = threading.Event()

        def execute_job(candidate_job_id, *args, **kwargs):
            submitted.append(candidate_job_id)
            submitted_event.set()

        execute_patch = patch.object(
            worker,
            "_execute_job",
            side_effect=execute_job,
        )
        execute_patch.start()
        self.addCleanup(execute_patch.stop)

        dispatched = worker._dispatch_queued_jobs()

        assert dispatched >= 1
        assert submitted_event.wait(timeout=2)
        assert job_id in submitted

        with gateway._connect() as conn:
            conn.execute(
                """
                UPDATE chatgpt_jobs
                SET status = 'succeeded',
                    terminal_version = 1
                WHERE job_id = ?
                """,
                (job_id,),
            )
            conn.commit()

        response = gateway.wait_jobs(
            principal_id=principal_id,
            tenant_id=tenant_id,
            job_ids=[job_id],
            timeout_seconds=1,
        )

        assert response["timed_out"] is False

    def test_load_service_role_and_gateway_mode_skips_dispatcher_and_readyz_ok(self):
        assert load_service_role("all") == "all"
        assert load_service_role("gateway") == "gateway"
        assert load_service_role("worker") == "worker"

        with pytest.raises(RuntimeError):
            load_service_role("invalid")

        async def inner(scope, receive, send):
            await receive()

        app = DeploymentASGI(
            inner,
            issuer="https://issuer.example",
            audience="https://so-mcp.example/so-mcp",
            background_tasks=[],
            readiness_snapshot=lambda: {
                "role": "gateway",
                "store": {
                    "outbox": {
                        "pending": 0,
                        "oldest_pending_age_seconds": 0,
                        "retry_exhausted": 0,
                    }
                },
            },
        )

        async def exercise():
            messages = []

            async def receive():
                return {
                    "type": "http.request",
                    "body": b"",
                    "more_body": False,
                }

            async def send(message):
                messages.append(message)

            await app(
                {
                    "type": "http",
                    "method": "GET",
                    "path": "/readyz",
                    "headers": [],
                    "query_string": b"",
                    "server": ("localhost", 8000),
                    "scheme": "http",
                },
                receive,
                send,
            )

            assert messages[0]["status"] == 200
            body = json.loads(messages[1]["body"])
            assert body["status"] == "ready"
            assert body["reasons"] == []

        asyncio.run(exercise())

    def test_deploy_paths_txt_entries_all_exist(self):
        repository_root = Path(__file__).resolve().parents[1]
        paths_file = repository_root / "deploy" / "paths.txt"

        assert paths_file.is_file()

        entries = [
            line.strip()
            for line in paths_file.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]

        assert entries

        missing = [
            entry
            for entry in entries
            if not (repository_root / entry).exists()
        ]

        assert not missing, f"Missing deploy paths: {missing}"

    def _readyz_for_gateway(self, gateway):
        async def inner(scope, receive, send):
            await receive()

        app = DeploymentASGI(
            inner,
            issuer="https://issuer.example",
            audience="https://so-mcp.example/so-mcp",
            background_tasks=[],
            readiness_snapshot=lambda: {
                "role": "gateway",
                "store": {
                    "outbox": {
                        "pending": 0,
                        "oldest_pending_age_seconds": 0,
                        "retry_exhausted": 0,
                    }
                },
                "worker": gateway.worker_heartbeat_snapshot(),
            },
        )

        async def exercise():
            messages = []

            async def receive():
                return {"type": "http.request", "body": b"", "more_body": False}

            async def send(message):
                messages.append(message)

            await app(
                {
                    "type": "http",
                    "method": "GET",
                    "path": "/readyz",
                    "headers": [],
                    "query_string": b"",
                    "server": ("localhost", 8000),
                    "scheme": "http",
                },
                receive,
                send,
            )
            return messages[0]["status"], json.loads(messages[1]["body"])

        return asyncio.run(exercise())

    def test_gateway_mode_does_not_sync_runtime_accounts_on_init_or_active_check(self):
        with patch.object(
            ChatGPTDirectClient,
            "_sync_runtime_accounts",
            new=Mock(),
        ) as sync_runtime_accounts:
            gateway = self.make_client(
                execution_mode="gateway",
                enable_async_harvest=False,
            )
            self.addCleanup(gateway.stop)
            sync_runtime_accounts.assert_not_called()

            gateway._active_accounts()

            sync_runtime_accounts.assert_not_called()

    def test_worker_heartbeat_recorded_and_gateway_readyz_detects_missing_fresh_and_stale(self):
        worker = self.make_client(
            execution_mode="worker",
            enable_async_harvest=False,
        )
        gateway = self.make_client(
            execution_mode="gateway",
            enable_async_harvest=False,
        )
        self.addCleanup(worker.stop)
        self.addCleanup(gateway.stop)

        missing = gateway.worker_heartbeat_snapshot()
        self.assertFalse(missing["present"])
        self.assertTrue(missing["stale"])

        status, body = self._readyz_for_gateway(gateway)
        self.assertEqual(status, 503)
        self.assertIn("worker_heartbeat_missing", body["reasons"])

        worker._record_worker_heartbeat(force=True)

        fresh = gateway.worker_heartbeat_snapshot()
        self.assertTrue(fresh["present"])
        self.assertFalse(fresh["stale"])
        self.assertEqual(fresh["loop_seq"], 1)

        status, body = self._readyz_for_gateway(gateway)
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "ready")
        self.assertEqual(body["reasons"], [])

        with gateway._db_lock, gateway._connect() as conn:
            conn.execute(
                """
                UPDATE chatgpt_worker_heartbeat
                SET updated_at = ?
                WHERE worker_role = 'worker'
                """,
                ("2020-01-01T00:00:00+00:00",),
            )

        stale = gateway.worker_heartbeat_snapshot()
        self.assertTrue(stale["present"])
        self.assertTrue(stale["stale"])

        status, body = self._readyz_for_gateway(gateway)
        self.assertEqual(status, 503)
        self.assertIn("worker_stale", body["reasons"])

    def test_role_all_heartbeat_is_visible_to_gateway(self):
        worker = self.make_client(
            execution_mode="all",
            enable_async_harvest=False,
        )
        self.addCleanup(worker.stop)

        gateway = self.make_client(
            execution_mode="gateway",
            enable_async_harvest=False,
        )
        self.addCleanup(gateway.stop)

        worker._record_worker_heartbeat(force=True)

        snapshot = gateway.worker_heartbeat_snapshot()
        self.assertTrue(snapshot["present"])
        self.assertFalse(snapshot["stale"])
        self.assertEqual(snapshot["pid"], os.getpid())
        self.assertEqual(snapshot["loop_seq"], 1)

        status, body = self._readyz_for_gateway(gateway)
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "ready")
        self.assertEqual(body["reasons"], [])

    def test_worker_heartbeat_within_future_clock_skew_is_fresh(self):
        worker = self.make_client(
            execution_mode="worker",
            enable_async_harvest=False,
        )
        self.addCleanup(worker.stop)

        gateway = self.make_client(
            execution_mode="gateway",
            enable_async_harvest=False,
        )
        self.addCleanup(gateway.stop)

        worker._record_worker_heartbeat(force=True)

        now = time.time()
        future_timestamp = datetime.fromtimestamp(
            now + 2.0,
            tz=timezone.utc,
        ).isoformat()

        with gateway._db_lock, gateway._connect() as conn:
            conn.execute(
                """
                UPDATE chatgpt_worker_heartbeat
                SET updated_at = ?
                WHERE worker_role = 'worker'
                """,
                (future_timestamp,),
            )

        with patch(
            "src.session_ops.chatgpt_direct_client.time.time",
            return_value=now,
        ):
            snapshot = gateway.worker_heartbeat_snapshot()
            self.assertTrue(snapshot["present"])
            self.assertFalse(snapshot["stale"])
            self.assertEqual(snapshot["age_seconds"], 0.0)

            status, body = self._readyz_for_gateway(gateway)

        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "ready")
        self.assertEqual(body["reasons"], [])

    def test_worker_heartbeat_beyond_future_clock_skew_is_stale(self):
        worker = self.make_client(
            execution_mode="worker",
            enable_async_harvest=False,
        )
        self.addCleanup(worker.stop)

        gateway = self.make_client(
            execution_mode="gateway",
            enable_async_harvest=False,
        )
        self.addCleanup(gateway.stop)

        worker._record_worker_heartbeat(force=True)

        now = time.time()
        future_timestamp = datetime.fromtimestamp(
            now + 30.0,
            tz=timezone.utc,
        ).isoformat()

        with gateway._db_lock, gateway._connect() as conn:
            conn.execute(
                """
                UPDATE chatgpt_worker_heartbeat
                SET updated_at = ?
                WHERE worker_role = 'worker'
                """,
                (future_timestamp,),
            )

        with patch(
            "src.session_ops.chatgpt_direct_client.time.time",
            return_value=now,
        ):
            snapshot = gateway.worker_heartbeat_snapshot()
            self.assertTrue(snapshot["present"])
            self.assertTrue(snapshot["stale"])
            self.assertEqual(snapshot["age_seconds"], -30.0)

            status, body = self._readyz_for_gateway(gateway)

        self.assertEqual(status, 503)
        self.assertIn("worker_stale", body["reasons"])

    def test_worker_stop_clears_own_heartbeat_but_preserves_other_pid(self):
        worker = self.make_client(
            execution_mode="worker",
            enable_async_harvest=False,
        )
        self.addCleanup(worker.stop)

        gateway = self.make_client(
            execution_mode="gateway",
            enable_async_harvest=False,
        )
        self.addCleanup(gateway.stop)

        worker._record_worker_heartbeat(force=True)
        self.assertTrue(gateway.worker_heartbeat_snapshot()["present"])

        worker.stop()

        missing = gateway.worker_heartbeat_snapshot()
        self.assertFalse(missing["present"])
        status, body = self._readyz_for_gateway(gateway)
        self.assertEqual(status, 503)
        self.assertIn("worker_heartbeat_missing", body["reasons"])

        foreign_pid = os.getpid() + 10000
        with gateway._db_lock, gateway._connect() as conn:
            conn.execute(
                """
                INSERT INTO chatgpt_worker_heartbeat (
                    worker_role, pid, loop_seq, updated_at
                ) VALUES ('worker', ?, 7, ?)
                ON CONFLICT(worker_role) DO UPDATE SET
                    pid = excluded.pid,
                    loop_seq = excluded.loop_seq,
                    updated_at = excluded.updated_at
                """,
                (
                    foreign_pid,
                    datetime.now(timezone.utc).isoformat(),
                ),
            )

        replacement_worker = self.make_client(
            execution_mode="worker",
            enable_async_harvest=False,
        )
        self.addCleanup(replacement_worker.stop)

        # Its shutdown must not delete a row owned by a different PID.
        replacement_worker.stop()

        preserved = gateway.worker_heartbeat_snapshot()
        self.assertTrue(preserved["present"])
        self.assertEqual(preserved["pid"], foreign_pid)
        self.assertFalse(preserved["stale"])

    def test_gateway_startup_does_not_recover_worker_jobs_or_receipts(self):
        worker = self.make_client(
            execution_mode="worker",
            enable_async_harvest=False,
        )
        self.addCleanup(worker.stop)

        with (
            patch.object(worker, "_validate_create_account"),
            patch.object(worker._executor, "submit"),
        ):
            created = worker.enqueue(
                principal_id="gateway-recovery-principal",
                tenant_id="gateway-recovery-tenant",
                operation="session.create",
                arguments={"account": "acct1", "prompt": "test"},
                idempotency_key=str(uuid.uuid4()),
            )

        job_id = created["job_id"]
        expected_harvest_after = "2099-01-01T00:00:00Z"

        with worker._db_lock, worker._connect() as conn:
            conn.execute(
                """
                UPDATE chatgpt_jobs
                SET status='running',
                    started_at='2026-12-03T00:00:00Z',
                    phase='harvesting',
                    harvest_after=?
                WHERE job_id=?
                """,
                (expected_harvest_after, job_id),
            )
            conn.execute(
                """
                UPDATE chatgpt_session_create_receipts
                SET state='POST_STARTED'
                WHERE job_id=?
                """,
                (job_id,),
            )

        gateway = self.make_client(
            execution_mode="gateway",
            enable_async_harvest=False,
        )
        self.addCleanup(gateway.stop)

        with gateway._connect() as conn:
            job = conn.execute(
                """
                SELECT status, harvest_after
                FROM chatgpt_jobs
                WHERE job_id=?
                """,
                (job_id,),
            ).fetchone()
            receipt = conn.execute(
                """
                SELECT state
                FROM chatgpt_session_create_receipts
                WHERE job_id=?
                """,
                (job_id,),
            ).fetchone()

        self.assertIsNotNone(job)
        self.assertIsNotNone(receipt)
        self.assertEqual(job["status"], "running")
        self.assertEqual(job["harvest_after"], expected_harvest_after)
        self.assertEqual(receipt["state"], "POST_STARTED")

    def test_timed_out_stop_does_not_release_worker_process_lock(self):
        worker = self.make_client(
            execution_mode="worker",
            enable_async_harvest=False,
        )
        self.addCleanup(worker.stop)

        lock_paths = (
            Path(f"{worker.database_path}.lock"),
            Path(worker.runtime_dir) / ".chatgpt-direct-client.lock",
        )
        worker._shutdown_timed_out = True
        try:
            worker.stop(wait_timeout=0.01)

            self.assertTrue(worker._process_lock_files)
            self.assertEqual(len(worker._process_lock_files), len(lock_paths))
            self.assertTrue(all(not f.closed for f in worker._process_lock_files))

            if fcntl is not None:
                for lock_path in lock_paths:
                    fd = os.open(lock_path, os.O_RDWR)
                    try:
                        with self.assertRaises(BlockingIOError):
                            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    finally:
                        os.close(fd)
        finally:
            worker._close_wal_anchor()
            worker._release_process_lock()

        if fcntl is not None:
            for lock_path in lock_paths:
                fd = os.open(lock_path, os.O_RDWR)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(fd, fcntl.LOCK_UN)
                finally:
                    os.close(fd)

    def test_timed_out_stop_skips_clear_heartbeat_and_does_not_deadlock_on_db_lock(self):
        worker = self.make_client(
            execution_mode="worker",
            enable_async_harvest=False,
        )
        gateway = self.make_client(
            execution_mode="gateway",
            enable_async_harvest=False,
        )
        self.addCleanup(gateway.stop)
        worker._record_worker_heartbeat(force=True)
        self.assertTrue(gateway.worker_heartbeat_snapshot()["present"])

        lock_held = threading.Event()
        release_task = threading.Event()

        def _hold_db_lock():
            with worker._db_lock:
                lock_held.set()
                release_task.wait(timeout=5.0)

        future = worker._executor.submit(_hold_db_lock)
        self.assertTrue(lock_held.wait(timeout=2.0))
        try:
            started_at = time.monotonic()
            worker.stop(wait_timeout=0.05)
            elapsed = time.monotonic() - started_at

            self.assertTrue(worker.shutdown_timed_out)
            self.assertLess(elapsed, 1.0)
        finally:
            release_task.set()
            future.result(timeout=2.0)
            worker._executor.shutdown(wait=True)
            worker._close_wal_anchor()
            worker._release_process_lock()

        snapshot = gateway.worker_heartbeat_snapshot()
        self.assertTrue(snapshot["present"])
        self.assertEqual(snapshot["pid"], os.getpid())

    def test_gateway_does_not_migrate_legacy_v0_session_create_receipts(self):
        conn = sqlite3.connect(self.db)
        try:
            conn.executescript("""
                CREATE TABLE chatgpt_jobs (
                    job_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    principal_id TEXT NOT NULL,
                    operation TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL,
                    status TEXT NOT NULL,
                    conversation_id TEXT,
                    requested_account TEXT,
                    resolved_account TEXT,
                    prompt_path TEXT,
                    created_at TEXT NOT NULL,
                    started_at TEXT,
                    completed_at TEXT,
                    result_json TEXT,
                    error_json TEXT,
                    outcome_unknown INTEGER NOT NULL DEFAULT 0,
                    terminal_version INTEGER NOT NULL DEFAULT 0,
                    arguments_json TEXT NOT NULL DEFAULT '{}',
                    UNIQUE(tenant_id, principal_id, operation, idempotency_key)
                );

                CREATE TABLE chatgpt_session_create_receipts (
                    job_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    principal_id TEXT NOT NULL,
                    requested_account TEXT NOT NULL,
                    account TEXT,
                    state TEXT NOT NULL,
                    user_message_id TEXT,
                    submitted_at TEXT,
                    http_status INTEGER,
                    conversation_id TEXT,
                    archive_path TEXT,
                    archive_sha256 TEXT,
                    archive_size INTEGER,
                    created_at TEXT NOT NULL
                );

                INSERT INTO chatgpt_jobs (
                    job_id, tenant_id, principal_id, operation,
                    idempotency_key, status, requested_account, created_at
                ) VALUES (
                    'legacy-job', 'legacy-tenant', 'legacy-principal',
                    'session.create', 'legacy-key', 'running', 'acct1',
                    '2026-12-01T00:00:00Z'
                );

                INSERT INTO chatgpt_session_create_receipts (
                    job_id, tenant_id, principal_id, requested_account,
                    state, created_at
                ) VALUES (
                    'legacy-job', 'legacy-tenant', 'legacy-principal',
                    'acct1', 'POST_STARTED', '2026-12-01T00:00:00Z'
                );

                PRAGMA user_version = 0;
            """)
            conn.commit()
        finally:
            conn.close()

        gateway = self.make_client(
            execution_mode="gateway",
            enable_async_harvest=False,
        )
        self.addCleanup(gateway.stop)

        with gateway._connect() as conn:
            self.assertEqual(
                conn.execute("PRAGMA user_version").fetchone()[0],
                0,
            )

            receipt_columns = {
                row["name"]
                for row in conn.execute(
                    "PRAGMA table_info(chatgpt_session_create_receipts)"
                )
            }
            self.assertNotIn("attempt_id", receipt_columns)

            receipt = conn.execute(
                """
                SELECT job_id, state
                FROM chatgpt_session_create_receipts
                WHERE job_id='legacy-job'
                """
            ).fetchone()
            job = conn.execute(
                """
                SELECT status, active_attempt_id
                FROM chatgpt_jobs
                WHERE job_id='legacy-job'
                """
            ).fetchone() if "active_attempt_id" in {
                row["name"]
                for row in conn.execute("PRAGMA table_info(chatgpt_jobs)")
            } else conn.execute(
                "SELECT status FROM chatgpt_jobs WHERE job_id='legacy-job'"
            ).fetchone()

        self.assertEqual(dict(receipt), {
            "job_id": "legacy-job",
            "state": "POST_STARTED",
        })
        self.assertEqual(job["status"], "running")
        if "active_attempt_id" in job.keys():
            self.assertIsNone(job["active_attempt_id"])
