"""Tests for transactional WorkItem event consumption and dispatcher wiring."""

import json
import shutil
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

from src.session_ops.mcp_events import MCPEventsStore
from src.session_ops.mcp_event_dispatcher import MCPEventDispatcher
from scripts.run_mcp_server import _rollback_event_consumer_prompt_paths


class FakeBridge:
    def __init__(self):
        self.enqueue_calls = 0
        self.fail_first = False
        self.created_paths = []
        self.committed = []
        self.rolled_back = []

    def enqueue_locked(self, conn, *, created_prompt_paths, **kwargs):
        self.enqueue_calls += 1
        if self.fail_first:
            self.fail_first = False
            raise sqlite3.OperationalError("database is locked")
        return {"job_id": "job-" + str(self.enqueue_calls)}

    def on_commit(self, job_ids):
        self.committed.append(list(job_ids))

    def on_rollback(self, prompt_paths):
        self.rolled_back.append(list(prompt_paths))
        for path in prompt_paths:
            Path(path).unlink(missing_ok=True)


class ConsumerStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.database = str(Path(self.tmpdir) / "events.sqlite3")
        self.now = [100.0]
        self.store = MCPEventsStore(
            self.database, encryption_key=b"a" * 32, clock=lambda: self.now[0]
        )
        self.bridge = FakeBridge()
        self.store.set_enqueue_bridge(self.bridge)
        conn = self.store._connect()
        try:
            conn.executescript(
                """
                CREATE TABLE work_items (
                    work_item_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL DEFAULT 'completed'
                );
                CREATE TABLE work_item_owners (
                    work_item_id TEXT NOT NULL,
                    tenant_id TEXT NOT NULL,
                    owner_principal_id TEXT NOT NULL
                );
                CREATE TABLE session_links (
                    work_item_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    unlinked_at REAL
                );
                CREATE TABLE chatgpt_session_owners (
                    conversation_id TEXT NOT NULL,
                    tenant_id TEXT NOT NULL,
                    principal_id TEXT NOT NULL
                );
                """
            )
            conn.execute(
                "INSERT INTO work_items(work_item_id) VALUES ('wi-1')"
            )
            conn.execute(
                "INSERT INTO work_item_owners VALUES ('wi-1','tenant-1','principal-1')"
            )
            conn.execute(
                "INSERT INTO session_links VALUES ('wi-1','session-1',NULL)"
            )
            conn.execute(
                "INSERT INTO chatgpt_session_owners VALUES ('session-1','tenant-1','principal-1')"
            )
            conn.execute(
                """
                INSERT INTO event_outbox(
                    event_id,event_key,tenant_id,principal_id,name,data_json,created_at
                ) VALUES (?,?,?,?,?,?,?)
                """,
                (
                    "event-1", "test:event-1", "tenant-1", "principal-1",
                    "chatgpt.work_item.completed",
                    json.dumps({"work_item_id": "wi-1"}), 1,
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_same_batch_twice_enqueues_once(self):
        first = self.store.consume_pending()
        second = self.store.consume_pending()

        self.assertEqual(first, 1)
        self.assertEqual(second, 0)
        self.assertEqual(self.bridge.enqueue_calls, 1)
        self.assertEqual(self.bridge.committed, [["job-1"]])

    def test_retryable_receipt_is_selected_again(self):
        self.bridge.fail_first = True

        first = self.store.consume_pending()
        receipt = self.store._connect()
        try:
            row = receipt.execute("SELECT attempt_count,next_attempt_at FROM so_event_consumer_receipts").fetchone()
        finally:
            receipt.close()
        second_before_due = self.store.consume_pending()
        self.now[0] = row["next_attempt_at"] + 0.01
        second = self.store.consume_pending()

        self.assertEqual(first, 0)
        self.assertEqual(second_before_due, 0)
        self.assertEqual(second, 1)
        self.assertEqual(row["attempt_count"], 1)
        self.assertEqual(self.bridge.enqueue_calls, 2)
        self.assertEqual(self.bridge.committed[-1], ["job-2"])

    def test_event_consumer_rollback_does_not_delete_referenced_prompt(self):
        database = str(Path(self.tmpdir) / "jobs.sqlite3")
        conn = sqlite3.connect(database)
        conn.execute("CREATE TABLE chatgpt_jobs(job_id TEXT PRIMARY KEY,prompt_path TEXT)")
        prompt = Path(self.tmpdir) / "referenced-prompt.txt"
        orphan = Path(self.tmpdir) / "unreferenced-prompt.txt"
        prompt.write_text("retained", encoding="utf-8")
        orphan.write_text("remove", encoding="utf-8")
        conn.execute("INSERT INTO chatgpt_jobs VALUES('job-retained',?)", (str(prompt),))
        conn.commit()
        conn.close()

        class PromptClient:
            def __init__(self):
                self._db_lock = threading.RLock()
            def _connect(self):
                connection = sqlite3.connect(database)
                connection.row_factory = sqlite3.Row
                return connection
            @staticmethod
            def _cleanup_prompt_file(path):
                Path(path).unlink(missing_ok=True)
                return True

        _rollback_event_consumer_prompt_paths(PromptClient(), [str(prompt), str(orphan)])
        self.assertTrue(prompt.is_file())
        self.assertEqual(prompt.read_text(encoding="utf-8"), "retained")
        self.assertFalse(orphan.exists())

    def test_rollback_invokes_cleanup_bridge(self):
        class RollbackBridge(FakeBridge):
            def enqueue_locked(inner_self, conn, *, created_prompt_paths, **kwargs):
                path = str(Path(self.tmpdir) / "temporary-prompt.txt")
                Path(path).write_text("temporary", encoding="utf-8")
                created_prompt_paths.append(path)
                raise KeyboardInterrupt("force transaction rollback")

        bridge = RollbackBridge()
        self.store.set_enqueue_bridge(bridge)

        with self.assertRaises(KeyboardInterrupt):
            self.store.consume_pending()

        self.assertEqual(len(bridge.rolled_back), 1)
        self.assertFalse(Path(bridge.rolled_back[0][0]).exists())


class FakeDeliveryStore:
    def __init__(self):
        self.delivery_calls = 0

    def cleanup_expired(self):
        return {}

    def deliver_pending(self, *, limit, authorize):
        self.delivery_calls += 1
        return 0


class DispatcherConsumerTests(unittest.TestCase):
    def _run_one_loop(self, dispatcher, consumer=None):
        stop_event = threading.Event()
        original_record_loop = dispatcher._record_loop

        def stop_after_loop(delivered, had_error, consumed=0, reconciled=0):
            original_record_loop(delivered, had_error, consumed, reconciled)
            stop_event.set()

        dispatcher._record_loop = stop_after_loop
        dispatcher._run(stop_event)

    def test_consumer_failure_does_not_block_webhook_delivery(self):
        store = FakeDeliveryStore()
        calls = []

        def failing_consumer():
            calls.append("consumer")
            raise RuntimeError("consumer failure")

        dispatcher = MCPEventDispatcher(
            store, consumer=failing_consumer, cleanup_interval_seconds=3600
        )
        self._run_one_loop(dispatcher)

        self.assertEqual(store.delivery_calls, dispatcher.GLOBAL_CONCURRENCY)
        self.assertEqual(calls, ["consumer"])
        self.assertEqual(dispatcher.health_snapshot()["consecutive_errors"], 1)

    def test_none_consumer_preserves_dispatcher_behavior(self):
        store = FakeDeliveryStore()
        dispatcher = MCPEventDispatcher(
            store, consumer=None, cleanup_interval_seconds=3600
        )
        self._run_one_loop(dispatcher)

        self.assertEqual(store.delivery_calls, dispatcher.GLOBAL_CONCURRENCY)
        self.assertEqual(dispatcher.health_snapshot()["consumed_count"], 0)


if __name__ == "__main__":
    unittest.main()
