from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient
from src.session_ops.event_reconciler import EventReconciler
from scripts import chatgpt_send as cli


class _Executor:
    def __init__(self):
        self.submitted = []

    def submit(self, fn, *args):
        self.submitted.append((fn, args))


class _Client:
    def __init__(self, database_path):
        self.database_path = database_path
        self._db_lock = threading.RLock()
        self._executor = _Executor()
        self._executed = []

    def _connect(self):
        conn = sqlite3.connect(self.database_path, timeout=5)
        conn.row_factory = sqlite3.Row
        return conn

    def _execute_job(self, job_id):
        self._executed.append(job_id)

    def _notify_job_waiters(self):
        return None


class TestEventReconciler(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.database_path = os.path.join(self.tempdir.name, "reconcile.sqlite3")
        self.client = _Client(self.database_path)
        self.connections = []
        self.threads = []
        conn = self.client._connect()
        self.connections.append(conn)
        conn.executescript(
            """
            CREATE TABLE chatgpt_jobs (
                job_id TEXT PRIMARY KEY,
                operation TEXT NOT NULL,
                status TEXT NOT NULL,
                outcome_unknown INTEGER NOT NULL,
                prompt_path TEXT,
                phase TEXT,
                started_at TEXT,
                completed_at TEXT,
                error_json TEXT,
                created_at TEXT NOT NULL,
                active_attempt_id TEXT
            );

            CREATE TABLE chatgpt_session_create_receipts (
                job_id TEXT NOT NULL,
                attempt_id TEXT NOT NULL,
                state TEXT NOT NULL,
                account TEXT,
                user_message_id TEXT,
                submitted_at TEXT,
                http_status INTEGER
            );

            CREATE TABLE chatgpt_work_item_attempts (
                attempt_id TEXT PRIMARY KEY,
                job_id TEXT NOT NULL
            );

            CREATE TABLE chatgpt_work_item_submit_receipts (
                job_id TEXT NOT NULL,
                attempt_id TEXT NOT NULL,
                state TEXT NOT NULL,
                account TEXT,
                user_message_id TEXT,
                submitted_at TEXT,
                http_status INTEGER,
                post_started_at TEXT
            );
            """
        )
        conn.commit()

    def tearDown(self):
        for thread in self.threads:
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive(), "test thread did not terminate")
        for conn in self.connections:
            try:
                conn.close()
            except Exception:
                pass
        self.tempdir.cleanup()

    @staticmethod
    def _utc_stamp(offset_seconds: float = 0.0) -> str:
        return (
            datetime.now(timezone.utc) + timedelta(seconds=offset_seconds)
        ).isoformat(timespec="seconds").replace("+00:00", "Z")

    def _insert_session_create(self, job_id, *, complete=True, created_at=None):
        stamp = created_at or self._utc_stamp(-60)
        conn = self.client._connect()
        try:
            conn.execute(
                """
                INSERT INTO chatgpt_jobs(
                    job_id, operation, status, outcome_unknown, prompt_path,
                    phase, created_at, active_attempt_id
                ) VALUES (?, 'session.create', 'failed', 1, '/private/prompt',
                          'completed', ?, ?)
                """,
                (job_id, stamp, "attempt-" + job_id),
            )
            conn.execute(
                """
                INSERT INTO chatgpt_session_create_receipts(
                    job_id, attempt_id, state, account, user_message_id,
                    submitted_at, http_status
                ) VALUES (?, ?, 'OUTCOME_UNKNOWN', ?, ?, ?, ?)
                """,
                (
                    job_id,
                    "attempt-" + job_id,
                    "acct1" if complete else None,
                    "message-" + job_id if complete else None,
                    stamp if complete else None,
                    200 if complete else None,
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def _insert_work_item(self, job_id, *, created_at=None):
        stamp = created_at or self._utc_stamp(-59)
        conn = self.client._connect()
        try:
            conn.execute(
                """
                INSERT INTO chatgpt_jobs(
                    job_id, operation, status, outcome_unknown, prompt_path,
                    phase, created_at
                ) VALUES (?, 'work_item.submit.v1', 'failed', 1, '/private/prompt',
                          'completed', ?)
                """,
                (job_id, stamp),
            )
            attempt_id = "attempt-" + job_id
            conn.execute(
                "INSERT INTO chatgpt_work_item_attempts(attempt_id, job_id) VALUES (?, ?)",
                (attempt_id, job_id),
            )
            conn.execute(
                """
                INSERT INTO chatgpt_work_item_submit_receipts(
                    job_id, attempt_id, state, account, user_message_id,
                    submitted_at, http_status, post_started_at
                ) VALUES (?, ?, 'OUTCOME_UNKNOWN', 'acct2', ?, ?, 200, ?)
                """,
                (
                    job_id,
                    attempt_id,
                    "message-" + job_id,
                    stamp,
                    stamp,
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def test_requeues_only_fully_checkpointed_unknown_receipts(self):
        self._insert_session_create("create-good")
        self._insert_session_create("create-incomplete", complete=False)
        self._insert_work_item("work-good")

        reconciler = EventReconciler(self.client)
        self.assertEqual(reconciler.reconcile_pending(), 2)
        self.assertEqual(reconciler.reconcile_pending(), 0)

        conn = self.client._connect()
        try:
            states = {
                row["job_id"]: (row["status"], row["outcome_unknown"])
                for row in conn.execute(
                    "SELECT job_id, status, outcome_unknown FROM chatgpt_jobs"
                )
            }
        finally:
            conn.close()

        self.assertEqual(states["create-good"], ("queued", 0))
        self.assertEqual(states["work-good"], ("queued", 0))
        self.assertEqual(states["create-incomplete"], ("failed", 1))
        self.assertEqual(len(self.client._executor.submitted), 2)

    def test_terminal_or_non_unknown_receipt_is_not_requeued(self):
        self._insert_session_create("create-terminal")
        conn = self.client._connect()
        try:
            conn.execute(
                "UPDATE chatgpt_session_create_receipts SET state='FINALIZED' "
                "WHERE job_id='create-terminal'"
            )
            conn.commit()
        finally:
            conn.close()

        self.assertEqual(EventReconciler(self.client).reconcile_pending(), 0)
        self.assertEqual(self.client._executor.submitted, [])

    def test_stale_zombie_jobs_beyond_max_age_are_not_requeued(self):
        stale_stamp = self._utc_stamp(-3 * 3600)
        fresh_stamp = self._utc_stamp(-300)
        self._insert_session_create("zombie-create", created_at=stale_stamp)
        self._insert_work_item("zombie-work", created_at=stale_stamp)
        self._insert_session_create("fresh-create", created_at=fresh_stamp)

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SO_MCP_RECONCILE_MAX_AGE_SECONDS", None)
            reconciler = EventReconciler(self.client)
            self.assertEqual(reconciler.reconcile_pending(), 1)
            self.assertEqual(reconciler.reconcile_pending(), 0)

        conn = self.client._connect()
        try:
            states = {
                row["job_id"]: (row["status"], row["outcome_unknown"])
                for row in conn.execute(
                    "SELECT job_id, status, outcome_unknown FROM chatgpt_jobs"
                )
            }
        finally:
            conn.close()

        self.assertEqual(states["fresh-create"], ("queued", 0))
        self.assertEqual(states["zombie-create"], ("failed", 1))
        self.assertEqual(states["zombie-work"], ("failed", 1))
        self.assertEqual(len(self.client._executor.submitted), 1)

        # Setting SO_MCP_RECONCILE_MAX_AGE_SECONDS=0 disables the age cap.
        with patch.dict(os.environ, {"SO_MCP_RECONCILE_MAX_AGE_SECONDS": "0"}):
            self.assertEqual(EventReconciler(self.client).reconcile_pending(), 2)
        self.assertEqual(len(self.client._executor.submitted), 3)

    def test_same_account_work_item_gets_are_serialized_by_production_helper(self):
        entered = threading.Event()
        release = threading.Event()
        second_entered = threading.Event()
        errors = []

        # The production account lock is now a cross-process file lock keyed off
        # ROTATION_FILE; point it at the test tempdir so no repo state is touched.
        original_rotation_file = cli.ROTATION_FILE
        cli.ROTATION_FILE = os.path.normcase(
            os.path.abspath(os.path.join(self.tempdir.name, "account-rotation.json"))
        )
        self.addCleanup(lambda: setattr(cli, "ROTATION_FILE", original_rotation_file))

        class FakeCLI:
            account_submit_lock = staticmethod(cli.account_submit_lock)
            account_submit_lock_path = staticmethod(cli.account_submit_lock_path)

            def reconcile_work_item_submit(self, *args):
                if threading.current_thread().name == "reconcile-first":
                    entered.set()
                    if not release.wait(5):
                        raise TimeoutError("first GET was not released")
                else:
                    second_entered.set()
                return {"ok": True}

        client = ChatGPTDirectClient.__new__(ChatGPTDirectClient)
        client._locks_guard = threading.Lock()
        client._account_submit_locks = {}
        client._cli = FakeCLI()
        client._validate_create_account = lambda _account: None

        api = object()
        context = {
            "account": "acct1",
            "attempt_id": "attempt-1",
            "work_item_id": "work-1",
            "conversation_id": "conv-1",
            "session_link_id": "link-1",
            "_prompt_text": "prompt",
            "user_message_id": "message-1",
            "http_status": 200,
        }
        row = {"prompt_path": "/prompt"}

        def invoke():
            try:
                client._reconcile_work_item_submit_get(api, context, row)
            except Exception as exc:
                errors.append(exc)

        first = threading.Thread(target=invoke, name="reconcile-first")
        second = threading.Thread(target=invoke, name="reconcile-second")
        self.threads.extend((first, second))
        first.start()
        self.assertTrue(entered.wait(2), "first GET did not enter")
        second.start()
        try:
            self.assertFalse(
                second_entered.wait(0.15),
                "second same-account GET entered before first GET released the account lock",
            )
        finally:
            release.set()

        first.join(timeout=5)
        second.join(timeout=5)
        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(errors, [])
        self.assertTrue(second_entered.is_set())


if __name__ == "__main__":
    unittest.main()
