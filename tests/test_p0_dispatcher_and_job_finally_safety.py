"""Regression tests for #498 P0-2 dispatcher fan-out & P0-4 job finally safety."""
from __future__ import annotations

import sqlite3
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from src.session_ops.direct_client_pkg.job_execution import JobExecutionMixin
from src.session_ops.mcp_event_dispatcher import MCPEventDispatcher


class _CountingExecutor(ThreadPoolExecutor):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.submit_count = 0

    def submit(self, fn, /, *args, **kwargs):
        self.submit_count += 1
        return super().submit(fn, *args, **kwargs)


class _DummyJobRunner(JobExecutionMixin):
    def __init__(
        self,
        *,
        job_id: str,
        prompt_path: Path,
        fail_notify: bool = False,
        fail_select: bool = False,
        fail_update: bool = False,
    ) -> None:
        self._job_id = job_id
        self._prompt_path = prompt_path
        self._fail_notify = fail_notify
        self._fail_select = fail_select
        self._fail_update = fail_update
        self._active_job_workers_lock = threading.Lock()
        self._active_job_workers: set[str] = set()
        self.waiters_notified = 0
        self.dispatcher_notified = 0
        self.cleanup_calls: list[str] = []
        self._db = sqlite3.connect(":memory:")
        self._db.row_factory = sqlite3.Row
        self._db.executescript(
            """
            CREATE TABLE chatgpt_jobs (
                job_id TEXT PRIMARY KEY,
                operation TEXT NOT NULL,
                prompt_path TEXT,
                active_attempt_id TEXT
            );
            CREATE TABLE chatgpt_work_item_submit_receipts (
                job_id TEXT PRIMARY KEY,
                state TEXT,
                submitted_at REAL,
                http_status INTEGER,
                user_message_id TEXT
            );
            CREATE TABLE chatgpt_session_create_receipts (
                job_id TEXT,
                attempt_id TEXT,
                state TEXT,
                submitted_at REAL,
                http_status INTEGER,
                user_message_id TEXT
            );
            """
        )
        self._db.execute(
            "INSERT INTO chatgpt_jobs(job_id, operation, prompt_path, active_attempt_id) VALUES(?,?,?,?)",
            (job_id, "session.send", str(prompt_path), None),
        )
        self._db.commit()

    def _claim_job(self, job_id):
        return {
            "job_id": job_id,
            "operation": "session.send",
            "requested_account": "acct1",
            "conversation_id": "conv-1",
            "payload_json": "{}",
            "active_attempt_id": None,
        }

    def _run_operation(self, row):
        return {"conversation_id": "conv-1", "account": "acct1"}

    def _complete_job(self, job_id, result, **kwargs):
        return None

    def _record_job_failure_with_busy_retry(self, *args, **kwargs):
        return None

    def _notify_events_dispatcher(self):
        self.dispatcher_notified += 1
        if self._fail_notify:
            raise sqlite3.OperationalError("database is locked during notify")

    def _notify_job_waiters(self):
        self.waiters_notified += 1

    def _cleanup_prompt_file(self, path):
        self.cleanup_calls.append(path)
        p = Path(path)
        if p.exists():
            p.unlink()
        return True

    def _connect(self):
        runner = self

        class _ConnCtx:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def execute(self, sql, params=()):
                sql_upper = sql.strip().upper()
                if runner._fail_select and sql_upper.startswith("SELECT"):
                    raise sqlite3.OperationalError("database is locked on SELECT")
                if runner._fail_update and sql_upper.startswith("UPDATE"):
                    raise sqlite3.OperationalError("database is locked on UPDATE")
                return runner._db.execute(sql, params)

        return _ConnCtx()


class P0DispatcherAndJobFinallyTests(unittest.TestCase):
    def test_idle_deliver_batch_probes_once_without_8way_fanout(self):
        class IdleStore:
            def __init__(self):
                self.calls = 0

            def deliver_pending(self, *, limit, authorize=None):
                self.calls += 1
                return 0

        store = IdleStore()
        dispatcher = MCPEventDispatcher(store, delivery_batch_size=32)
        stop_event = threading.Event()
        with _CountingExecutor(max_workers=dispatcher.GLOBAL_CONCURRENCY) as executor:
            delivered, had_error = dispatcher._deliver_batch(executor, stop_event)
            self.assertEqual(delivered, 0)
            self.assertFalse(had_error)
            self.assertEqual(store.calls, 1)
            self.assertEqual(executor.submit_count, 0)

    def test_probe_error_aborts_batch_without_fanout(self):
        class LockedStore:
            def __init__(self):
                self.calls = 0

            def deliver_pending(self, *, limit, authorize=None):
                self.calls += 1
                raise sqlite3.OperationalError("database is locked")

        store = LockedStore()
        dispatcher = MCPEventDispatcher(store, delivery_batch_size=32)
        stop_event = threading.Event()
        with _CountingExecutor(max_workers=dispatcher.GLOBAL_CONCURRENCY) as executor:
            delivered, had_error = dispatcher._deliver_batch(executor, stop_event)
            self.assertEqual(delivered, 0)
            self.assertTrue(had_error)
            self.assertEqual(store.calls, 1)
            self.assertEqual(executor.submit_count, 0)

    def test_backlog_deliver_batch_fans_out_and_drains_all(self):
        class BacklogStore:
            def __init__(self, total: int):
                self.remaining = total
                self.active = 0
                self.max_active = 0
                self.lock = threading.Lock()

            def deliver_pending(self, *, limit, authorize=None):
                with self.lock:
                    if self.remaining <= 0:
                        return 0
                    self.remaining -= 1
                    self.active += 1
                    self.max_active = max(self.max_active, self.active)
                time.sleep(0.01)
                with self.lock:
                    self.active -= 1
                return 1

        store = BacklogStore(total=15)
        dispatcher = MCPEventDispatcher(store, delivery_batch_size=32)
        stop_event = threading.Event()
        with _CountingExecutor(max_workers=dispatcher.GLOBAL_CONCURRENCY) as executor:
            delivered, had_error = dispatcher._deliver_batch(executor, stop_event)
            self.assertEqual(delivered, 15)
            self.assertFalse(had_error)
            self.assertEqual(store.remaining, 0)
            self.assertGreater(store.max_active, 1)
            self.assertLessEqual(store.max_active, dispatcher.GLOBAL_CONCURRENCY)
            self.assertGreater(executor.submit_count, 0)

    def test_job_finally_releases_slot_and_preserves_prompt_on_select_lock(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            prompt_file = Path(tmpdir) / "prompt-select.txt"
            prompt_file.write_text("secret recovery proof", encoding="utf-8")
            runner = _DummyJobRunner(
                job_id="job-select-lock",
                prompt_path=prompt_file,
                fail_select=True,
            )
            runner._execute_job("job-select-lock")
            self.assertEqual(runner._active_job_workers, set())
            self.assertEqual(runner.waiters_notified, 1)
            self.assertTrue(prompt_file.exists(), "prompt file must be preserved fail-closed when SELECT fails")
            self.assertEqual(runner.cleanup_calls, [])

    def test_job_finally_releases_slot_on_notify_and_update_errors(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            prompt_file = Path(tmpdir) / "prompt-update.txt"
            prompt_file.write_text("cleanable prompt", encoding="utf-8")
            runner = _DummyJobRunner(
                job_id="job-update-lock",
                prompt_path=prompt_file,
                fail_notify=True,
                fail_update=True,
            )
            runner._execute_job("job-update-lock")
            self.assertEqual(runner._active_job_workers, set())
            self.assertEqual(runner.waiters_notified, 1)
            self.assertEqual(runner.dispatcher_notified, 1)
            self.assertFalse(prompt_file.exists())


if __name__ == "__main__":
    unittest.main()
