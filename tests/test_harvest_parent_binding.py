"""Regression tests for user_message_id parent-chain reply binding in async_harvest."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
import time
import unittest
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _make_node(
    node_id: str,
    *,
    parent: str | None,
    role: str,
    text: str,
    create_time: float,
    status: str = "finished_successfully",
    end_turn: bool | None = True,
    recipient: str = "all",
    content_type: str = "text",
    msg_id: str | None = None,
) -> tuple[str, dict]:
    content = (
        {"content_type": content_type, "text": text}
        if content_type == "code"
        else {"content_type": content_type, "parts": [text] if text else []}
    )
    msg: dict = {"id": msg_id or node_id, "author": {"role": role}, "create_time": create_time, "content": content}
    if role == "assistant":
        msg.update(status=status, end_turn=end_turn, recipient=recipient)
    return node_id, {"id": node_id, "parent": parent, "children": [], "message": msg}


class HarvestParentBindingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "session_ops.sqlite3"
        self.accounts_dir = self.root / "accounts"
        self.runtime_dir = self.root / "runtime"
        self.accounts_dir.mkdir(parents=True, exist_ok=True)
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        (self.accounts_dir / "acct3").mkdir(parents=True, exist_ok=True)
        (self.accounts_dir / "acct3" / "access_token.txt").write_text("tok_acct3", encoding="utf-8")
        (self.accounts_dir / "acct3" / "cookies.json").write_text(
            json.dumps([{"name": "session", "value": "test-cookie", "domain": ".chatgpt.com"}]),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _make_client(self) -> ChatGPTDirectClient:
        client = ChatGPTDirectClient(
            self.db_path,
            repository_root=Path(__file__).resolve().parents[1],
            accounts_dir=self.accounts_dir,
            runtime_dir=self.runtime_dir,
            max_workers=1,
            execution_mode="all",
            enable_async_harvest=False,
        )
        client._harvest_account_min_interval_seconds = 0.0
        return client

    def _insert_job(self, *, job_id: str, conv_id: str, submitted_at: str, user_message_id: str | None) -> None:
        ts = _now_iso()
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """INSERT INTO chatgpt_jobs(
                       job_id, tenant_id, principal_id, operation, idempotency_key,
                       status, conversation_id, requested_account, resolved_account,
                       created_at, started_at, phase, submitted_at, base_asst_count,
                       user_message_id, harvest_attempts
                   ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0)""",
                (
                    job_id, "t1", "p1", "session.send", str(uuid.uuid4()),
                    "running", conv_id, "acct3", "acct3", ts, ts,
                    "harvesting", submitted_at, 0, user_message_id,
                ),
            )

    def _get_job(self, job_id: str) -> sqlite3.Row:
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM chatgpt_jobs WHERE job_id=?", (job_id,)).fetchone()
            assert row is not None
            return row

    def _fake_api(self, raw_seq: list[str]):
        def _factory(account="acct3"):
            raw = raw_seq.pop(0) if len(raw_seq) > 1 else raw_seq[0]
            return SimpleNamespace(
                account=account,
                live_tail_once=lambda cid, timeout=90: (None, raw, 200, None),
                last_status=200,
                last_failure_status=None,
            )
        return _factory

    def test_harvest_binds_reply_by_user_message_id_and_refuses_cross_contamination(self) -> None:
        client = self._make_client()
        conv_id = "6b1d1dbf-e140-43ee-bc33-58f51dfab98b"
        client._store_owner(conv_id, "t1", "p1", "acct3")
        u1, u2 = str(uuid.uuid4()), str(uuid.uuid4())
        a1_text = "AIMBA-RELEASE-TRAIN DIFF " + ("x" * 500)
        a2_text = "UNRELATED AMBA PR REVIEW VERDICT: APPROVE"
        now_ep = time.time()
        sub_iso = datetime.fromtimestamp(now_ep - 30.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        try:
            self._insert_job(job_id="cgj_job2", conv_id=conv_id, submitted_at=sub_iso, user_message_id=u2)
            snap_in_progress = json.dumps({"mapping": dict([
                _make_node(u1, parent=None, role="user", text="prompt 1", create_time=now_ep - 60.0),
                _make_node("asst_1", parent=u1, role="assistant", text=a1_text, create_time=now_ep - 5.0),
                _make_node(u2, parent="asst_1", role="user", text="prompt 2", create_time=now_ep - 30.0),
                _make_node("asst_2_stream", parent=u2, role="assistant", text="partial...", create_time=now_ep - 2.0, status="in_progress", end_turn=False),
            ])})
            snap_done = json.dumps({"mapping": dict([
                _make_node(u1, parent=None, role="user", text="prompt 1", create_time=now_ep - 60.0),
                _make_node("asst_1", parent=u1, role="assistant", text=a1_text, create_time=now_ep - 5.0),
                _make_node(u2, parent="asst_1", role="user", text="prompt 2", create_time=now_ep - 30.0),
                _make_node("asst_2_thought", parent=u2, role="assistant", text="thinking", create_time=now_ep - 4.0, end_turn=False, content_type="thoughts"),
                _make_node("asst_2_tool", parent="asst_2_thought", role="assistant", text="print(1)", create_time=now_ep - 3.0, end_turn=False, recipient="python", content_type="code"),
                _make_node("asst_2_final", parent="asst_2_tool", role="assistant", text=a2_text, create_time=now_ep - 1.0),
            ])})
            with patch.object(client._cli, "ChatGPTAPI", side_effect=self._fake_api([snap_in_progress, snap_done])):
                client._harvest_one(self._get_job("cgj_job2"))
                mid = self._get_job("cgj_job2")
                self.assertEqual(mid["status"], "running")
                self.assertEqual(mid["phase"], "harvesting")
                client._harvest_one(mid)
                done = self._get_job("cgj_job2")
                self.assertEqual(done["status"], "succeeded")
                res = json.loads(done["result_json"])
                self.assertEqual(res["response_chars"], len(a2_text))
                self.assertEqual(res["reply_sha256"], hashlib.sha256(a2_text.encode("utf-8")).hexdigest())
        finally:
            client.stop()

    def test_harvest_does_not_leak_later_turn_reply_into_earlier_job(self) -> None:
        client = self._make_client()
        conv_id = "6b1d1dbf-e140-43ee-bc33-58f51dfab98b"
        client._store_owner(conv_id, "t1", "p1", "acct3")
        u1, u2 = str(uuid.uuid4()), str(uuid.uuid4())
        a1_text, a2_text = "REPLY FOR TURN 1 ONLY", "REPLY FOR TURN 2 ONLY"
        now_ep = time.time()
        raw_both = json.dumps({"mapping": dict([
            _make_node(u1, parent=None, role="user", text="p1", create_time=now_ep - 40.0),
            _make_node("asst_1", parent=u1, role="assistant", text=a1_text, create_time=now_ep - 30.0),
            _make_node(u2, parent="asst_1", role="user", text="p2", create_time=now_ep - 20.0),
            _make_node("asst_2", parent=u2, role="assistant", text=a2_text, create_time=now_ep - 10.0),
        ])})
        try:
            self._insert_job(job_id="cgj_turn1", conv_id=conv_id, submitted_at=_now_iso(), user_message_id=u1)
            with patch.object(client._cli, "ChatGPTAPI", side_effect=self._fake_api([raw_both])):
                client._harvest_one(self._get_job("cgj_turn1"))
            row1 = self._get_job("cgj_turn1")
            self.assertEqual(row1["status"], "succeeded")
            self.assertEqual(json.loads(row1["result_json"])["reply_sha256"], hashlib.sha256(a1_text.encode("utf-8")).hexdigest())
        finally:
            client.stop()

    def test_harvest_waits_when_user_message_id_absent_from_mapping(self) -> None:
        client = self._make_client()
        conv_id = "6b1d1dbf-e140-43ee-bc33-58f51dfab98b"
        client._store_owner(conv_id, "t1", "p1", "acct3")
        now_ep = time.time()
        raw_other = json.dumps({"mapping": dict([
            _make_node(str(uuid.uuid4()), parent=None, role="user", text="other", create_time=now_ep - 5.0),
            _make_node("asst_other", parent="nonexistent", role="assistant", text="OTHER REPLY", create_time=now_ep - 1.0),
        ])})
        try:
            self._insert_job(job_id="cgj_missing_user", conv_id=conv_id, submitted_at=_now_iso(), user_message_id=str(uuid.uuid4()))
            with patch.object(client._cli, "ChatGPTAPI", side_effect=self._fake_api([raw_other])):
                client._harvest_one(self._get_job("cgj_missing_user"))
            row = self._get_job("cgj_missing_user")
            self.assertEqual(row["status"], "running")
            self.assertEqual(row["phase"], "harvesting")
        finally:
            client.stop()

    def test_extract_reply_prefers_current_node_accepts_end_turn_none_and_logs_missing_user(self) -> None:
        client = self._make_client()
        try:
            uid = str(uuid.uuid4())
            k_u, v_u = _make_node(uid, parent=None, role="user", text="Prompt", create_time=100.0)
            k_act, v_act = _make_node("asst_active", parent=uid, role="assistant", text="ACTIVE_BRANCH_REPLY", create_time=101.0, end_turn=None)
            k_st, v_st = _make_node("asst_stale", parent=uid, role="assistant", text="OFF_BRANCH_NEWER_REPLY", create_time=200.0)
            raw = json.dumps({"current_node": k_act, "mapping": {k_u: v_u, k_act: v_act, k_st: v_st}})
            match, complete = client._extract_completed_assistant_reply_for_user_message(raw, uid)
            self.assertTrue(complete)
            self.assertIsNotNone(match)
            self.assertEqual(match[1], "ACTIVE_BRANCH_REPLY")

            v_act["message"]["end_turn"] = False
            raw_false = json.dumps({"current_node": k_act, "mapping": {k_u: v_u, k_act: v_act}})
            match_false, _ = client._extract_completed_assistant_reply_for_user_message(raw_false, uid, require_complete=False)
            self.assertIsNone(match_false)

            with self.assertLogs("src.session_ops.chatgpt_direct_client", level="WARNING") as logs:
                missing, _ = client._extract_completed_assistant_reply_for_user_message(raw, str(uuid.uuid4()), require_complete=False)
            self.assertIsNone(missing)
            self.assertTrue(any("chatgpt_harvest_user_node_missing" in e for e in logs.output))
        finally:
            client.stop()


if __name__ == "__main__":
    unittest.main()
