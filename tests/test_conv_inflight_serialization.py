"""Regression tests for per-conversation in-flight serialization and deferral guards."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
import uuid
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class ConvInflightSerializationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "session_ops.sqlite3"
        self.accounts_dir, self.runtime_dir = self.root / "accounts", self.root / "runtime"
        self.accounts_dir.mkdir(parents=True, exist_ok=True)
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        for acct in ("acct3", "acct4"):
            (self.accounts_dir / acct).mkdir(parents=True, exist_ok=True)
            (self.accounts_dir / acct / "access_token.txt").write_text(f"tok_{acct}", encoding="utf-8")
            (self.accounts_dir / acct / "cookies.json").write_text(
                json.dumps([{"name": "session", "value": "test-cookie", "domain": ".chatgpt.com"}]), encoding="utf-8"
            )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _make_client(self, *, execution_mode: str = "all") -> ChatGPTDirectClient:
        c = ChatGPTDirectClient(
            self.db_path,
            repository_root=Path(__file__).resolve().parents[1],
            accounts_dir=self.accounts_dir,
            runtime_dir=self.runtime_dir,
            max_workers=2,
            allow_multi_worker=True,
            execution_mode=execution_mode,
            enable_async_harvest=False,
        )
        c._harvest_account_min_interval_seconds = 0.0
        return c

    def _insert_job(self, *, job_id: str, conv_id: str, status: str, operation: str = "session.send", phase: str | None = None, account: str = "acct3", created_at: str | None = None) -> None:
        ts = created_at or _now_iso()
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """INSERT INTO chatgpt_jobs(
                       job_id, tenant_id, principal_id, operation, idempotency_key,
                       status, conversation_id, requested_account, resolved_account,
                       created_at, started_at, phase, harvest_attempts
                   ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,0)""",
                (job_id, "t1", "p1", operation, str(uuid.uuid4()), status, conv_id, account, account if status == "running" else None, ts, ts if status == "running" else None, phase),
            )

    def _get_job(self, job_id: str) -> sqlite3.Row:
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM chatgpt_jobs WHERE job_id=?", (job_id,)).fetchone()
            assert row is not None
            return row

    def test_claim_job_defers_second_session_send_while_first_is_running_or_harvesting(self) -> None:
        c = self._make_client()
        conv_a, conv_b = "6b1d1dbf-e140-43ee-bc33-58f51dfab98b", "7c2e2ecf-e140-43ee-bc33-58f51dfab98c"
        c._store_owner(conv_a, "t1", "p1", "acct3")
        c._store_owner(conv_b, "t1", "p1", "acct3")
        try:
            self._insert_job(job_id="cgj_first", conv_id=conv_a, status="running", phase="harvesting")
            self._insert_job(job_id="cgj_second", conv_id=conv_a, status="queued")
            self._insert_job(job_id="cgj_other", conv_id=conv_b, status="queued")
            self.assertIsNone(c._claim_job("cgj_second"))
            self.assertEqual(self._get_job("cgj_second")["status"], "queued")
            with sqlite3.connect(self.db_path) as conn:
                self.assertIsNone(conn.execute("SELECT state FROM chatgpt_session_send_attempts WHERE job_id=?", ("cgj_second",)).fetchone())
            claimed_other = c._claim_job("cgj_other")
            self.assertIsNotNone(claimed_other)
            self.assertEqual(claimed_other["status"], "running")
            with sqlite3.connect(self.db_path) as conn:
                conn.execute("UPDATE chatgpt_jobs SET status='succeeded', phase='completed' WHERE job_id='cgj_first'")
            claimed_second = c._claim_job("cgj_second")
            self.assertIsNotNone(claimed_second)
            self.assertEqual(claimed_second["status"], "running")
        finally:
            c.stop()

    def test_claim_job_preserves_outcome_unknown_no_replay_when_conv_busy(self) -> None:
        c = self._make_client()
        conv_a = "6b1d1dbf-e140-43ee-bc33-58f51dfab98b"
        c._store_owner(conv_a, "t1", "p1", "acct3")
        try:
            self._insert_job(job_id="cgj_busy", conv_id=conv_a, status="running", phase="harvesting")
            self._insert_job(job_id="cgj_armed", conv_id=conv_a, status="queued")
            with sqlite3.connect(self.db_path) as conn:
                conn.execute(
                    "INSERT INTO chatgpt_session_send_attempts(job_id,attempt_id,idempotency_key,state,created_at,updated_at) VALUES(?,?,?,'DISPATCH_ARMED',?,?)",
                    ("cgj_armed", "ssa_" + uuid.uuid4().hex, "ik", _now_iso(), _now_iso()),
                )
            self.assertIsNone(c._claim_job("cgj_armed"))
            row = self._get_job("cgj_armed")
            self.assertEqual((row["status"], row["outcome_unknown"], json.loads(row["error_json"])["code"]), ("failed", 1, "RECONCILIATION_BLOCKED"))
        finally:
            c.stop()

    def test_dispatch_queued_jobs_skips_busy_conv_and_serializes_same_conv_batch(self) -> None:
        c = self._make_client(execution_mode="worker")
        conv_busy, conv_idle = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"
        c._store_owner(conv_busy, "t1", "p1", "acct3")
        c._store_owner(conv_idle, "t1", "p1", "acct4")
        try:
            self._insert_job(job_id="cgj_busy_run", conv_id=conv_busy, status="running", phase="harvesting", created_at="2026-12-12T10:11:00Z")
            self._insert_job(job_id="cgj_busy_q", conv_id=conv_busy, status="queued", created_at="2026-12-12T10:12:00Z")
            self._insert_job(job_id="cgj_idle_q1", conv_id=conv_idle, status="queued", account="acct4", created_at="2026-12-12T10:12:01Z")
            self._insert_job(job_id="cgj_idle_q2", conv_id=conv_idle, status="queued", account="acct4", created_at="2026-12-12T10:12:02Z")
            dispatched: list[str] = []
            with patch.object(c, "_dispatch_queued_work_item_job", side_effect=lambda jid: dispatched.append(jid) or True):
                count = c._dispatch_queued_jobs()
            self.assertEqual((count, dispatched), (1, ["cgj_idle_q1"]))
        finally:
            c.stop()

    def test_execute_job_non_conv_busy_deferral_does_not_redispatch_spin_loop(self) -> None:
        c = self._make_client()
        try:
            self._insert_job(job_id="cgj_non_busy", conv_id="c1111111-1111-4111-8111-111111111111", status="queued")
            with patch.object(c, "_claim_job", return_value=None), patch.object(c, "_maybe_redispatch_deferred_session_send") as mock_rd:
                c._execute_job("cgj_non_busy")
            mock_rd.assert_not_called()
        finally:
            c.stop()

    def test_work_item_submit_blocks_session_send_and_wakes_on_failure(self) -> None:
        c = self._make_client()
        conv_id = "c5555555-5555-4555-8555-555555555555"
        try:
            self._insert_job(job_id="cgj_wi", conv_id=conv_id, operation="work_item.submit.v1", status="running", phase="harvesting")
            self._insert_job(job_id="cgj_s", conv_id=conv_id, operation="session.send", status="queued")
            self.assertIsNone(c._claim_job("cgj_s"))
            with patch.object(c, "_dispatch_next_queued_session_send", return_value=1) as mock_wake:
                c._terminate_harvest_timeout(self._get_job("cgj_wi"), attempts=5, elapsed_seconds=1801.0)
            mock_wake.assert_called_once_with(conv_id)
            claimed = c._claim_job("cgj_s")
            self.assertIsNotNone(claimed)
            self.assertEqual(claimed["job_id"], "cgj_s")
        finally:
            c.stop()


if __name__ == "__main__":
    unittest.main()
