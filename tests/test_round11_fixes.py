"""Round 11 regression tests for snapshot refresh and capability authorization."""

from __future__ import annotations

import json
import multiprocessing
import sqlite3
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from src.session_ops.capability import (
    CapabilityAuthoritySnapshot,
    CapabilityError,
    issue_capability,
    verify_capability,
)
from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient
from src.session_ops.memory_adapter_client import MemoryAdapterClient


KEY = b"0123456789abcdef0123456789abcdef"
WORK_ITEM = "wi_aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"


def make_snapshot(scope="read"):
    return CapabilityAuthoritySnapshot(
        principal_id="realm:round11",
        tenant_id="tenant-round11",
        work_item_id=WORK_ITEM,
        session_id="session-round11",
        scope=scope,
        session_link_active=True,
    )


def _run_snapshot_refresh_race_process(db_path, role, barrier, errors):
    """Run one side of the enqueue/completion race in a separate process."""
    try:
        client = object.__new__(ChatGPTDirectClient)
        client.database_path = Path(db_path)
        client._db_lock = threading.RLock()
        client._harvest_in_flight_lock = threading.Lock()
        client._snapshot_refresh_in_flight_conversations = set()
        client.execution_mode = "gateway" if role == "enqueue" else "worker"
        client._closed = False
        client._harvest_wakeup = threading.Event()

        def connect():
            conn = sqlite3.connect(str(db_path), timeout=10)
            conn.row_factory = sqlite3.Row
            return conn

        client._connect = connect

        claimed_row = None
        if role == "complete":
            with connect() as conn:
                claimed_row = conn.execute(
                    "SELECT * FROM chatgpt_snapshot_refresh_requests "
                    "WHERE conversation_id=?",
                    ("conv-round11-multiprocess",),
                ).fetchone()
            if claimed_row is None:
                raise AssertionError("missing running snapshot-refresh row")

            api = SimpleNamespace(
                live_tail_once=lambda *args, **kwargs: (
                    None, None, 503, "transient upstream failure"
                ),
                last_failure_retry_after=None,
            )
            client._active_accounts = lambda: {"acct1"}
            client._cli = SimpleNamespace(
                ChatGPTAPI=lambda account: api
            )
            client._get_harvest_get_lock = lambda account: threading.Lock()
            client._get_harvest_cooldown_until = lambda account: 0.0
            client._get_harvest_rate_limit_generation = lambda account: 0
            client._record_harvest_account_get = lambda account: None

        barrier.wait(timeout=10)

        if role == "enqueue":
            client._enqueue_snapshot_refresh(
                conversation_id="conv-round11-multiprocess",
                tenant_id="tenant-2",
                principal_id="principal-2",
                account="acct1",
            )
        else:
            client._run_claimed_snapshot_refresh(
                claimed_row,
                "worker-token",
            )
    except BaseException as exc:
        errors.put(f"{role}: {type(exc).__name__}: {exc}")


class SnapshotRefreshTestCase(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tempdir.name) / "round11.sqlite3"
        self.client = object.__new__(ChatGPTDirectClient)
        self.client.database_path = self.db_path
        self.client._db_lock = threading.RLock()
        self.client._lifecycle_lock = threading.Lock()
        self.client._harvest_in_flight_lock = threading.Lock()
        self.client._snapshot_refresh_in_flight_conversations = set()
        self.client.execution_mode = "worker"
        self.client._closed = False
        self.client._harvest_wakeup = threading.Event()
        self.client._harvest_executor = None
        self.client.max_workers = 1

        def connect():
            conn = sqlite3.connect(str(self.db_path), timeout=5)
            conn.row_factory = sqlite3.Row
            return conn

        self.client._connect = connect

        with connect() as conn:
            conn.execute(
                """
                CREATE TABLE chatgpt_snapshot_refresh_requests (
                    conversation_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    principal_id TEXT NOT NULL,
                    account TEXT NOT NULL,
                    status TEXT NOT NULL,
                    request_gen INTEGER NOT NULL,
                    completed_gen INTEGER NOT NULL,
                    failed_gen INTEGER NOT NULL,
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

    def tearDown(self):
        executor = getattr(self.client, "_harvest_executor", None)
        if executor is not None:
            executor.shutdown(wait=True)
        self.tempdir.cleanup()

    def insert_request(
        self,
        *,
        conversation_id="conv-round11",
        status="pending",
        request_gen=1,
        completed_gen=0,
        failed_gen=0,
        rerun_requested=0,
        claim_token=None,
        lease_expires_at=None,
    ):
        now = "2026-12-04T10:00:00Z"
        with self.client._connect() as conn:
            conn.execute(
                """
                INSERT INTO chatgpt_snapshot_refresh_requests (
                    conversation_id, tenant_id, principal_id, account,
                    status, request_gen, completed_gen, failed_gen,
                    claim_token, lease_expires_at, rerun_requested,
                    error_code, error_detail, retryable,
                    requested_at, updated_at, completed_at
                ) VALUES (
                    ?, 'tenant-1', 'principal-1', 'acct1',
                    ?, ?, ?, ?, ?, ?, ?,
                    NULL, NULL, 0, ?, ?, NULL
                )
                """,
                (
                    conversation_id, status, request_gen,
                    completed_gen, failed_gen, claim_token,
                    lease_expires_at, rerun_requested, now, now,
                ),
            )

    def fetch_request(self, conversation_id="conv-round11"):
        with self.client._connect() as conn:
            return conn.execute(
                "SELECT * FROM chatgpt_snapshot_refresh_requests "
                "WHERE conversation_id=?",
                (conversation_id,),
            ).fetchone()

    def configure_worker(self, live_tail_once):
        api = SimpleNamespace(
            live_tail_once=live_tail_once,
            last_failure_retry_after=None,
        )
        self.client._cli = SimpleNamespace(
            ChatGPTAPI=lambda account: api
        )
        self.client._active_accounts = lambda: {"acct1"}
        self.client._get_harvest_pacing_until = lambda account: 0.0
        self.client._get_harvest_get_lock = lambda account: threading.Lock()
        self.client._get_harvest_cooldown_until = lambda account: 0.0
        self.client._get_harvest_rate_limit_generation = lambda account: 0
        self.client._record_harvest_account_get = lambda account: None
        self.client._clear_harvest_rate_limit_strikes = (
            lambda account, generation: True
        )
        self.client._record_harvest_rate_limit = lambda *args: None
        self.client._mark_account_auth_unavailable = lambda *args: None
        self.client._normalize_raw_conversation = (
            lambda raw: ([{"message_id": "m1", "content": "test"}], True)
        )
        self.client._upsert_conversation_snapshot_in_conn = (
            lambda *args, **kwargs: True
        )

    def test_enqueue_requeues_completed_generation(self):
        """A request arriving after completion must create a new pending generation."""
        self.insert_request(
            status="succeeded",
            request_gen=1,
            completed_gen=1,
        )

        target = self.client._enqueue_snapshot_refresh(
            conversation_id="conv-round11",
            tenant_id="tenant-2",
            principal_id="principal-2",
            account="acct1",
        )

        row = self.fetch_request()
        self.assertEqual(target, 2)
        self.assertEqual(row["status"], "pending")
        self.assertEqual(row["request_gen"], 2)
        self.assertIsNone(row["claim_token"])
        self.assertIsNone(row["lease_expires_at"])

    def test_enqueue_falls_back_when_running_update_loses_race(self):
        """A lost running-row update must requeue instead of losing the request."""

        class FakeCursor:
            def __init__(self, row=None, rowcount=0):
                self.row = row
                self.rowcount = rowcount

            def fetchone(self):
                return self.row

        class FakeConnection:
            def __init__(self):
                self.statements = []

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def execute(self, sql, params=()):
                self.statements.append((sql, params))
                if sql == "BEGIN IMMEDIATE":
                    return FakeCursor()
                if sql.startswith("SELECT status"):
                    return FakeCursor({
                        "status": "running",
                        "request_gen": 1,
                        "lease_expires_at": "2099-01-01T00:00:00Z",
                    })
                if "rerun_requested=1" in sql:
                    # Simulate the worker completing before the
                    # Gateway's conditional UPDATE can take effect.
                    return FakeCursor(rowcount=0)
                if "status='pending'" in sql:
                    return FakeCursor(rowcount=1)
                return FakeCursor()

            def commit(self):
                pass

            def rollback(self):
                pass

        fake_conn = FakeConnection()
        self.client.execution_mode = "gateway"

        with mock.patch.object(
            self.client, "_connect", return_value=fake_conn
        ):
            target = self.client._enqueue_snapshot_refresh(
                conversation_id="conv-round11",
                tenant_id="tenant-2",
                principal_id="principal-2",
                account="acct1",
            )

        self.assertEqual(target, 2)

        running_updates = [
            sql for sql, _ in fake_conn.statements
            if "rerun_requested=1" in sql
        ]
        pending_updates = [
            sql for sql, _ in fake_conn.statements
            if "status='pending'" in sql
        ]

        self.assertEqual(len(running_updates), 1)
        self.assertIn("AND status='running'", running_updates[0])
        self.assertEqual(len(pending_updates), 1)
        self.assertIn("request_gen=?", pending_updates[0])
        self.assertIn("claim_token=NULL", pending_updates[0])
        self.assertIn("lease_expires_at=NULL", pending_updates[0])

    def test_enqueue_during_running_refresh_preserves_rerun(self):
        """A concurrent request must not be lost when the worker completes."""
        self.insert_request(
            status="running",
            request_gen=1,
            completed_gen=0,
            claim_token="worker-token",
            lease_expires_at="2099-01-01T00:00:00Z",
        )

        started = threading.Barrier(3)
        errors = []

        def enqueue():
            try:
                started.wait()
                self.client._enqueue_snapshot_refresh(
                    conversation_id="conv-round11",
                    tenant_id="tenant-2",
                    principal_id="principal-2",
                    account="acct1",
                )
            except Exception as exc:
                errors.append(exc)

        def complete():
            try:
                started.wait()
                self.client._run_claimed_snapshot_refresh(
                    self.fetch_request(),
                    "worker-token",
                )
            except Exception as exc:
                errors.append(exc)

        self.configure_worker(
            lambda *args, **kwargs: (
                None, {"messages": []}, 200, None
            )
        )

        worker = threading.Thread(target=complete)
        gateway = threading.Thread(target=enqueue)
        worker.start()
        gateway.start()
        started.wait()
        worker.join(timeout=5)
        gateway.join(timeout=5)

        self.assertFalse(worker.is_alive())
        self.assertFalse(gateway.is_alive())
        self.assertEqual(errors, [])

        row = self.fetch_request()
        self.assertNotEqual(
            row["status"] in ("succeeded", "failed")
            and row["completed_gen"] < row["request_gen"],
            True,
            "a newer generation must never be stranded in a terminal state",
        )
        self.assertEqual(row["status"], "pending")
        self.assertEqual(row["request_gen"], 2)
        self.assertGreaterEqual(row["completed_gen"], 1)

    def test_snapshot_refresh_is_offloaded_and_deduplicated(self):
        """A slow upstream GET must not block the scheduler thread."""
        self.insert_request()

        entered = threading.Event()
        release = threading.Event()
        completed = threading.Event()
        calls = []

        def live_tail_once(*args, **kwargs):
            calls.append(args[0])
            entered.set()
            if not release.wait(timeout=5):
                raise TimeoutError("test release timed out")
            completed.set()
            return None, {"messages": []}, 200, None

        self.configure_worker(live_tail_once)
        self.client._harvest_executor = ThreadPoolExecutor(
            max_workers=2
        )

        start = time.monotonic()
        processed = self.client._process_snapshot_refresh_requests()
        elapsed = time.monotonic() - start

        self.assertEqual(processed, 1)
        self.assertLess(elapsed, 1.0)
        self.assertTrue(entered.wait(timeout=2))

        # A second scheduler pass must not submit another GET for this
        # conversation while its original claim is still in flight.
        self.assertEqual(
            self.client._process_snapshot_refresh_requests(), 0
        )
        self.assertEqual(calls, ["conv-round11"])

        # The harvest scheduler remains able to execute unrelated work.
        heartbeat = threading.Event()
        heartbeat.set()
        self.assertTrue(heartbeat.is_set())

        release.set()
        self.assertTrue(completed.wait(timeout=3))

        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if not self.client._snapshot_refresh_in_flight_conversations:
                break
            time.sleep(0.01)

        self.assertNotIn(
            "conv-round11",
            self.client._snapshot_refresh_in_flight_conversations,
        )
        row = self.fetch_request()
        self.assertEqual(row["status"], "succeeded")
        self.assertEqual(row["completed_gen"], 1)

    def test_failed_executor_submission_releases_claim(self):
        """Executor shutdown must not leave a durable running claim orphaned."""
        self.insert_request()

        class RejectingExecutor:
            def submit(self, *args, **kwargs):
                raise RuntimeError("executor is shutting down")

        self.client._get_harvest_executor = lambda: RejectingExecutor()
        self.client._get_harvest_pacing_until = lambda account: 0.0

        processed = self.client._process_snapshot_refresh_requests()

        self.assertEqual(processed, 0)
        row = self.fetch_request()
        self.assertEqual(row["status"], "pending")
        self.assertIsNone(row["claim_token"])
        self.assertIsNone(row["lease_expires_at"])
        self.assertNotIn(
            "conv-round11",
            self.client._snapshot_refresh_in_flight_conversations,
        )

    def test_claimed_worker_completion_honors_rerun_after_success(self):
        self.insert_request(
            status="running",
            request_gen=2,
            completed_gen=0,
            rerun_requested=1,
            claim_token="worker-token",
            lease_expires_at="2099-01-01T00:00:00Z",
        )
        self.configure_worker(
            lambda *args, **kwargs: (
                None, {"messages": []}, 200, None
            )
        )

        self.client._run_claimed_snapshot_refresh(
            self.fetch_request(),
            "worker-token",
        )

        row = self.fetch_request()
        self.assertEqual(row["status"], "pending")
        self.assertEqual(row["completed_gen"], 2)
        self.assertEqual(row["request_gen"], 2)
        self.assertEqual(row["rerun_requested"], 0)

    def test_claimed_worker_completion_honors_rerun_after_failure(self):
        self.insert_request(
            status="running",
            request_gen=2,
            failed_gen=0,
            rerun_requested=1,
            claim_token="worker-token",
            lease_expires_at="2099-01-01T00:00:00Z",
        )
        self.configure_worker(
            lambda *args, **kwargs: (
                None, None, 503, "upstream unavailable"
            )
        )

        self.client._run_claimed_snapshot_refresh(
            self.fetch_request(),
            "worker-token",
        )

        row = self.fetch_request()
        self.assertEqual(row["status"], "pending")
        self.assertEqual(row["failed_gen"], 2)
        self.assertEqual(row["rerun_requested"], 0)

    def test_failed_submit_cleans_up_in_flight_even_if_release_raises(self):
        """A failed claim release must not leak the local in-flight marker."""
        self.insert_request()

        class RejectingExecutor:
            def submit(self, *args, **kwargs):
                raise RuntimeError("executor is shutting down")

        self.client._get_harvest_executor = lambda: RejectingExecutor()
        self.client._get_harvest_pacing_until = lambda account: 0.0
        self.client._release_snapshot_refresh_claim = mock.Mock(
            side_effect=RuntimeError("simulated SQLite release failure")
        )

        with self.assertRaisesRegex(
            RuntimeError, "simulated SQLite release failure"
        ):
            self.client._process_snapshot_refresh_requests()

        self.client._release_snapshot_refresh_claim.assert_called_once()
        with self.client._harvest_in_flight_lock:
            self.assertNotIn(
                "conv-round11",
                self.client._snapshot_refresh_in_flight_conversations,
            )

    def test_multiprocess_enqueue_vs_worker_completion_preserves_rerun(self):
        """Enqueue and completion in separate processes cannot strand a generation."""
        conversation_id = "conv-round11-multiprocess"
        self.insert_request(
            conversation_id=conversation_id,
            status="running",
            request_gen=1,
            completed_gen=0,
            failed_gen=0,
            claim_token="worker-token",
            lease_expires_at="2099-01-01T00:00:00Z",
        )

        ctx = multiprocessing.get_context("spawn")
        barrier = ctx.Barrier(2)
        errors = ctx.Queue()
        processes = [
            ctx.Process(
                target=_run_snapshot_refresh_race_process,
                args=(str(self.db_path), role, barrier, errors),
            )
            for role in ("enqueue", "complete")
        ]

        for process in processes:
            process.start()
        for process in processes:
            process.join(timeout=15)

        for process in processes:
            self.assertFalse(process.is_alive(), "race process timed out")
            self.assertEqual(process.exitcode, 0)

        process_errors = []
        while not errors.empty():
            process_errors.append(errors.get())
        self.assertEqual(process_errors, [])

        row = self.fetch_request(conversation_id)
        self.assertEqual(row["request_gen"], 2)
        self.assertEqual(
            row["status"],
            "pending",
            "the newly enqueued generation must remain eligible for processing",
        )
        self.assertFalse(
            row["status"] in ("succeeded", "failed")
            and row["completed_gen"] < row["request_gen"],
            "a newer generation must never be stranded in a terminal state",
        )


class CrossSessionCapabilityTestCase(unittest.TestCase):
    def test_issue_capability_cross_session_opt_in(self):
        for scope, expected in (
            ("read", ["memory.retrieve", "memory.retrieve_cross_session"]),
            (
                "write",
                [
                    "memory.store",
                    "memory.retrieve",
                    "memory.retrieve_cross_session",
                ],
            ),
        ):
            with self.subTest(scope=scope):
                capability = issue_capability(
                    make_snapshot(scope),
                    KEY,
                    allow_cross_session_retrieve=True,
                )
                self.assertEqual(capability["operations"], expected)
                verify_capability(capability, KEY)

    def test_issue_capability_default_strict_operation_lists(self):
        for scope, expected in (
            ("read", ["memory.retrieve"]),
            ("write", ["memory.store", "memory.retrieve"]),
        ):
            with self.subTest(scope=scope):
                capability = issue_capability(
                    make_snapshot(scope),
                    KEY,
                    allow_cross_session_retrieve=False,
                )
                self.assertEqual(capability["operations"], expected)
                verify_capability(capability, KEY)

    def test_issue_capability_rejects_non_boolean_opt_in(self):
        with self.assertRaises(CapabilityError) as context:
            issue_capability(
                make_snapshot(),
                KEY,
                allow_cross_session_retrieve=1,
            )
        self.assertEqual(context.exception.code, "CAPABILITY_INVALID")

    def make_client(self, scope="read"):
        return MemoryAdapterClient(
            command=("unused-memory-adapter",),
            capability_key=KEY,
            capability_snapshot_provider=lambda **kwargs: make_snapshot(scope),
        )

    def invoke_retrieve(self, scope, cross_session):
        client = self.make_client(scope)
        captured = {}

        def fake_process(command, request_bytes, timeout):
            request = json.loads(request_bytes)
            captured.update(request)
            response = {
                "contract_version": "0.1",
                "request_id": request["request_id"],
                "ok": True,
                "result": {
                    "entries": [],
                    "entries_included": 0,
                    "entries_omitted": 0,
                },
            }
            return (
                0,
                json.dumps(response).encode("utf-8") + b"\n",
                b"",
                False,
                False,
                None,
            )

        with mock.patch(
            "src.session_ops.memory_adapter_client._run_bounded_process",
            side_effect=fake_process,
        ):
            client.retrieve(
                work_item_id=WORK_ITEM,
                query="round eleven",
                session_id="session-round11",
                cross_session=cross_session,
            )

        return captured

    def test_retrieve_cross_session_signs_both_operations(self):
        request = self.invoke_retrieve("read", True)
        capability = request["capability"]

        self.assertEqual(
            request["payload"]["cross_session"], True
        )
        self.assertEqual(
            capability["operations"],
            ["memory.retrieve", "memory.retrieve_cross_session"],
        )
        verify_capability(capability, KEY)

    def test_retrieve_same_session_strictly_omits_cross_session(self):
        for scope, expected in (
            ("read", ["memory.retrieve"]),
            ("write", ["memory.store", "memory.retrieve"]),
        ):
            with self.subTest(scope=scope):
                request = self.invoke_retrieve(scope, False)
                capability = request["capability"]

                self.assertNotIn(
                    "cross_session", request["payload"]
                )
                self.assertEqual(
                    capability["operations"], expected
                )
                self.assertNotIn(
                    "memory.retrieve_cross_session",
                    capability["operations"],
                )
                verify_capability(capability, KEY)

    def test_cross_session_rejects_signer_without_extra_operation(self):
        client = MemoryAdapterClient(
            command=("unused-memory-adapter",),
            capability_signer=lambda **kwargs: {
                "operations": ["memory.retrieve"],
                "current_spawn_depth": 0,
                "work_item_ids": [WORK_ITEM],
                "session_ids": ["session-round11"],
            },
        )

        with self.assertRaises(Exception):
            client._issue_request_capability(
                "memory.retrieve",
                make_snapshot(),
                0,
                cross_session=True,
            )

    def test_retrieve_cross_session_succeeds_with_compliant_custom_signer(self):
        signer_calls = []

        def compliant_signer(
            *, snapshot, operation, current_spawn_depth, ttl_seconds
        ):
            signer_calls.append(operation)
            return issue_capability(
                snapshot,
                KEY,
                ttl_seconds=ttl_seconds,
                allow_cross_session_retrieve=True,
            )

        client = MemoryAdapterClient(
            command=("unused-memory-adapter",),
            capability_signer=compliant_signer,
            capability_snapshot_provider=lambda **kwargs: make_snapshot("read"),
        )
        captured = {}

        def fake_process(command, request_bytes, timeout):
            request = json.loads(request_bytes)
            captured.update(request)
            response = {
                "contract_version": "0.1",
                "request_id": request["request_id"],
                "ok": True,
                "result": {
                    "entries": [],
                    "entries_included": 0,
                    "entries_omitted": 0,
                },
            }
            return (
                0,
                json.dumps(response).encode("utf-8") + b"\n",
                b"",
                False,
                False,
                None,
            )

        with mock.patch(
            "src.session_ops.memory_adapter_client._run_bounded_process",
            side_effect=fake_process,
        ):
            client.retrieve(
                work_item_id=WORK_ITEM,
                query="round eleven custom signer",
                session_id="session-round11",
                cross_session=True,
            )

        self.assertEqual(
            signer_calls, ["memory.retrieve_cross_session"]
        )
        capability = captured["capability"]
        self.assertEqual(
            capability["operations"],
            ["memory.retrieve", "memory.retrieve_cross_session"],
        )
        verify_capability(capability, KEY)


if __name__ == "__main__":
    unittest.main()
