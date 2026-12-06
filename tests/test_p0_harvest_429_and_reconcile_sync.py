from __future__ import annotations

import os
import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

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

    def test_backoff_windows_and_strike_multiplier(self):
        fn = HarvestPacingExecutorMixin._compute_harvest_backoff_seconds
        self.assertEqual(
            [fn(n, 0) for n in range(1, 7)],
            [4.0, 5.0, 6.0, 7.0, 8.0, 10.0],
        )
        self.assertEqual(fn(6, 60), 8.0)
        self.assertEqual(fn(10, 120), 14.0)
        self.assertEqual(fn(14, 180), 20.0)
        self.assertEqual(fn(6, 60, strikes=1), 12.0)
        self.assertEqual(fn(6, 60, strikes=2), 16.0)
        self.assertLessEqual(fn(100, 300), 45.0)
        self.assertLessEqual(
            fn(100, 300, is_error=True, strikes=2), 50.0
        )

    def test_invalid_interval_configuration_defaults_to_eight(self):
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
                8.0,
            )
            self.assertEqual(
                HarvestPacingExecutorMixin
                ._get_harvest_initial_delay_seconds(self.stub),
                8.0,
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

    def test_incomplete_200_decays_strike_after_two_clean_observations(self):
        self.stub._record_harvest_rate_limit("acct-a")
        generation = self.stub._get_harvest_rate_limit_generation("acct-a")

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
        self.assertNotIn("acct-a", self.stub._harvest_account_clean_streaks)
        self.assertNotIn("acct-a", self.stub._harvest_account_last_429)
        self.assertTrue(
            any(
                item[0] == "acct-a" and item[1] is None
                for item in self.stub._persisted_cooldowns
            )
        )

    def test_incomplete_200_decays_after_120_seconds(self):
        self.stub._record_harvest_rate_limit("acct-a")
        generation = self.stub._get_harvest_rate_limit_generation("acct-a")
        self.stub._harvest_account_last_429["acct-a"] -= 121.0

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
            self.stub._get_harvest_pacing_until("acct-a"), 1060.0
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


if __name__ == "__main__":
    unittest.main()
