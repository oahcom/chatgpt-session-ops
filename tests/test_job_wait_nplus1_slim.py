"""Slim regression tests verifying O(1) SQL queries and ranking in list_activity_jobs."""

from __future__ import annotations

import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient


class TestListActivityJobsNPlus1Slim(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.client = ChatGPTDirectClient.__new__(ChatGPTDirectClient)
        self.client.database_path = Path(self.tmp.name) / "jobs.sqlite3"
        self.client._db_lock = threading.RLock()
        with self.client._connect() as db:
            db.execute(
                """
                CREATE TABLE chatgpt_jobs (
                    job_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    principal_id TEXT NOT NULL,
                    operation TEXT NOT NULL,
                    status TEXT NOT NULL,
                    conversation_id TEXT,
                    created_at TEXT NOT NULL,
                    started_at TEXT,
                    completed_at TEXT,
                    outcome_unknown INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            db.execute(
                """
                CREATE INDEX idx_chatgpt_jobs_owner_created
                ON chatgpt_jobs(tenant_id, principal_id, created_at DESC, job_id DESC)
                """
            )

    def _insert(self, job_id: str, conv_id: str | None, status: str, created_at: str, outcome_unknown: int = 0):
        with self.client._connect() as db:
            db.execute(
                """
                INSERT INTO chatgpt_jobs(
                    job_id, tenant_id, principal_id, operation, status,
                    conversation_id, created_at, outcome_unknown
                ) VALUES (?, 'tenant-a', 'principal-a', 'session.send', ?, ?, ?, ?)
                """,
                (job_id, status, conv_id, created_at, outcome_unknown),
            )

    def _run_and_count_sql(self, **kwargs):
        sql_log: list[str] = []
        orig_connect = self.client._connect

        def traced_connect():
            conn = orig_connect()
            conn.set_trace_callback(sql_log.append)
            return conn

        with patch.object(self.client, "_connect", side_effect=traced_connect):
            res = self.client.list_activity_jobs("tenant-a", "principal-a", **kwargs)
        selects = [q for q in sql_log if q.lstrip().upper().startswith("SELECT")]
        return res, selects

    def test_constant_sql_query_count_eliminates_n_plus_1(self):
        now = datetime.now(timezone.utc)
        for i in range(15):
            for j in range(3):
                ts = (now - timedelta(seconds=i * 10 + j)).isoformat()
                self._insert(f"job-{i:02d}-{j}", f"conv-{i:02d}", "completed", ts)

        res, selects = self._run_and_count_sql(max_conversations=15, max_jobs_per_conversation=2)
        self.assertEqual(len(res["conversations"]), 15)
        self.assertTrue(all(len(c["jobs"]) == 2 for c in res["conversations"]))
        # Constant query count (summary + conv groups + single ROW_NUMBER batch + unattached), never N+1
        self.assertLessEqual(len(selects), 5, f"Expected O(1) SELECTs, got {len(selects)}")

    def test_ranking_prefers_active_and_outcome_unknown_and_caps_per_conversation(self):
        now = datetime.now(timezone.utc)
        self._insert("j-old-running", "conv-1", "running", (now - timedelta(minutes=5)).isoformat())
        self._insert("j-old-unknown", "conv-1", "failed", (now - timedelta(minutes=4)).isoformat(), outcome_unknown=1)
        self._insert("j-new-done-1", "conv-1", "completed", (now - timedelta(seconds=10)).isoformat())
        self._insert("j-new-done-2", "conv-1", "completed", (now - timedelta(seconds=5)).isoformat())

        with patch.object(self.client, "_stall_thresholds", wraps=self.client._stall_thresholds) as spy:
            res = self.client.list_activity_jobs("tenant-a", "principal-a", max_conversations=5, max_jobs_per_conversation=3)
            self.assertEqual(spy.call_count, 1)

        jobs = res["conversations"][0]["jobs"]
        self.assertEqual([j["job_id"] for j in jobs], ["j-old-unknown", "j-old-running", "j-new-done-2"])

    def test_empty_result_skips_batch_query(self):
        res, selects = self._run_and_count_sql(max_conversations=5, max_jobs_per_conversation=3)
        self.assertEqual(res["conversations"], [])
        self.assertFalse(any("ROW_NUMBER()" in q for q in selects))


if __name__ == "__main__":
    unittest.main()
