import json
import sqlite3
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient, SessionOpsError
from src.session_ops.mcp_server import _validate_arguments


class TestChatGPTJobWait(unittest.TestCase):
    CONV_ID = "00000000-0000-4000-8000-000000000077"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "work-items.sqlite3"
        self.accounts_dir = self.root / "accounts"
        self.runtime_dir = self.root / "runtime"
        acct = self.accounts_dir / "acct1"
        acct.mkdir(parents=True)
        (acct / "cookies.json").write_text(
            json.dumps([{"name": "session", "value": "tok", "domain": ".chatgpt.com"}]),
            encoding="utf-8",
        )
        (acct / "access_token.txt").write_text("tok", encoding="utf-8")
        self.runtime_dir.mkdir(parents=True)
        self.client = ChatGPTDirectClient(
            self.db_path,
            repository_root=Path("/srv/chatgpt-session-ops-source"),
            accounts_dir=self.accounts_dir,
            runtime_dir=self.runtime_dir,
            max_workers=1,
            max_queue_size=9,
        )

    def tearDown(self):
        self.client.stop()
        self.tmp.cleanup()

    def _insert_job(self, *, status="running", tenant="t1", principal="p1", conv_id=None):
        jid = f"cgj_{uuid.uuid4()}"
        now = "2026-11-30T12:00:00Z"
        with sqlite3.connect(str(self.db_path)) as conn:
            conn.execute(
                """
                INSERT INTO chatgpt_jobs(
                    job_id, tenant_id, principal_id, operation, idempotency_key,
                    status, conversation_id, requested_account, resolved_account, created_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?)
                """,
                (jid, tenant, principal, "session.send", str(uuid.uuid4()), status, conv_id, "auto", "acct1", now),
            )
        return jid

    def test_already_terminal_returns_immediately_with_reply(self):
        jid = self._insert_job(status="succeeded", conv_id=self.CONV_ID)
        fake_session = {"messages": [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello back"}]}
        with patch.object(self.client, "read_session", return_value=fake_session):
            res = self.client.wait_jobs(
                principal_id="p1", tenant_id="t1", job_ids=[jid], timeout_seconds=10, wait_mode="all", include_reply=True
            )
        self.assertFalse(res["timed_out"])
        self.assertEqual(res["jobs"][0]["status"], "succeeded")
        self.assertEqual(res["jobs"][0]["latest_reply"], "hello back")
        self.assertFalse(res["jobs"][0]["reply_truncated"])

    def test_async_transition_wakes_waiter_promptly(self):
        jid = self._insert_job(status="running", conv_id=self.CONV_ID)

        def finish_later():
            time.sleep(0.15)
            with self.client._db_lock, self.client._connect() as conn:
                conn.execute("UPDATE chatgpt_jobs SET status='succeeded', completed_at='2026-11-30T12:00:01Z' WHERE job_id=?", (jid,))
            self.client._notify_job_waiters()

        t = threading.Thread(target=finish_later)
        t.start()
        try:
            with patch.object(self.client, "read_session", return_value={"messages": [{"role": "assistant", "content": "async done"}]}):
                res = self.client.wait_jobs(
                    principal_id="p1", tenant_id="t1", job_ids=[jid], timeout_seconds=10, wait_mode="all", include_reply=True
                )
        finally:
            t.join()
        self.assertFalse(res["timed_out"])
        self.assertLess(res["elapsed_seconds"], 2.0)
        self.assertEqual(res["jobs"][0]["latest_reply"], "async done")

    def test_wait_mode_any_vs_all(self):
        j1 = self._insert_job(status="running", conv_id=self.CONV_ID)
        j2 = self._insert_job(status="running", conv_id=self.CONV_ID)

        def finish_one():
            time.sleep(0.1)
            with self.client._db_lock, self.client._connect() as conn:
                conn.execute("UPDATE chatgpt_jobs SET status='succeeded' WHERE job_id=?", (j1,))
            self.client._notify_job_waiters()

        t = threading.Thread(target=finish_one)
        t.start()
        try:
            res_any = self.client.wait_jobs(
                principal_id="p1", tenant_id="t1", job_ids=[j1, j2], timeout_seconds=5, wait_mode="any", include_reply=False
            )
        finally:
            t.join()
        self.assertFalse(res_any["timed_out"])
        self.assertEqual([j["status"] for j in res_any["jobs"]], ["succeeded", "running"])

        res_all_timeout = self.client.wait_jobs(
            principal_id="p1", tenant_id="t1", job_ids=[j1, j2], timeout_seconds=1, wait_mode="all", include_reply=False
        )
        self.assertTrue(res_all_timeout["timed_out"])

    def test_cross_tenant_fails_fast_with_not_found(self):
        jid = self._insert_job(status="running", tenant="other-tenant", principal="p1")
        with self.assertRaises(SessionOpsError) as ctx:
            self.client.wait_jobs(principal_id="p1", tenant_id="t1", job_ids=[jid], timeout_seconds=5)
        self.assertEqual(ctx.exception.code, "NOT_FOUND")

    def test_argument_validation(self):
        j1 = f"cgj_{uuid.uuid4()}"
        with self.assertRaises(ValueError):
            _validate_arguments("chatgpt.job.wait", {})
        with self.assertRaises(ValueError):
            _validate_arguments("chatgpt.job.wait", {"job_id": j1, "job_ids": [j1]})
        with self.assertRaises(ValueError):
            _validate_arguments("chatgpt.job.wait", {"job_id": j1, "timeout_seconds": 241})
        valid = _validate_arguments("chatgpt.job.wait", {"job_id": j1})
        self.assertEqual(valid["timeout_seconds"], 180)
        self.assertEqual(valid["wait_mode"], "all")
        self.assertTrue(valid["include_reply"])


if __name__ == "__main__":
    unittest.main()
