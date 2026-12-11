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
            repository_root=Path(__file__).resolve().parents[1],
            accounts_dir=self.accounts_dir,
            runtime_dir=self.runtime_dir,
            max_workers=1,
            max_queue_size=9,
            enable_async_harvest=async_harvest,
            events_store=self.events,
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
                "SELECT event_id, event_key, tenant_id, principal_id, name, data_json, created_at FROM event_outbox ORDER BY created_at, event_id"
            ).fetchall()

    def assert_event(self, job_id, *, status, error_code=None, outcome_unknown=False, conversation_id=None):
        rows = self.event_rows()
        matching = [
            row for row in rows
            if row["event_key"] == f"chatgpt.job.terminal:{job_id}:1"
        ]
        self.assertEqual(len(matching), 1)
        event = matching[0]
        self.assertEqual(event["tenant_id"], "tenant-test")
        self.assertEqual(event["principal_id"], "principal-test")
        expected_name = {
            "succeeded": "chatgpt.job.completed",
            "failed": "chatgpt.job.failed",
            "cancelled": "chatgpt.job.cancelled",
        }[status]
        self.assertEqual(event["name"], expected_name)
        data = json.loads(event["data_json"])
        self.assertEqual(data["job_id"], job_id)
        self.assertEqual(data["status"], status)
        self.assertEqual(data["terminal_version"], 1)
        self.assertIs(data.get("outcome_unknown"), outcome_unknown)
        self.assertNotIn("source_conversation_ids", data)
        if error_code is None:
            self.assertNotIn("error_code", data)
        else:
            self.assertEqual(data["error_code"], error_code)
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
        self.assertEqual(data["summary"], "Job completed")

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
            mapping = {
                "u1": {"id": "u1", "parent": None, "children": ["a1"], "message": {"id": "u1", "author": {"role": "user"}, "content": {"parts": ["p1"]}}},
                "a1": {"id": "a1", "parent": "u1", "children": ["u2"], "message": {"id": "a1", "author": {"role": "assistant"}, "status": "finished_successfully", "end_turn": True, "recipient": "all", "content": {"parts": ["old 1"]}, "create_time": 1.0}},
                "u2": {"id": "u2", "parent": "a1", "children": ["a2"], "message": {"id": "u2", "author": {"role": "user"}, "content": {"parts": ["p2"]}}},
                "a2": {"id": "a2", "parent": "u2", "children": ["u3"] if state["poll"] > 1 else [], "message": {"id": "a2", "author": {"role": "assistant"}, "status": "finished_successfully", "end_turn": True, "recipient": "all", "content": {"parts": ["old 2"]}, "create_time": 2.0}},
            }
            cur = "a2"
            if state["poll"] > 1:
                mapping["u3"] = {"id": "u3", "parent": "a2", "children": ["a3"], "message": {"id": "u3", "author": {"role": "user"}, "content": {"parts": ["p3"]}}}
                mapping["a3"] = {"id": "a3", "parent": "u3", "children": [], "message": {"id": "a3", "author": {"role": "assistant"}, "status": "finished_successfully", "end_turn": True, "recipient": "all", "content": {"parts": ["new harvested reply"]}, "create_time": 3.0}}
                cur = "a3"
            return None, json.dumps({"mapping": mapping, "current_node": cur}), 200, None

        def fake_scan(_raw):
            if state["poll"] == 1:
                return [("a1", "assistant", "old 1"), ("a2", "assistant", "old 2")], True
            return [("a1", "assistant", "old 1"), ("a2", "assistant", "old 2"), ("a3", "assistant", "new harvested reply")], True

        api = SimpleNamespace(live_tail_once=fake_live_tail)
        self.client._harvest_account_min_interval_seconds = 0.0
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

    def test_rotation_primary_accepts_vault_validated_pool_with_runtime_symlinks(self):
        self.client._prepare_runtime()
        runtime_account = self.runtime_dir / "accounts" / "acct1"
        for filename in ("cookies.json", "access_token.txt"):
            self.assertTrue((runtime_account / filename).is_symlink())
        self.assertEqual(self.client._cli._rotation_primary(primary_pool=["acct1"]), ["acct1"])


if __name__ == "__main__":
    unittest.main()
