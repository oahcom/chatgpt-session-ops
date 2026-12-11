import json
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from unittest.mock import Mock, create_autospec, patch

import scripts.chatgpt_send as chatgpt_send
from src.session_ops.chatgpt_direct_client import (
    CHATGPT_CREATE_RECONCILE_TRANSIENT_MAX_ATTEMPTS,
    SessionOpsError,
)
from src.session_ops.reconciliation import AccountReconcileLease
from tests.test_so_mcp_p2_speed import ClientTestCase


class AuthUnavailableAndTransientRetryTests(ClientTestCase):
    def setUp(self):
        super().setUp()
        self.client = self.make_client(enable_async_harvest=True)

    def _now_iso(self):
        return (
            datetime.now(timezone.utc)
            .isoformat(timespec="seconds")
            .replace("+00:00", "Z")
        )

    def _create_job(self, harvest_attempts=0):
        with (
            patch.object(self.client._executor, "submit"),
            patch.object(
                self.client,
                "_validate_create_account",
                return_value=("acct1",),
            ),
        ):
            admitted = self.client.enqueue(
                principal_id="p1",
                tenant_id="t1",
                operation="session.create",
                arguments={"account": "acct1", "prompt": "durable prompt"},
                idempotency_key="k-" + uuid.uuid4().hex,
            )
        job_id = admitted["job_id"]
        now_iso = self._now_iso()
        with self.client._connect() as conn:
            job = conn.execute(
                "SELECT active_attempt_id FROM chatgpt_jobs WHERE job_id=?",
                (job_id,),
            ).fetchone()
            attempt_id = job["active_attempt_id"]
            conn.execute(
                """UPDATE chatgpt_jobs
                   SET status='running', phase='harvesting',
                       resolved_account='acct1', prompt_path='/tmp/p.txt',
                       harvest_attempts=?, submitted_at=?,
                       harvest_after='2999-01-01T00:00:00Z'
                   WHERE job_id=?""",
                (harvest_attempts, now_iso, job_id),
            )
            conn.execute(
                """UPDATE chatgpt_session_create_receipts
                   SET state='POST_STARTED', account='acct1',
                       user_message_id=?
                   WHERE attempt_id=?""",
                ("user-" + uuid.uuid4().hex, attempt_id),
            )
            conn.execute(
                """UPDATE chatgpt_session_create_receipts
                   SET state='SUBMITTED', submitted_at=?, http_status=200
                   WHERE attempt_id=?""",
                (now_iso, attempt_id),
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM chatgpt_jobs WHERE job_id=?", (job_id,)
            ).fetchone()
        return job_id, row

    def _mock_reconcile(self, status):
        return create_autospec(
            chatgpt_send.reconcile_session_create,
            side_effect=chatgpt_send.WorkItemSubmitEvidenceError(
                "OUTCOME_UNKNOWN", "test", False, status=status
            ),
        )

    def _run_reconcile(self, row, reconcile, lease=None):
        with (
            patch.object(self.client._cli, "ChatGPTAPI", return_value=Mock()),
            patch.object(self.client._cli, "load_prompt_text", return_value="prompt"),
            patch.object(self.client._cli, "reconcile_session_create", reconcile),
        ):
            return self.client._reconcile_session_create(
                row, reconcile_lease=lease
            )

    def test_mark_account_auth_unavailable_excludes_from_active_pool_and_preserves_operator_disabled(self):
        with patch.object(
            self.client._cli,
            "discover_configured_accounts",
            return_value=["acct1"],
        ):
            self.assertIn("acct1", self.client._active_accounts())
            with self.assertLogs(
                "src.session_ops.chatgpt_direct_client", level="WARNING"
            ) as logs:
                self.assertTrue(
                    self.client._mark_account_auth_unavailable("acct1", "401")
                )
                self.assertTrue(
                    any(
                        "chatgpt_account_marked_auth_unavailable" in line
                        for line in logs.output
                    )
                )
            self.assertEqual(
                self.client._account_health("acct1")[0], "auth_unavailable"
            )
            self.assertNotIn("acct1", self.client._active_accounts())

        with self.client._connect() as conn:
            conn.execute(
                """INSERT INTO chatgpt_account_health(account,state,reason,updated_at)
                   VALUES('acct1','operator_disabled','manual','2026-12-01T12:00:00Z')
                   ON CONFLICT(account) DO UPDATE SET
                       state='operator_disabled', reason='manual'"""
            )
            conn.commit()
        self.assertTrue(
            self.client._mark_account_auth_unavailable("acct1", "later 401")
        )
        self.assertEqual(
            self.client._account_health("acct1"), ("operator_disabled", "manual")
        )
        self.assertFalse(
            self.client._mark_account_auth_unavailable("../acct1", "invalid")
        )

    def test_reconcile_session_create_401_marks_account_auth_unavailable(self):
        _job_id, row = self._create_job()
        with patch.object(
            self.client._cli,
            "discover_configured_accounts",
            return_value=["acct1"],
        ):
            self.assertIn("acct1", self.client._active_accounts())
            with self.assertRaises(SessionOpsError) as raised:
                self._run_reconcile(row, self._mock_reconcile(401))
            self.assertEqual(raised.exception.code, "OUTCOME_UNKNOWN")
            self.assertEqual(raised.exception.status, 401)
            self.assertFalse(raised.exception.retryable)
            self.assertEqual(
                self.client._account_health("acct1")[0], "auth_unavailable"
            )
            self.assertNotIn("acct1", self.client._active_accounts())

    def test_harvest_one_401_marks_account_auth_unavailable_and_fails_job_unauthenticated(self):
        conv_id = str(uuid.uuid4())
        self.client._store_owner(conv_id, "t1", "p1", "acct1")
        with (
            patch.object(self.client._executor, "submit"),
            patch.object(
                self.client._cli,
                "discover_configured_accounts",
                return_value=["acct1"],
            ),
        ):
            admitted = self.client.enqueue(
                principal_id="p1",
                tenant_id="t1",
                operation="session.send",
                arguments={
                    "account": "acct1",
                    "prompt": "durable prompt",
                    "conversation_id": conv_id,
                },
                idempotency_key="k-" + uuid.uuid4().hex,
            )
        job_id = admitted["job_id"]
        now_iso = self._now_iso()
        with self.client._connect() as conn:
            conn.execute(
                """UPDATE chatgpt_jobs
                   SET status='running', phase='harvesting',
                       resolved_account='acct1', conversation_id=?,
                       submitted_at=?, harvest_attempts=0,
                       harvest_after='2999-01-01T00:00:00Z'
                   WHERE job_id=?""",
                (conv_id, now_iso, job_id),
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM chatgpt_jobs WHERE job_id=?", (job_id,)
            ).fetchone()

        api = Mock()
        api.live_tail_once.return_value = (None, None, 401, "unauthorized")
        with patch.object(
            self.client._cli,
            "discover_configured_accounts",
            return_value=["acct1"],
        ):
            self.assertIn("acct1", self.client._active_accounts())
            with patch.object(self.client._cli, "ChatGPTAPI", return_value=api):
                self.client._harvest_one(row)

            self.assertEqual(
                self.client._account_health("acct1")[0], "auth_unavailable"
            )
            self.assertNotIn("acct1", self.client._active_accounts())

        with self.client._connect() as conn:
            failed = conn.execute(
                "SELECT status,error_json FROM chatgpt_jobs WHERE job_id=?",
                (job_id,),
            ).fetchone()
        self.assertEqual(failed["status"], "failed")
        error = json.loads(failed["error_json"])
        self.assertEqual(error["code"], "UNAUTHENTICATED")
        self.assertFalse(error["retryable"])

    def test_reconcile_session_create_status0_defers_bounded_and_exhausts(self):
        job_id, row = self._create_job(harvest_attempts=0)
        result = self._run_reconcile(row, self._mock_reconcile(0))
        self.assertTrue(result["_harvest_pending"])
        self.assertTrue(result["_transient_retry"])

        with patch.object(
            self.client,
            "_reconcile_session_create",
            return_value={
                "_harvest_pending": True,
                "_transient_retry": True,
                "conversation_id": row["conversation_id"],
                "account": "acct1",
            },
        ):
            self.client._harvest_session_create_one(
                row, attempts=1, elapsed_seconds=5.0
            )
        with self.client._connect() as conn:
            updated = conn.execute(
                "SELECT harvest_attempts,harvest_after FROM chatgpt_jobs WHERE job_id=?",
                (job_id,),
            ).fetchone()
        self.assertEqual(updated["harvest_attempts"], 1)
        self.assertTrue(updated["harvest_after"])

        with self.client._connect() as conn:
            conn.execute(
                "UPDATE chatgpt_jobs SET harvest_attempts=? WHERE job_id=?",
                (CHATGPT_CREATE_RECONCILE_TRANSIENT_MAX_ATTEMPTS, job_id),
            )
            conn.commit()
            exhausted_row = conn.execute(
                "SELECT * FROM chatgpt_jobs WHERE job_id=?", (job_id,)
            ).fetchone()
        with self.assertRaises(SessionOpsError) as raised:
            self._run_reconcile(exhausted_row, self._mock_reconcile(0))
        self.assertEqual(raised.exception.code, "OUTCOME_UNKNOWN")
        self.assertEqual(raised.exception.status, 0)
        self.assertFalse(raised.exception.retryable)

    def test_reconcile_session_create_status0_with_lease_raises_for_worker_reschedule(self):
        _job_id, row = self._create_job()
        lease = Mock(spec=AccountReconcileLease)
        with self.assertRaises(SessionOpsError) as raised:
            self._run_reconcile(row, self._mock_reconcile(0), lease=lease)
        self.assertEqual(raised.exception.code, "OUTCOME_UNKNOWN")
        self.assertEqual(raised.exception.status, 0)

    def test_reconcile_session_create_404_fails_closed_without_transient_retry(self):
        _job_id, row = self._create_job()
        with self.assertRaises(SessionOpsError) as raised:
            self._run_reconcile(row, self._mock_reconcile(404))
        self.assertEqual(raised.exception.code, "OUTCOME_UNKNOWN")
        self.assertEqual(raised.exception.status, 404)
        self.assertFalse(raised.exception.retryable)

    def test_reconcile_session_create_status0_uses_authoritative_db_attempts_over_stale_row(self):
        job_id, row = self._create_job(harvest_attempts=0)
        stale_row = dict(row)
        self.assertEqual(stale_row["harvest_attempts"], 0)

        with self.client._connect() as conn:
            conn.execute(
                "UPDATE chatgpt_jobs SET harvest_attempts=? WHERE job_id=?",
                (CHATGPT_CREATE_RECONCILE_TRANSIENT_MAX_ATTEMPTS, job_id),
            )
            conn.commit()

        with self.assertRaises(SessionOpsError) as raised:
            self._run_reconcile(stale_row, self._mock_reconcile(0))

        self.assertEqual(raised.exception.code, "OUTCOME_UNKNOWN")
        self.assertEqual(raised.exception.status, 0)
        self.assertFalse(raised.exception.retryable)

    def test_harvest_session_create_one_atomic_cap_fails_closed_when_db_already_at_max(self):
        job_id, row = self._create_job(harvest_attempts=0)
        with self.client._connect() as conn:
            conn.execute(
                "UPDATE chatgpt_jobs SET harvest_attempts=? WHERE job_id=?",
                (CHATGPT_CREATE_RECONCILE_TRANSIENT_MAX_ATTEMPTS, job_id),
            )
            conn.commit()

        with patch.object(
            self.client,
            "_reconcile_session_create",
            return_value={
                "_harvest_pending": True,
                "_transient_retry": True,
                "conversation_id": row["conversation_id"],
                "account": "acct1",
            },
        ):
            self.client._harvest_session_create_one(
                row,
                attempts=CHATGPT_CREATE_RECONCILE_TRANSIENT_MAX_ATTEMPTS,
                elapsed_seconds=5.0,
            )

        with self.client._connect() as conn:
            failed = conn.execute(
                """SELECT status,error_json,outcome_unknown,harvest_attempts
                   FROM chatgpt_jobs WHERE job_id=?""",
                (job_id,),
            ).fetchone()

        self.assertEqual(
            failed["harvest_attempts"],
            CHATGPT_CREATE_RECONCILE_TRANSIENT_MAX_ATTEMPTS,
        )
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["outcome_unknown"], 1)
        error = json.loads(failed["error_json"])
        self.assertEqual(error["code"], "OUTCOME_UNKNOWN")
        self.assertFalse(error["retryable"])

    def test_harvest_one_401_notification_error_preserves_terminal_failure(self):
        conv_id = str(uuid.uuid4())
        self.client._store_owner(conv_id, "t1", "p1", "acct1")
        with (
            patch.object(self.client._executor, "submit"),
            patch.object(
                self.client._cli,
                "discover_configured_accounts",
                return_value=["acct1"],
            ),
        ):
            admitted = self.client.enqueue(
                principal_id="p1",
                tenant_id="t1",
                operation="session.send",
                arguments={
                    "account": "acct1",
                    "prompt": "durable prompt",
                    "conversation_id": conv_id,
                },
                idempotency_key="k-" + uuid.uuid4().hex,
            )
        job_id = admitted["job_id"]
        now_iso = self._now_iso()
        with self.client._connect() as conn:
            conn.execute(
                """UPDATE chatgpt_jobs
                   SET status='running', phase='harvesting',
                       resolved_account='acct1', conversation_id=?,
                       submitted_at=?, harvest_attempts=0,
                       harvest_after='2999-01-01T00:00:00Z'
                   WHERE job_id=?""",
                (conv_id, now_iso, job_id),
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM chatgpt_jobs WHERE job_id=?",
                (job_id,),
            ).fetchone()

        api = Mock()
        api.live_tail_once.return_value = (None, None, 401, "unauthorized")
        with (
            patch.object(self.client._cli, "ChatGPTAPI", return_value=api),
            patch.object(
                self.client,
                "_notify_events_dispatcher",
                side_effect=RuntimeError("boom"),
            ),
        ):
            self.client._harvest_one(row)

        self.assertEqual(
            self.client._account_health("acct1")[0],
            "auth_unavailable",
        )
        with self.client._connect() as conn:
            failed = conn.execute(
                "SELECT status,error_json FROM chatgpt_jobs WHERE job_id=?",
                (job_id,),
            ).fetchone()

        self.assertEqual(failed["status"], "failed")
        error = json.loads(failed["error_json"])
        self.assertEqual(error["code"], "UNAUTHENTICATED")
        self.assertFalse(error["retryable"])

    def test_mark_account_auth_unavailable_db_failure_fails_closed(self):
        with patch.object(
            self.client,
            "_connect",
            side_effect=RuntimeError("db down"),
        ):
            self.assertFalse(
                self.client._mark_account_auth_unavailable("acct1", "401")
            )

        self.assertTrue(self.client._quarantine_storage_failed)
        self.assertIn("acct1", self.client._emergency_unavailable_accounts)
        with self.assertRaises(SessionOpsError) as raised:
            self.client._active_accounts()

        self.assertEqual(raised.exception.code, "DEPENDENCY_UNAVAILABLE")

    def test_mark_account_auth_unavailable_retries_transient_sqlite_lock_without_fatal_marker(self):
        real_connect = self.client._connect
        attempts = {"writes": 0}

        class _FlakyLockConn:
            def __init__(self, inner):
                self._inner = inner

            def __enter__(self):
                self._inner.__enter__()
                return self

            def __exit__(self, exc_type, exc, tb):
                return self._inner.__exit__(exc_type, exc, tb)

            def execute(self, sql, params=()):
                if "INSERT INTO chatgpt_account_health" in sql:
                    attempts["writes"] += 1
                    if attempts["writes"] <= 2:
                        raise sqlite3.OperationalError("database is locked")
                return self._inner.execute(sql, params)

        with (
            patch.object(
                self.client,
                "_connect",
                side_effect=lambda: _FlakyLockConn(real_connect()),
            ),
            patch("src.session_ops.direct_client_pkg.database_schema.time.sleep") as mock_sleep,
        ):
            result = self.client._mark_account_auth_unavailable("acct1", "401 transient lock")

        self.assertTrue(result)
        self.assertEqual(attempts["writes"], 3)
        self.assertGreaterEqual(mock_sleep.call_count, 2)
        self.assertFalse(self.client._quarantine_storage_failed)
        self.assertFalse(self.client._quarantine_fatal_path.exists())
        with real_connect() as conn:
            row = conn.execute(
                "SELECT state, reason FROM chatgpt_account_health WHERE account = ?",
                ("acct1",),
            ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["state"], "auth_unavailable")
        self.assertEqual(row["reason"], "401 transient lock")

    def test_mark_account_auth_unavailable_lock_exhausted_skips_fatal_when_already_persisted(self):
        self.assertTrue(self.client._mark_account_auth_unavailable("acct1", "initial 401"))
        self.assertFalse(self.client._quarantine_storage_failed)
        self.assertFalse(self.client._quarantine_fatal_path.exists())

        real_connect = self.client._connect
        attempts = {"writes": 0, "reads": 0}

        class _AlwaysWriteLockedConn:
            def __init__(self, inner):
                self._inner = inner

            def __enter__(self):
                self._inner.__enter__()
                return self

            def __exit__(self, exc_type, exc, tb):
                return self._inner.__exit__(exc_type, exc, tb)

            def execute(self, sql, params=()):
                if "INSERT INTO chatgpt_account_health" in sql:
                    attempts["writes"] += 1
                    raise sqlite3.OperationalError("database is locked")
                if "SELECT state FROM chatgpt_account_health" in sql:
                    attempts["reads"] += 1
                return self._inner.execute(sql, params)

        with (
            patch.object(
                self.client,
                "_connect",
                side_effect=lambda: _AlwaysWriteLockedConn(real_connect()),
            ),
            patch("src.session_ops.direct_client_pkg.database_schema.time.sleep"),
        ):
            result = self.client._mark_account_auth_unavailable("acct1", "repeat 401")

        self.assertTrue(result)
        self.assertGreater(attempts["writes"], 1)
        self.assertGreaterEqual(attempts["reads"], 1)
        self.assertFalse(self.client._quarantine_storage_failed)
        self.assertFalse(self.client._quarantine_fatal_path.exists())

    def test_mark_account_auth_unavailable_unrecoverable_failure_still_fails_closed(self):
        real_connect = self.client._connect
        attempts = {"writes": 0}

        class _AlwaysWriteLockedConn:
            def __init__(self, inner):
                self._inner = inner

            def __enter__(self):
                self._inner.__enter__()
                return self

            def __exit__(self, exc_type, exc, tb):
                return self._inner.__exit__(exc_type, exc, tb)

            def execute(self, sql, params=()):
                if "INSERT INTO chatgpt_account_health" in sql:
                    attempts["writes"] += 1
                    raise sqlite3.OperationalError("database is locked")
                return self._inner.execute(sql, params)

        with (
            patch.object(
                self.client,
                "_connect",
                side_effect=lambda: _AlwaysWriteLockedConn(real_connect()),
            ),
            patch("src.session_ops.direct_client_pkg.database_schema.time.sleep"),
        ):
            result = self.client._mark_account_auth_unavailable("acct1", "unpersisted 401")

        self.assertFalse(result)
        self.assertGreater(attempts["writes"], 1)
        self.assertTrue(self.client._quarantine_storage_failed)
        self.assertIn("acct1", self.client._emergency_unavailable_accounts)
        self.assertTrue(self.client._quarantine_fatal_path.is_file())

    def test_mark_account_auth_unavailable_real_wal_transient_write_lock_succeeds_bounded(self):
        with self.client._connect() as conn:
            journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        self.assertEqual(str(journal_mode).lower(), "wal")

        lock_acquired = threading.Event()
        locker_errors = []

        def _hold_write_lock():
            locker = sqlite3.connect(
                str(self.client.database_path),
                isolation_level=None,
                timeout=1.0,
            )
            try:
                locker.execute("BEGIN IMMEDIATE")
                lock_acquired.set()
                time.sleep(0.35)
                locker.execute("ROLLBACK")
            except Exception as exc:
                locker_errors.append(exc)
                lock_acquired.set()
            finally:
                locker.close()

        thread = threading.Thread(target=_hold_write_lock, daemon=True)
        thread.start()
        self.assertTrue(lock_acquired.wait(timeout=2.0))

        started = time.monotonic()
        result = self.client._mark_account_auth_unavailable(
            "acct1", "401 real wal transient lock"
        )
        elapsed = time.monotonic() - started
        thread.join(timeout=2.0)

        self.assertEqual(locker_errors, [])
        self.assertTrue(result)
        self.assertLess(elapsed, 5.0)
        self.assertFalse(self.client._quarantine_storage_failed)
        self.assertFalse(self.client._quarantine_fatal_path.exists())
        with self.client._connect() as conn:
            row = conn.execute(
                "SELECT state, reason FROM chatgpt_account_health WHERE account = ?",
                ("acct1",),
            ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["state"], "auth_unavailable")
        self.assertEqual(row["reason"], "401 real wal transient lock")

    def test_mark_account_auth_unavailable_real_wal_persistent_lock_reads_persisted_quarantine(self):
        self.assertTrue(self.client._mark_account_auth_unavailable("acct1", "initial 401"))
        self.assertFalse(self.client._quarantine_storage_failed)
        self.assertFalse(self.client._quarantine_fatal_path.exists())

        locker = sqlite3.connect(
            str(self.client.database_path),
            isolation_level=None,
            timeout=1.0,
        )
        try:
            locker.execute("BEGIN IMMEDIATE")
            started = time.monotonic()
            result = self.client._mark_account_auth_unavailable(
                "acct1", "repeat 401 under persistent wal lock"
            )
            elapsed = time.monotonic() - started
        finally:
            try:
                locker.execute("ROLLBACK")
            finally:
                locker.close()

        self.assertTrue(result)
        self.assertLess(elapsed, 5.0)
        self.assertFalse(self.client._quarantine_storage_failed)
        self.assertFalse(self.client._quarantine_fatal_path.exists())

    def test_mark_account_auth_unavailable_real_wal_persistent_lock_unpersisted_fails_closed_bounded(self):
        locker = sqlite3.connect(
            str(self.client.database_path),
            isolation_level=None,
            timeout=1.0,
        )
        try:
            locker.execute("BEGIN IMMEDIATE")
            started = time.monotonic()
            result = self.client._mark_account_auth_unavailable(
                "acct2", "unpersisted 401 under persistent wal lock"
            )
            elapsed = time.monotonic() - started
        finally:
            try:
                locker.execute("ROLLBACK")
            finally:
                locker.close()

        self.assertFalse(result)
        self.assertLess(elapsed, 5.0)
        self.assertTrue(self.client._quarantine_storage_failed)
        self.assertIn("acct2", self.client._emergency_unavailable_accounts)
        self.assertTrue(self.client._quarantine_fatal_path.is_file())
