import json
import os
import sqlite3
import stat
import tempfile
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient, SessionOpsError
from src.session_ops.mcp_events import MCPEventsStore


class TestChatGPTDirectClientEvents(unittest.TestCase):
    CONVERSATION_ID = "00000000-0000-4000-8000-000000000099"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "work-items.sqlite3"
        self.accounts_dir = self.root / "accounts"
        self.runtime_dir = self.root / "runtime"

        account = self.accounts_dir / "acct1"
        account.mkdir(parents=True)
        (account / "cookies.json").write_text(
            json.dumps([{"name": "session", "value": "test-cookie", "domain": ".chatgpt.com"}]),
            encoding="utf-8",
        )
        (account / "access_token.txt").write_text("test-access-token", encoding="utf-8")
        self.runtime_dir.mkdir(parents=True)

        self.events = MCPEventsStore(str(self.db_path), encryption_key=b"E" * 32)
        self.client = self.make_client()

    def tearDown(self):
        if getattr(self, "client", None) is not None:
            self.client.stop()
        self.tmp.cleanup()

    def make_client(self, *, async_harvest=False):
        return ChatGPTDirectClient(
            self.db_path,
            repository_root=Path("/srv/chatgpt-session-ops-source"),
            accounts_dir=self.accounts_dir,
            runtime_dir=self.runtime_dir,
            max_workers=1,
            max_queue_size=9,
            enable_async_harvest=async_harvest,
            completion_event_publisher=self.events.publish_job_completed_in_transaction,
        )

    def insert_job(
        self,
        *,
        job_id=None,
        operation="session.send",
        status="running",
        phase="submitting",
        conversation_id=None,
        account="acct1",
        base_asst_count=None,
        prompt_path=None,
    ):
        job_id = job_id or f"cgj_{uuid.uuid4()}"
        now = "2026-11-30T12:00:00+00:00"
        with sqlite3.connect(str(self.db_path)) as conn:
            conn.execute(
                """
                INSERT INTO chatgpt_jobs(
                    job_id, tenant_id, principal_id, operation,
                    idempotency_key, status, phase, conversation_id,
                    requested_account, resolved_account, prompt_path,
                    created_at, started_at, base_asst_count
                )
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    job_id,
                    "tenant-test",
                    "principal-test",
                    operation,
                    str(uuid.uuid4()),
                    status,
                    phase,
                    conversation_id,
                    "auto",
                    account,
                    prompt_path,
                    now,
                    now,
                    base_asst_count,
                ),
            )
        return job_id

    def event_rows(self):
        with self.events._db() as db:
            return db.execute(
                "SELECT event_id, tenant_id, principal_id, name, data_json, created_at FROM event_outbox ORDER BY created_at, event_id"
            ).fetchall()

    def assert_event(self, job_id, *, status, error_code=None, outcome_unknown=False, conversation_id=None):
        rows = self.event_rows()
        matching = [row for row in rows if row["event_id"] == f"evt_{job_id}"]
        self.assertEqual(len(matching), 1)
        event = matching[0]
        self.assertEqual(event["tenant_id"], "tenant-test")
        self.assertEqual(event["principal_id"], "principal-test")
        self.assertEqual(event["name"], "chatgpt.job.completed")
        data = json.loads(event["data_json"])
        self.assertEqual(data["job_id"], job_id)
        self.assertEqual(data["status"], status)
        self.assertEqual(data.get("error_code"), error_code)
        self.assertEqual(bool(data.get("outcome_unknown")), outcome_unknown)
        if conversation_id is None:
            self.assertFalse(data.get("source_conversation_ids"))
        else:
            self.assertEqual(data.get("source_conversation_ids"), [conversation_id])
        return data

    def test_sync_success_persists_completion_event(self):
        job_id = self.insert_job(operation="session.send", status="queued", phase=None, conversation_id=self.CONVERSATION_ID)
        result = {"conversation_id": self.CONVERSATION_ID, "account": "acct1", "response_chars": 17}
        with patch.object(self.client, "_run_operation", return_value=result):
            self.client._execute_job(job_id)
        with self.client._connect() as conn:
            row = conn.execute("SELECT status FROM chatgpt_jobs WHERE job_id=?", (job_id,)).fetchone()
        self.assertEqual(row["status"], "succeeded")
        data = self.assert_event(job_id, status="succeeded", conversation_id=self.CONVERSATION_ID)
        self.assertIn("response_chars=17", data["summary"])

    def test_sync_failure_persists_failure_event(self):
        job_id = self.insert_job(operation="session.send", status="queued", phase=None, conversation_id=self.CONVERSATION_ID)
        with patch.object(
            self.client,
            "_run_operation",
            side_effect=SessionOpsError("OUTCOME_UNKNOWN", "simulated uncertain submission"),
        ):
            self.client._execute_job(job_id)
        with self.client._connect() as conn:
            row = conn.execute("SELECT status, outcome_unknown FROM chatgpt_jobs WHERE job_id=?", (job_id,)).fetchone()
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["outcome_unknown"], 1)
        self.assert_event(
            job_id,
            status="failed",
            error_code="OUTCOME_UNKNOWN",
            outcome_unknown=True,
            conversation_id=self.CONVERSATION_ID,
        )

    def test_async_harvest_success_ignores_existing_assistant_history(self):
        job_id = self.insert_job(
            operation="session.send",
            phase="harvesting",
            conversation_id=self.CONVERSATION_ID,
            base_asst_count=2,
        )
        row = {
            "job_id": job_id,
            "tenant_id": "tenant-test",
            "principal_id": "principal-test",
            "operation": "session.send",
            "conversation_id": self.CONVERSATION_ID,
            "resolved_account": "acct1",
            "harvest_attempts": 0,
            "base_asst_count": 2,
        }
        state = {"poll": 0}

        def fake_live_tail(*_a, **_k):
            state["poll"] += 1
            return None, '{"messages": []}', 200, None

        def fake_scan(_raw):
            if state["poll"] == 1:
                return [("a1", "assistant", "old 1"), ("a2", "assistant", "old 2")], True
            return [("a1", "assistant", "old 1"), ("a2", "assistant", "old 2"), ("a3", "assistant", "new harvested reply")], True

        api = SimpleNamespace(live_tail_once=fake_live_tail)
        with patch.object(self.client._cli, "ChatGPTAPI", return_value=api), patch.object(
            self.client._cli, "_scan_mapping", side_effect=fake_scan
        ):
            self.client._harvest_one(row)
            with self.client._connect() as conn:
                interim = conn.execute("SELECT status FROM chatgpt_jobs WHERE job_id=?", (job_id,)).fetchone()
            self.assertEqual(interim["status"], "running")
            self.client._harvest_one(row)

        with self.client._connect() as conn:
            terminal = conn.execute("SELECT status, result_json FROM chatgpt_jobs WHERE job_id=?", (job_id,)).fetchone()
        self.assertEqual(terminal["status"], "succeeded")
        result = json.loads(terminal["result_json"])
        self.assertEqual(result["response_chars"], len("new harvested reply"))
        self.assert_event(job_id, status="succeeded", conversation_id=self.CONVERSATION_ID)

    def test_async_harvest_timeout_persists_failure_event(self):
        job_id = self.insert_job(operation="session.send", phase="harvesting", conversation_id=self.CONVERSATION_ID)
        row = {
            "job_id": job_id,
            "tenant_id": "tenant-test",
            "principal_id": "principal-test",
            "operation": "session.send",
            "conversation_id": self.CONVERSATION_ID,
            "resolved_account": "acct1",
            "harvest_attempts": 140,
            "base_asst_count": None,
        }
        with patch.object(self.client._cli, "ChatGPTAPI", return_value=SimpleNamespace()):
            self.client._harvest_one(row)
        with self.client._connect() as conn:
            terminal = conn.execute("SELECT status, outcome_unknown FROM chatgpt_jobs WHERE job_id=?", (job_id,)).fetchone()
        self.assertEqual(terminal["status"], "failed")
        self.assertEqual(terminal["outcome_unknown"], 1)
        self.assert_event(
            job_id,
            status="failed",
            error_code="OUTCOME_UNKNOWN",
            outcome_unknown=True,
            conversation_id=self.CONVERSATION_ID,
        )

    def test_startup_recovery_failure_persists_event(self):
        self.client.stop()
        self.client = None
        recovery_id = f"cgj_{uuid.uuid4()}"
        self.insert_job(
            job_id=recovery_id,
            operation="session.send",
            status="running",
            phase="submitting",
            conversation_id=self.CONVERSATION_ID,
        )
        self.client = self.make_client()
        with self.client._connect() as conn:
            recovered = conn.execute("SELECT status, outcome_unknown FROM chatgpt_jobs WHERE job_id=?", (recovery_id,)).fetchone()
        self.assertEqual(recovered["status"], "failed")
        self.assertEqual(recovered["outcome_unknown"], 1)
        self.assert_event(
            recovery_id,
            status="failed",
            error_code="OUTCOME_UNKNOWN",
            outcome_unknown=True,
            conversation_id=self.CONVERSATION_ID,
        )

    def test_prepare_runtime_copies_regular_credentials_without_symlinks(self):
        self.client._prepare_runtime()
        runtime_account = self.runtime_dir / "accounts" / "acct1"
        for filename in ("cookies.json", "access_token.txt"):
            credential = runtime_account / filename
            info = credential.lstat()
            self.assertTrue(stat.S_ISREG(info.st_mode))
            self.assertFalse(stat.S_ISLNK(info.st_mode))
            self.assertEqual(stat.S_IMODE(info.st_mode), 0o600)
            fd = os.open(credential, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                self.assertTrue(stat.S_ISREG(os.fstat(fd).st_mode))
            finally:
                os.close(fd)
            self.assertEqual(credential.read_bytes(), (self.accounts_dir / "acct1" / filename).read_bytes())


if __name__ == "__main__":
    unittest.main()
