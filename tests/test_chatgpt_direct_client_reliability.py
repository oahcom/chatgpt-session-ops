import json
import logging
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient, SessionOpsError


class TestChatGPTDirectClientReliability(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "work-items.sqlite3"
        self.accounts_dir = self.root / "accounts"
        self.runtime_dir = self.root / "runtime"
        (self.accounts_dir / "acct1").mkdir(parents=True, exist_ok=True)
        (self.accounts_dir / "acct1" / "access_token.txt").write_text("tok1", encoding="utf-8")
        (self.accounts_dir / "acct3").mkdir(parents=True, exist_ok=True)
        (self.accounts_dir / "acct3" / "access_token.txt").write_text("tok3", encoding="utf-8")
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        self.client = ChatGPTDirectClient(
            self.db_path,
            repository_root=Path("/srv/chatgpt-session-ops-source"),
            accounts_dir=self.accounts_dir,
            runtime_dir=self.runtime_dir,
        )

    def tearDown(self):
        self.client.stop()
        self.tmp.cleanup()

    def test_startup_recovery_cleans_stale_running_and_historical_failed_prompts(self):
        stale1 = self.runtime_dir / "prompts" / "stale1.txt"
        stale2 = self.runtime_dir / "prompts" / "stale2.txt"
        stale1.write_text("secret prompt 1", encoding="utf-8")
        stale2.write_text("secret prompt 2", encoding="utf-8")
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "INSERT INTO chatgpt_jobs(job_id,tenant_id,principal_id,operation,idempotency_key,status,prompt_path,created_at,started_at) VALUES(?,?,?,?,?,?,?,?,?)",
                ("cgj_1", "t1", "p1", "session.send", "k1", "running", str(stale1), "2026-11-30T00:00:00Z", "2026-11-30T00:00:01Z"),
            )
            conn.execute(
                "INSERT INTO chatgpt_jobs(job_id,tenant_id,principal_id,operation,idempotency_key,status,prompt_path,created_at,completed_at) VALUES(?,?,?,?,?,?,?,?,?)",
                ("cgj_2", "t1", "p1", "session.send", "k2", "failed", str(stale2), "2026-11-30T00:00:00Z", "2026-11-30T00:00:02Z"),
            )
        self.client.stop()
        restarted = ChatGPTDirectClient(
            self.db_path,
            repository_root=Path("/srv/chatgpt-session-ops-source"),
            accounts_dir=self.accounts_dir,
            runtime_dir=self.runtime_dir,
        )
        try:
            self.assertFalse(stale1.exists())
            self.assertFalse(stale2.exists())
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                r1 = conn.execute("SELECT status, outcome_unknown, prompt_path, error_json FROM chatgpt_jobs WHERE job_id='cgj_1'").fetchone()
                r2 = conn.execute("SELECT status, prompt_path FROM chatgpt_jobs WHERE job_id='cgj_2'").fetchone()
            self.assertEqual(r1["status"], "failed")
            self.assertEqual(r1["outcome_unknown"], 1)
            self.assertIsNone(r1["prompt_path"])
            err = json.loads(r1["error_json"])
            self.assertEqual(err["code"], "OUTCOME_UNKNOWN")
            self.assertIsNone(r2["prompt_path"])
        finally:
            restarted.stop()

    def test_execute_job_logs_sanitized_failure_and_preserves_diagnostic_stage(self):
        pfile = self.runtime_dir / "prompts" / ("a" * 32 + ".txt")
        pfile.write_text("TOP_SECRET_PROMPT_DO_NOT_LOG", encoding="utf-8")
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "INSERT INTO chatgpt_jobs(job_id,tenant_id,principal_id,operation,idempotency_key,status,requested_account,conversation_id,prompt_path,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                ("cgj_err", "t1", "p1", "session.send", "k_err", "queued", "acct3", "00000000-0000-4000-8000-000000000001", str(pfile), "2026-11-30T00:00:00Z"),
            )
        with patch.object(self.client, "_run_operation", side_effect=RuntimeError("boom")):
            with self.assertLogs("src.session_ops.chatgpt_direct_client", level=logging.INFO) as cm:
                self.client._execute_job("cgj_err")
        joined = "\n".join(cm.output)
        self.assertIn("chatgpt_job_started", joined)
        self.assertIn("chatgpt_job_crashed", joined)
        self.assertIn("exc_type=RuntimeError", joined)
        self.assertNotIn("TOP_SECRET_PROMPT_DO_NOT_LOG", joined)
        self.assertFalse(pfile.exists())
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT status, error_json, prompt_path FROM chatgpt_jobs WHERE job_id='cgj_err'").fetchone()
        self.assertEqual(row["status"], "failed")
        self.assertIsNone(row["prompt_path"])
        err = json.loads(row["error_json"])
        self.assertEqual(err["code"], "OUTCOME_UNKNOWN")
        self.assertFalse(err["retryable"])

    def test_mark_account_auth_unavailable_respects_operator_disabled(self):
        self.client._mark_account_auth_unavailable("acct1", "HTTP 401")
        self.client._mark_account_auth_unavailable("acct5", "HTTP 401")
        self.assertEqual(self.client._account_health("acct1")[0], "auth_unavailable")
        self.assertEqual(self.client._account_health("acct5")[0], "operator_disabled")
