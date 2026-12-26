"""End-to-end and lock-safety regression tests for per-conversation in-flight serialization."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
import threading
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


def _node(nid: str, parent: str | None, role: str, text: str, ctime: float) -> tuple[str, dict]:
    msg: dict = {"id": nid, "author": {"role": role}, "create_time": ctime, "content": {"content_type": "text", "parts": [text]}}
    if role == "assistant":
        msg.update(status="finished_successfully", end_turn=True, recipient="all")
    return nid, {"id": nid, "parent": parent, "children": [], "message": msg}


class ConvInflightE2ETests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "session_ops.sqlite3"
        self.accounts_dir, self.runtime_dir = self.root / "accounts", self.root / "runtime"
        self.accounts_dir.mkdir(parents=True, exist_ok=True)
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        (self.accounts_dir / "acct3").mkdir(parents=True, exist_ok=True)
        (self.accounts_dir / "acct3" / "access_token.txt").write_text("tok_acct3", encoding="utf-8")
        (self.accounts_dir / "acct3" / "cookies.json").write_text(
            json.dumps([{"name": "session", "value": "test-cookie", "domain": ".chatgpt.com"}]), encoding="utf-8"
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _make_client(self, *, enable_async_harvest: bool = False) -> ChatGPTDirectClient:
        c = ChatGPTDirectClient(
            self.db_path,
            repository_root=Path(__file__).resolve().parents[1],
            accounts_dir=self.accounts_dir,
            runtime_dir=self.runtime_dir,
            max_workers=2,
            allow_multi_worker=True,
            execution_mode="all",
            enable_async_harvest=enable_async_harvest,
        )
        c._harvest_account_min_interval_seconds = 0.0
        return c

    def _insert_job(self, *, job_id: str, conv_id: str, status: str, phase: str | None = None) -> None:
        ts = _now_iso()
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """INSERT INTO chatgpt_jobs(
                       job_id, tenant_id, principal_id, operation, idempotency_key,
                       status, conversation_id, requested_account, resolved_account,
                       created_at, started_at, phase, harvest_attempts
                   ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,0)""",
                (job_id, "t1", "p1", "session.send", str(uuid.uuid4()), status, conv_id, "acct3", "acct3" if status == "running" else None, ts, ts if status == "running" else None, phase),
            )

    def _get_job(self, job_id: str) -> sqlite3.Row:
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM chatgpt_jobs WHERE job_id=?", (job_id,)).fetchone()
            assert row is not None
            return row

    def test_dispatch_next_queued_session_send_respects_submitting_account_guard(self) -> None:
        c = self._make_client()
        conv_free, conv_other = "c2222222-2222-4222-8222-222222222222", "c3333333-3333-4333-8333-333333333333"
        try:
            c._store_owner(conv_free, "t1", "p1", "acct3")
            c._store_owner(conv_other, "t1", "p1", "acct3")
            self._insert_job(job_id="cgj_sub", conv_id=conv_other, status="running", phase="submitting")
            self._insert_job(job_id="cgj_wait", conv_id=conv_free, status="queued")
            with patch.object(c, "_dispatch_queued_work_item_job", return_value=True) as mock_disp:
                self.assertEqual(c._dispatch_next_queued_session_send(conv_free), 0)
            mock_disp.assert_not_called()
        finally:
            c.stop()

    def test_record_job_failure_releases_db_lock_before_dispatch_next(self) -> None:
        c = self._make_client()
        try:
            self._insert_job(job_id="cgj_fail", conv_id="c4444444-4444-4444-8444-444444444444", status="running", phase="submitting")
            held: list[bool] = []
            def fake_disp(cid: str) -> int:
                got: list[bool] = []
                def probe() -> None:
                    ok = c._db_lock.acquire(blocking=False)
                    got.append(ok)
                    if ok:
                        c._db_lock.release()
                t = threading.Thread(target=probe); t.start(); t.join(timeout=2.0)
                held.append(not got[0]); return 0
            with patch.object(c, "_dispatch_next_queued_session_send", side_effect=fake_disp):
                c._record_job_failure("cgj_fail", "UPSTREAM_ERROR", unknown=False)
            self.assertEqual(held, [False])
        finally:
            c.stop()

    def test_concurrent_session_sends_same_conv_serialize_end_to_end(self) -> None:
        c = self._make_client(enable_async_harvest=True)
        c._harvest_initial_delay_seconds = 0.0
        conv_id = "6b1d1dbf-e140-43ee-bc33-58f51dfab98b"
        c._store_owner(conv_id, "t1", "p1", "acct3")
        lock, send_log, uids, nodes, last_id, gate = threading.Lock(), [], [], {}, [None], threading.Event()

        def fake_send(api, cid, prompt_path):
            uid = str(uuid.uuid4())
            api.last_user_message_id, api.last_fast_submit_acked, api.last_status, api.last_failure_status = uid, True, 200, None
            txt = Path(prompt_path).read_text(encoding="utf-8")
            with lock:
                send_log.append(("send", txt)); uids.append(uid)
                k, v = _node(uid, last_id[0], "user", txt, time.time())
                nodes[k], last_id[0] = v, k
            return 200, None, SimpleNamespace(reply_complete=False, send_truncated=False)

        def fake_tail(cid, timeout=90):
            with lock:
                idx = len(uids)
                if idx == 1 and not gate.is_set():
                    return None, json.dumps({"mapping": dict(nodes)}), 200, None
                aid = f"asst_{idx}"
                if aid not in nodes:
                    rt = f"BOUND_REPLY_{idx}"
                    k, v = _node(aid, uids[-1], "assistant", rt, time.time() + idx)
                    nodes[k], last_id[0] = v, k
                    send_log.append(("harvest_ready", rt))
                raw = json.dumps({"mapping": dict(nodes)})
            return None, raw, 200, None

        fake_api = lambda account="acct3": SimpleNamespace(account=account, live_tail_once=fake_tail, last_status=200, last_failure_status=None, last_fast_submit_acked=False, last_user_message_id=None)
        try:
            with patch.object(c._cli, "ChatGPTAPI", side_effect=fake_api), patch.object(c._cli, "send_prompt", side_effect=fake_send), patch.object(c, "_active_accounts", return_value=["acct3"]), patch.object(c, "_load_rotation_state", return_value={"unavailable": {}}), patch.object(c, "_compute_harvest_backoff_seconds", return_value=0.05):
                j1 = c.enqueue(principal_id="p1", tenant_id="t1", operation="session.send", arguments={"conversation_id": conv_id, "prompt": "PROMPT_ONE"}, idempotency_key=str(uuid.uuid4()))
                dl = time.time() + 5.0
                while time.time() < dl and self._get_job(j1["job_id"])["phase"] != "harvesting":
                    time.sleep(0.02)
                self.assertEqual(self._get_job(j1["job_id"])["phase"], "harvesting")
                j2 = c.enqueue(principal_id="p1", tenant_id="t1", operation="session.send", arguments={"conversation_id": conv_id, "prompt": "PROMPT_TWO"}, idempotency_key=str(uuid.uuid4()))
                time.sleep(0.15)
                self.assertEqual(self._get_job(j2["job_id"])["status"], "queued")
                with lock:
                    self.assertEqual(len(uids), 1)
                gate.set()
                with c._db_lock, c._connect() as conn:
                    conn.execute("UPDATE chatgpt_jobs SET harvest_after=? WHERE job_id=?", (_now_iso(), j1["job_id"]))
                c._harvest_wakeup.set()
                dl = time.time() + 10.0
                while time.time() < dl and not (self._get_job(j1["job_id"])["status"] == "succeeded" and self._get_job(j2["job_id"])["status"] == "succeeded"):
                    time.sleep(0.05)
                r1, r2 = self._get_job(j1["job_id"]), self._get_job(j2["job_id"])
                self.assertEqual((r1["status"], r2["status"]), ("succeeded", "succeeded"))
                self.assertEqual(json.loads(r1["result_json"])["reply_sha256"], hashlib.sha256(b"BOUND_REPLY_1").hexdigest())
                self.assertEqual(json.loads(r2["result_json"])["reply_sha256"], hashlib.sha256(b"BOUND_REPLY_2").hexdigest())
                self.assertEqual(send_log, [("send", "PROMPT_ONE"), ("harvest_ready", "BOUND_REPLY_1"), ("send", "PROMPT_TWO"), ("harvest_ready", "BOUND_REPLY_2")])
        finally:
            c.stop()


if __name__ == "__main__":
    unittest.main()
