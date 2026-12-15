from __future__ import annotations

import os
import hashlib
import sqlite3
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests.test_so_mcp_p2_speed import ClientTestCase
from src.session_ops.direct_client_pkg.harvest_pacing_executor import (
    HarvestPacingExecutorMixin,
)
from src.session_ops.direct_client_pkg.reconciliation_engine import (
    ReconciliationEngineMixin,
)


class _P0Stub(HarvestPacingExecutorMixin, ReconciliationEngineMixin):
    """Small SQLite-backed harness for the P0 scheduler state transitions."""

    def __init__(self, db_path: str):
        self.db_path = db_path
        self._db_lock = threading.RLock()
        self._harvest_rate_limit_lock = threading.RLock()
        self._jitter_fn = lambda low, high: low
        self._harvest_account_min_interval_seconds = 8.0
        self._closed = False
        self._persisted_cooldowns = []

    def _connect(self):
        conn = sqlite3.connect(self.db_path, timeout=5)
        conn.row_factory = sqlite3.Row
        return conn

    def _persist_account_cooldown(
        self,
        account,
        cooldown_until,
        *,
        expected_cooldown_until=None,
        expected_generation=None,
    ):
        self._persisted_cooldowns.append(
            (
                account,
                cooldown_until,
                expected_cooldown_until,
                expected_generation,
            )
        )

    def _parse_iso_utc(self, value):
        return datetime.fromisoformat(value.replace("Z", "+00:00"))


class TestP0Harvest429AndReconcileSync(ClientTestCase):
    def setUp(self):
        super().setUp()
        self.client = self.make_client(enable_async_harvest=False)
        self.stub_tmp = tempfile.TemporaryDirectory()
        self.stub_db = Path(self.stub_tmp.name) / "p0.sqlite3"
        self.stub = _P0Stub(str(self.stub_db))
        with self.stub._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE chatgpt_jobs (
                    job_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    operation TEXT NOT NULL,
                    resolved_account TEXT,
                    phase TEXT,
                    created_at TEXT,
                    harvest_after TEXT
                );
                CREATE TABLE chatgpt_job_reconciliations (
                    job_id TEXT PRIMARY KEY,
                    account_id TEXT NOT NULL,
                    state TEXT NOT NULL,
                    next_probe_at TEXT,
                    submitted_at TEXT,
                    updated_at TEXT NOT NULL,
                    probe_attempts INTEGER NOT NULL DEFAULT 0,
                    lease_holder TEXT,
                    lease_fencing_token TEXT
                );
                CREATE TABLE chatgpt_reconcile_leases (
                    account_id TEXT PRIMARY KEY,
                    expires_at TEXT
                );
                """
            )

    def tearDown(self):
        self.stub_tmp.cleanup()
        super().tearDown()

    @staticmethod
    def _iso(epoch):
        return datetime.fromtimestamp(
            epoch, tz=timezone.utc
        ).isoformat(timespec="seconds").replace("+00:00", "Z")

    def _insert_live_harvest_job(self, job_id, *, created_at=None):
        stamp = created_at or self._iso(time.time() - 30)
        with self.client._connect() as conn:
            conn.execute(
                """
                INSERT INTO chatgpt_jobs (
                    job_id, tenant_id, principal_id, operation,
                    idempotency_key, status, conversation_id,
                    requested_account, resolved_account, created_at,
                    started_at, submitted_at, harvest_after,
                    harvest_attempts, phase, outcome_unknown
                ) VALUES (
                    ?, 't1', 'p1', 'session.send',
                    ?, 'running', ?, 'auto', 'acct1', ?,
                    ?, ?, ?, 0, 'harvesting', 0
                )
                """,
                (
                    job_id,
                    "key-" + job_id,
                    "00000000-0000-4000-8000-000000000099",
                    stamp,
                    stamp,
                    stamp,
                    stamp,
                ),
            )
            return conn.execute(
                "SELECT * FROM chatgpt_jobs WHERE job_id=?",
                (job_id,),
            ).fetchone()

    def _fresh_live_harvest_row(self, job_id):
        with self.client._connect() as conn:
            return conn.execute(
                "SELECT * FROM chatgpt_jobs WHERE job_id=?",
                (job_id,),
            ).fetchone()

    def _insert_create_reconcile_job(self, job_id):
        attempt_id = "att_" + ("c" * 36)
        now = self._iso(time.time() - 30)
        prompt_path = self.runtime / (job_id + ".prompt")
        prompt_path.write_text("submitted prompt", encoding="utf-8")
        archive_path = self.runtime / (job_id + ".archive")
        archive_bytes = b"verified archive"
        archive_path.write_bytes(archive_bytes)
        user_message_id = "00000000-0000-4000-8000-000000000001"

        with self.client._connect() as conn:
            conn.execute(
                """
                INSERT INTO chatgpt_jobs (
                    job_id, tenant_id, principal_id, operation,
                    idempotency_key, status, conversation_id,
                    requested_account, resolved_account, prompt_path,
                    created_at, started_at, submitted_at, phase,
                    active_attempt_id
                ) VALUES (
                    ?, 't1', 'p1', 'session.create', ?,
                    'running', NULL, 'auto', 'acct1', ?,
                    ?, ?, ?, 'harvesting', ?
                )
                """,
                (
                    job_id,
                    "key-" + job_id,
                    str(prompt_path),
                    now,
                    now,
                    now,
                    None,
                ),
            )
            conn.execute(
                "INSERT INTO chatgpt_session_create_attempts"
                "(attempt_id,job_id,created_at) VALUES(?,?,?)",
                (attempt_id, job_id, now),
            )
            conn.execute(
                """
                UPDATE chatgpt_jobs
                SET active_attempt_id=?
                WHERE job_id=?
                """,
                (attempt_id, job_id),
            )
            conn.execute(
                """
                INSERT INTO chatgpt_session_create_receipts (
                    attempt_id, job_id, tenant_id, principal_id,
                    requested_account, account, state, user_message_id,
                    submitted_at, http_status, created_at
                ) VALUES (
                    ?, ?, 't1', 'p1', 'auto', 'acct1',
                    'SUBMITTED', ?, ?, 200, ?
                )
                """,
                (attempt_id, job_id, user_message_id, now, now),
            )
            row = conn.execute(
                "SELECT * FROM chatgpt_jobs WHERE job_id=?",
                (job_id,),
            ).fetchone()

        result = {
            "account": "acct1",
            "conversation_id": "00000000-0000-4000-8000-000000000099",
            "archive_path": str(archive_path),
            "archive_sha256": hashlib.sha256(archive_bytes).hexdigest(),
            "archive_size": len(archive_bytes),
            "response_chars": 0,
        }
        return row, prompt_path, result

    def test_backoff_windows_and_strike_multiplier(self):
        fn = HarvestPacingExecutorMixin._compute_harvest_backoff_seconds
        self.assertEqual(
            [fn(n, 0) for n in range(1, 7)],
            [15.0, 17.0, 19.0, 21.0, 23.0, 25.0],
        )
        self.assertEqual(fn(6, 60), 20.0)
        self.assertEqual(fn(10, 120), 25.0)
        self.assertEqual(fn(14, 180), 30.0)
        self.assertEqual(fn(6, 60, strikes=1), 30.0)
        self.assertEqual(fn(6, 60, strikes=2), 40.0)
        self.assertLessEqual(fn(100, 300), 45.0)
        self.assertLessEqual(
            fn(100, 300, is_error=True, strikes=2), 50.0
        )

    def test_invalid_interval_configuration_defaults_to_twenty(self):
        del self.stub._harvest_account_min_interval_seconds
        with patch.dict(
            os.environ,
            {
                "SO_MCP_HARVEST_ACCOUNT_MIN_INTERVAL_SEC": "not-a-number",
                "SO_MCP_HARVEST_INITIAL_DELAY_SEC": "nan",
            },
            clear=False,
        ):
            self.assertEqual(
                HarvestPacingExecutorMixin
                ._get_harvest_account_min_interval_seconds(self.stub),
                20.0,
            )
            self.assertEqual(
                HarvestPacingExecutorMixin
                ._get_harvest_initial_delay_seconds(self.stub),
                20.0,
            )

    def test_rate_limit_clamps_both_operations_and_staggers_jobs(self):
        now = time_now = datetime.now(timezone.utc).timestamp()
        created = self._iso(now - 60)
        early = self._iso(now + 1)
        with self.stub._connect() as conn:
            for job_id, operation in (
                ("send-1", "session.send"),
                ("create-1", "session.create"),
                ("send-2", "session.send"),
            ):
                conn.execute(
                    "INSERT INTO chatgpt_jobs "
                    "(job_id,status,operation,resolved_account,phase,created_at,harvest_after) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (
                        job_id,
                        "running",
                        operation,
                        "acct-a",
                        "harvesting",
                        created,
                        early,
                    ),
                )
            conn.execute(
                "INSERT INTO chatgpt_job_reconciliations "
                "(job_id,account_id,state,next_probe_at,updated_at) "
                "VALUES (?,?,?,?,?)",
                ("recon-1", "acct-a", "pending", early, self._iso(now)),
            )

        cooldown_until, _ = self.stub._record_harvest_rate_limit("acct-a")

        with self.stub._connect() as conn:
            rows = conn.execute(
                "SELECT job_id,harvest_after FROM chatgpt_jobs "
                "WHERE resolved_account='acct-a' ORDER BY created_at,job_id"
            ).fetchall()
            recon = conn.execute(
                "SELECT next_probe_at FROM chatgpt_job_reconciliations "
                "WHERE job_id='recon-1'"
            ).fetchone()

        epochs = [
            datetime.fromisoformat(row["harvest_after"].replace("Z", "+00:00"))
            .timestamp()
            for row in rows
        ]
        self.assertEqual(len(epochs), 3)
        self.assertTrue(all(value >= cooldown_until for value in epochs))
        self.assertGreaterEqual(epochs[1] - epochs[0], 16.0)
        self.assertGreaterEqual(epochs[2] - epochs[1], 16.0)
        self.assertGreaterEqual(
            datetime.fromisoformat(
                recon["next_probe_at"].replace("Z", "+00:00")
            ).timestamp(),
            cooldown_until,
        )

    def test_incomplete_200_requires_hysteresis_streak_and_elapsed_window(self):
        self.stub._record_harvest_rate_limit("acct-a")
        generation = self.stub._get_harvest_rate_limit_generation("acct-a")

        # Two (and even five) clean 200s before 300s elapsed must not decay strikes.
        for _ in range(5):
            self.assertTrue(
                self.stub._record_harvest_incomplete_200("acct-a", generation)
            )
            self.assertEqual(
                self.stub._get_harvest_rate_limit_strikes("acct-a"), 1
            )

        # Once >= 300s have elapsed with clean_streaks >= 5, the strike decays.
        self.stub._harvest_account_last_429["acct-a"] -= 301.0
        self.assertTrue(
            self.stub._record_harvest_incomplete_200("acct-a", generation)
        )
        self.assertEqual(
            self.stub._get_harvest_rate_limit_strikes("acct-a"), 0
        )
        self.assertNotIn("acct-a", self.stub._harvest_account_clean_streaks)
        self.assertNotIn("acct-a", self.stub._harvest_account_last_429)
        self.assertTrue(
            any(
                item[0] == "acct-a" and item[1] is None
                for item in self.stub._persisted_cooldowns
            )
        )

    def test_incomplete_200_does_not_decay_on_elapsed_time_alone(self):
        self.stub._record_harvest_rate_limit("acct-a")
        generation = self.stub._get_harvest_rate_limit_generation("acct-a")
        self.stub._harvest_account_last_429["acct-a"] -= 301.0

        for _ in range(4):
            self.assertTrue(
                self.stub._record_harvest_incomplete_200("acct-a", generation)
            )
            self.assertEqual(
                self.stub._get_harvest_rate_limit_strikes("acct-a"), 1
            )

        self.assertTrue(
            self.stub._record_harvest_incomplete_200("acct-a", generation)
        )
        self.assertEqual(
            self.stub._get_harvest_rate_limit_strikes("acct-a"), 0
        )

    def test_stale_generation_cannot_decay_newer_429(self):
        self.stub._record_harvest_rate_limit("acct-a")
        old_generation = self.stub._get_harvest_rate_limit_generation("acct-a")
        self.stub._record_harvest_rate_limit("acct-a")

        self.assertFalse(
            self.stub._record_harvest_incomplete_200(
                "acct-a", old_generation
            )
        )
        self.assertEqual(
            self.stub._get_harvest_rate_limit_strikes("acct-a"), 2
        )

    def test_pacing_interval_scales_with_strikes_and_caps(self):
        self.stub._record_harvest_account_get("acct-a", at_epoch=1000.0)
        self.assertEqual(
            self.stub._get_harvest_pacing_until("acct-a"), 1008.0
        )
        self.stub._harvest_account_429_strikes["acct-a"] = 1
        self.assertEqual(
            self.stub._get_harvest_pacing_until("acct-a"), 1016.0
        )
        self.stub._harvest_account_429_strikes["acct-a"] = 2
        self.assertEqual(
            self.stub._get_harvest_pacing_until("acct-a"), 1032.0
        )
        self.stub._harvest_account_min_interval_seconds = 60.0
        self.assertEqual(
            self.stub._get_harvest_pacing_until("acct-a"), 1090.0
        )

    def test_cleanup_reconciles_unknown_when_job_succeeded(self):
        now = _iso_now = datetime.now(timezone.utc).isoformat(
            timespec="seconds"
        ).replace("+00:00", "Z")
        with self.stub._connect() as conn:
            conn.execute(
                "INSERT INTO chatgpt_jobs "
                "(job_id,status,operation,resolved_account,phase,created_at,harvest_after) "
                "VALUES (?,?,?,?,?,?,?)",
                ("job-ok", "succeeded", "session.create", "acct-a", "completed", now, now),
            )
            conn.execute(
                "INSERT INTO chatgpt_job_reconciliations "
                "(job_id,account_id,state,updated_at,lease_holder,lease_fencing_token) "
                "VALUES (?,?,?,?,?,?)",
                ("job-ok", "acct-a", "outcome_unknown", now, "old-worker", "fence-1"),
            )

        self.assertEqual(self.stub._cleanup_orphaned_reconciliations(), 1)
        with self.stub._connect() as conn:
            row = conn.execute(
                "SELECT state,lease_holder,lease_fencing_token "
                "FROM chatgpt_job_reconciliations WHERE job_id='job-ok'"
            ).fetchone()
        self.assertEqual(row["state"], "completed")
        self.assertIsNone(row["lease_holder"])
        self.assertIsNone(row["lease_fencing_token"])

    def test_metrics_count_unknown_rows_updated_in_last_24_hours(self):
        recent = self._iso(datetime.now(timezone.utc).timestamp() - 60)
        old = self._iso(
            (datetime.now(timezone.utc) - timedelta(days=2)).timestamp()
        )
        with self.stub._connect() as conn:
            for job_id, updated in (("recent", recent), ("old", old)):
                conn.execute(
                    "INSERT INTO chatgpt_jobs "
                    "(job_id,status,operation,resolved_account,phase,created_at,harvest_after) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (job_id, "failed", "session.create", "acct-a", "completed", old, old),
                )
                conn.execute(
                    "INSERT INTO chatgpt_job_reconciliations "
                    "(job_id,account_id,state,updated_at) VALUES (?,?,?,?)",
                    (job_id, "acct-a", "outcome_unknown", updated),
                )

        metrics = self.stub._reconciliation_metrics_snapshot()
        self.assertEqual(metrics["outcome_unknown"], 2)
        self.assertEqual(metrics["outcome_unknown_24h"], 1)

    def test_pruning_deletes_only_old_terminal_rows_in_batches(self):
        old = self._iso(
            (datetime.now(timezone.utc) - timedelta(days=30)).timestamp()
        )
        recent = self._iso(datetime.now(timezone.utc).timestamp())
        with self.stub._connect() as conn:
            for job_id, state, updated in (
                ("old-completed", "completed", old),
                ("old-unknown", "outcome_unknown", old),
                ("old-pending", "pending", old),
                ("recent-completed", "completed", recent),
            ):
                conn.execute(
                    "INSERT INTO chatgpt_job_reconciliations "
                    "(job_id,account_id,state,updated_at) VALUES (?,?,?,?)",
                    (job_id, "acct-a", state, updated),
                )

        with patch.dict(os.environ, {"SO_RECONCILE_RETENTION_DAYS": "7"}):
            self.assertEqual(self.stub._prune_terminal_reconciliations(), 2)

        with self.stub._connect() as conn:
            remaining = {
                row["job_id"]
                for row in conn.execute(
                    "SELECT job_id FROM chatgpt_job_reconciliations"
                ).fetchall()
            }
        self.assertEqual(
            remaining,
            {"old-pending", "recent-completed"},
        )

    def test_harvest_one_429_does_not_shorten_its_staggered_slot(self):
        self.client._harvest_account_min_interval_seconds = 8.0
        self.client._jitter_fn = lambda low, _high: low
        stamp = self._iso(time.time() - 30)
        self._insert_live_harvest_job("a-stagger", created_at=stamp)
        later_row = self._insert_live_harvest_job(
            "b-stagger", created_at=stamp
        )
        api = SimpleNamespace(
            account="acct1",
            last_failure_retry_after=None,
            live_tail_once=Mock(return_value=(None, "", 429, None)),
        )

        with patch.object(self.client._cli, "ChatGPTAPI", return_value=api):
            self.client._harvest_one(later_row)

        with self.client._connect() as conn:
            rows = conn.execute(
                "SELECT job_id,harvest_after FROM chatgpt_jobs "
                "WHERE job_id IN ('a-stagger','b-stagger') "
                "ORDER BY created_at,job_id"
            ).fetchall()

        first_epoch = datetime.fromisoformat(
            rows[0]["harvest_after"].replace("Z", "+00:00")
        ).timestamp()
        later_epoch = datetime.fromisoformat(
            rows[1]["harvest_after"].replace("Z", "+00:00")
        ).timestamp()
        self.assertGreaterEqual(later_epoch - first_epoch, 16.0)

    def test_record_harvest_rate_limit_never_nests_rate_lock_under_db_lock(self):
        state = {"db_held": False}

        class _GuardedLock:
            def __init__(self, lock, *, is_db=False):
                self.lock = lock
                self.is_db = is_db

            def __enter__(self):
                if not self.is_db:
                    if state["db_held"]:
                        raise AssertionError(
                            "_harvest_rate_limit_lock acquired under _db_lock"
                        )
                self.lock.acquire()
                if self.is_db:
                    state["db_held"] = True
                return self

            def __exit__(self, exc_type, exc, tb):
                if self.is_db:
                    state["db_held"] = False
                self.lock.release()
                return False

        self.stub._db_lock = _GuardedLock(threading.RLock(), is_db=True)
        self.stub._harvest_rate_limit_lock = _GuardedLock(
            threading.RLock()
        )

        self.stub._record_harvest_rate_limit("acct-a")
        self.assertFalse(state["db_held"])

    def test_non_200_response_breaks_clean_200_streak(self):
        self.client._ensure_harvest_rate_limit_state()
        self.client._harvest_account_min_interval_seconds = 0.0
        self.client._harvest_account_429_strikes["acct1"] = 1
        self.client._harvest_account_429_generations["acct1"] = 1
        self.client._harvest_account_last_429["acct1"] = time.time()
        self.client._harvest_account_clean_streaks["acct1"] = 0
        row = self._insert_live_harvest_job("job-clean-500")
        api = SimpleNamespace(
            account="acct1",
            last_failure_retry_after=None,
            live_tail_once=Mock(
                side_effect=[
                    (None, "{}", 200, None),
                    (None, "{}", 500, None),
                    (None, "{}", 200, None),
                ]
            ),
        )

        with patch.object(self.client._cli, "ChatGPTAPI", return_value=api), patch.object(
            self.client,
            "_extract_completed_assistant_replies_with_times",
            return_value=([], False),
        ):
            for _ in range(3):
                self.client._harvest_one(
                    self._fresh_live_harvest_row("job-clean-500")
                )

        self.assertEqual(
            self.client._get_harvest_rate_limit_strikes("acct1"), 1
        )
        self.assertEqual(
            self.client._harvest_account_clean_streaks["acct1"], 1
        )

    def test_transport_exception_breaks_clean_200_streak(self):
        self.client._ensure_harvest_rate_limit_state()
        self.client._harvest_account_min_interval_seconds = 0.0
        self.client._harvest_account_429_strikes["acct1"] = 1
        self.client._harvest_account_429_generations["acct1"] = 1
        self.client._harvest_account_last_429["acct1"] = time.time()
        self.client._harvest_account_clean_streaks["acct1"] = 0
        self._insert_live_harvest_job("job-clean-timeout")
        api = SimpleNamespace(
            account="acct1",
            last_failure_retry_after=None,
            live_tail_once=Mock(
                side_effect=[
                    (None, "{}", 200, None),
                    TimeoutError("upstream timed out"),
                    (None, "{}", 200, None),
                ]
            ),
        )

        with patch.object(self.client._cli, "ChatGPTAPI", return_value=api), patch.object(
            self.client,
            "_extract_completed_assistant_replies_with_times",
            return_value=([], False),
        ):
            for _ in range(3):
                self.client._harvest_one(
                    self._fresh_live_harvest_row("job-clean-timeout")
                )

        self.assertEqual(
            self.client._get_harvest_rate_limit_strikes("acct1"), 1
        )
        self.assertEqual(
            self.client._harvest_account_clean_streaks["acct1"], 1
        )

    def test_prune_sqlite_busy_does_not_abort_dispatch_or_advance_throttle(self):
        original_connect = self.stub._connect
        first = {"pending": True}

        class _BusyOnceConnection:
            def __init__(self, conn):
                self.conn = conn

            def __enter__(self):
                self.conn.__enter__()
                return self

            def __exit__(self, exc_type, exc, tb):
                return self.conn.__exit__(exc_type, exc, tb)

            def execute(self, sql, params=()):
                if first["pending"] and sql.strip().upper() == "BEGIN IMMEDIATE":
                    first["pending"] = False
                    raise sqlite3.OperationalError("database is locked")
                return self.conn.execute(sql, params)

            def commit(self):
                return self.conn.commit()

        def connect_with_one_busy():
            conn = original_connect()
            if first["pending"]:
                return _BusyOnceConnection(conn)
            return conn

        self.stub._connect = connect_with_one_busy
        self.stub._get_harvest_executor = lambda: None
        self.stub._reconcile_prune_last_at = None

        self.assertEqual(self.stub._dispatch_due_reconciliations(), 0)
        self.assertFalse(first["pending"])
        self.assertIsNone(self.stub._reconcile_prune_last_at)

    def test_session_create_strikes_clear_only_after_commit(self):
        row, _prompt_path, result = self._insert_create_reconcile_job(
            "job-create-commit"
        )
        api = SimpleNamespace(session=None)
        clear_observed = []

        def clear_after_commit(account, generation):
            with self.client._connect() as conn:
                saved = conn.execute(
                    "SELECT status FROM chatgpt_jobs WHERE job_id=?",
                    ("job-create-commit",),
                ).fetchone()
            clear_observed.append((account, generation, saved["status"]))
            return True

        with patch.object(
            self.client._cli, "ChatGPTAPI", return_value=api
        ), patch.object(
            self.client._cli, "load_prompt_text", return_value="submitted prompt"
        ), patch.object(
            self.client._cli, "reconcile_session_create", return_value=result
        ), patch.object(
            self.client,
            "_record_harvest_incomplete_200",
            side_effect=clear_after_commit,
        ), patch.object(
            self.client,
            "_clear_harvest_rate_limit_strikes",
        ) as instant_clear:
            recovered = self.client._reconcile_session_create(row)

        self.assertTrue(recovered["_terminalized"])
        instant_clear.assert_not_called()
        self.assertEqual(
            clear_observed,
            [("acct1", 0, "succeeded")],
        )

    def test_session_create_precommit_lease_failure_does_not_clear_strikes(self):
        row, _prompt_path, result = self._insert_create_reconcile_job(
            "job-create-lease-failure"
        )
        api = SimpleNamespace(session=None)
        guard_results = iter((True, False))
        lease_guard = lambda: next(guard_results)
        clear = Mock()
        record_incomplete = Mock()

        with patch.object(
            self.client._cli, "ChatGPTAPI", return_value=api
        ), patch.object(
            self.client._cli, "load_prompt_text", return_value="submitted prompt"
        ), patch.object(
            self.client._cli, "reconcile_session_create", return_value=result
        ), patch.object(
            self.client, "_clear_harvest_rate_limit_strikes", clear
        ), patch.object(
            self.client, "_record_harvest_incomplete_200", record_incomplete
        ):
            with self.assertRaises(Exception):
                self.client._reconcile_session_create(
                    row, lease_guard=lease_guard
                )

        clear.assert_not_called()
        record_incomplete.assert_not_called()

    def test_session_create_nonterminal_http_200_probe_records_incomplete(self):
        row, _prompt_path, _result = self._insert_create_reconcile_job(
            "job-create-incomplete-200"
        )
        api = SimpleNamespace(session=None)

        class _Http200ProbeError(Exception):
            status = 200

        clear = Mock()
        record_incomplete = Mock()
        with patch.object(
            self.client._cli, "ChatGPTAPI", return_value=api
        ), patch.object(
            self.client._cli, "load_prompt_text", return_value="submitted prompt"
        ), patch.object(
            self.client._cli,
            "reconcile_session_create",
            side_effect=_Http200ProbeError("probe did not terminalize"),
        ), patch.object(
            self.client, "_clear_harvest_rate_limit_strikes", clear
        ), patch.object(
            self.client, "_record_harvest_incomplete_200", record_incomplete
        ):
            with self.assertRaises(Exception):
                self.client._reconcile_session_create(row)

        clear.assert_not_called()
        record_incomplete.assert_called_once_with("acct1", 0)


if __name__ == "__main__":
    unittest.main()
