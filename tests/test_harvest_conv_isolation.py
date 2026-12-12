"""Regression tests for P0 so-mcp async_harvest cross-contamination fix.

Verifies:
1. Per-conversation_id serialization of in-flight session.send jobs in
   _claim_job() and _dispatch_queued_jobs(), with automatic wake-up when
   the blocking job reaches a terminal state (and preservation of
   OUTCOME_UNKNOWN / RECONCILIATION_BLOCKED no-replay invariants).
2. Parent-message (user_message_id) reply binding in HarvestMemoryMixin so
   _harvest_one() extracts only the completed assistant reply descending
   directly from the job's submitted user_message_id (with no intervening
   user turn), preventing cross-contamination across turns while preserving
   legacy fallback when user_message_id is NULL.
"""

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


def _make_node(
    node_id: str,
    *,
    parent: str | None,
    role: str,
    text: str,
    create_time: float,
    status: str = "finished_successfully",
    end_turn: bool = True,
    recipient: str = "all",
    content_type: str = "text",
    msg_id: str | None = None,
) -> tuple[str, dict]:
    content = (
        {"content_type": content_type, "text": text}
        if content_type == "code"
        else {"content_type": content_type, "parts": [text] if text else []}
    )
    msg: dict = {
        "id": msg_id or node_id,
        "author": {"role": role},
        "create_time": create_time,
        "content": content,
    }
    if role == "assistant":
        msg["status"] = status
        msg["end_turn"] = end_turn
        msg["recipient"] = recipient
    return node_id, {
        "id": node_id,
        "parent": parent,
        "children": [],
        "message": msg,
    }


class HarvestConvIsolationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "session_ops.sqlite3"
        self.accounts_dir = self.root / "accounts"
        self.runtime_dir = self.root / "runtime"
        self.accounts_dir.mkdir(parents=True, exist_ok=True)
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        for acct in ("acct3", "acct4"):
            (self.accounts_dir / acct).mkdir(parents=True, exist_ok=True)
            (self.accounts_dir / acct / "access_token.txt").write_text(f"tok_{acct}", encoding="utf-8")
            (self.accounts_dir / acct / "cookies.json").write_text(
                json.dumps([{"name": "session", "value": "test-cookie", "domain": ".chatgpt.com"}]),
                encoding="utf-8",
            )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _make_client(
        self,
        *,
        execution_mode: str = "all",
        enable_async_harvest: bool = False,
        max_workers: int = 2,
    ) -> ChatGPTDirectClient:
        client = ChatGPTDirectClient(
            self.db_path,
            repository_root=Path(__file__).resolve().parents[1],
            accounts_dir=self.accounts_dir,
            runtime_dir=self.runtime_dir,
            max_workers=max_workers,
            allow_multi_worker=max_workers > 1,
            execution_mode=execution_mode,
            enable_async_harvest=enable_async_harvest,
        )
        client._harvest_account_min_interval_seconds = 0.0
        return client

    def _insert_job(
        self,
        *,
        job_id: str,
        conv_id: str,
        status: str,
        operation: str = "session.send",
        phase: str | None = None,
        account: str = "acct3",
        created_at: str | None = None,
        started_at: str | None = None,
        submitted_at: str | None = None,
        base_asst_count: int | None = None,
        user_message_id: str | None = None,
    ) -> None:
        ts = created_at or _now_iso()
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """INSERT INTO chatgpt_jobs(
                       job_id, tenant_id, principal_id, operation, idempotency_key,
                       status, conversation_id, requested_account, resolved_account,
                       created_at, started_at, phase, submitted_at, base_asst_count,
                       user_message_id, harvest_attempts
                   ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0)""",
                (
                    job_id,
                    "t1",
                    "p1",
                    operation,
                    str(uuid.uuid4()),
                    status,
                    conv_id,
                    account,
                    account if status == "running" else None,
                    ts,
                    started_at or (ts if status == "running" else None),
                    phase,
                    submitted_at,
                    base_asst_count,
                    user_message_id,
                ),
            )

    def _get_job(self, job_id: str) -> sqlite3.Row:
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM chatgpt_jobs WHERE job_id=?", (job_id,)
            ).fetchone()
            assert row is not None
            return row

    def test_claim_job_defers_second_session_send_while_first_is_running_or_harvesting(self) -> None:
        client = self._make_client(enable_async_harvest=False)
        conv_a = "6b1d1dbf-e140-43ee-bc33-58f51dfab98b"
        conv_b = "7c2e2ecf-e140-43ee-bc33-58f51dfab98c"
        client._store_owner(conv_a, "t1", "p1", "acct3")
        client._store_owner(conv_b, "t1", "p1", "acct3")
        try:
            self._insert_job(
                job_id="cgj_first_harvesting",
                conv_id=conv_a,
                status="running",
                phase="harvesting",
            )
            self._insert_job(
                job_id="cgj_second_queued",
                conv_id=conv_a,
                status="queued",
            )
            self._insert_job(
                job_id="cgj_other_conv_queued",
                conv_id=conv_b,
                status="queued",
            )

            # Second send on conv_a MUST be deferred while first is harvesting.
            self.assertIsNone(client._claim_job("cgj_second_queued"))
            second = self._get_job("cgj_second_queued")
            self.assertEqual(second["status"], "queued")
            with sqlite3.connect(self.db_path) as conn:
                attempt = conn.execute(
                    "SELECT state FROM chatgpt_session_send_attempts WHERE job_id=?",
                    ("cgj_second_queued",),
                ).fetchone()
            self.assertIsNone(attempt)

            # Unrelated conv_b MUST NOT be blocked by conv_a.
            claimed_other = client._claim_job("cgj_other_conv_queued")
            self.assertIsNotNone(claimed_other)
            self.assertEqual(claimed_other["status"], "running")

            # Once first completes, second can be claimed normally.
            with sqlite3.connect(self.db_path) as conn:
                conn.execute(
                    "UPDATE chatgpt_jobs SET status='succeeded', phase='completed' WHERE job_id=?",
                    ("cgj_first_harvesting",),
                )
            claimed_second = client._claim_job("cgj_second_queued")
            self.assertIsNotNone(claimed_second)
            self.assertEqual(claimed_second["status"], "running")
        finally:
            client.stop()

    def test_claim_job_preserves_outcome_unknown_no_replay_when_conv_busy(self) -> None:
        client = self._make_client(enable_async_harvest=False)
        conv_a = "6b1d1dbf-e140-43ee-bc33-58f51dfab98b"
        client._store_owner(conv_a, "t1", "p1", "acct3")
        try:
            self._insert_job(
                job_id="cgj_busy",
                conv_id=conv_a,
                status="running",
                phase="harvesting",
            )
            self._insert_job(
                job_id="cgj_armed_replay",
                conv_id=conv_a,
                status="queued",
            )
            with sqlite3.connect(self.db_path) as conn:
                conn.execute(
                    "INSERT INTO chatgpt_session_send_attempts"
                    "(job_id,attempt_id,idempotency_key,state,created_at,updated_at) "
                    "VALUES(?,?,?,'DISPATCH_ARMED',?,?)",
                    ("cgj_armed_replay", "ssa_" + uuid.uuid4().hex, "ik", _now_iso(), _now_iso()),
                )

            # Even though conv_a is busy, an already DISPATCH_ARMED job must be
            # fail-closed as RECONCILIATION_BLOCKED and never deferred for replay.
            self.assertIsNone(client._claim_job("cgj_armed_replay"))
            row = self._get_job("cgj_armed_replay")
            self.assertEqual(row["status"], "failed")
            self.assertEqual(row["outcome_unknown"], 1)
            self.assertEqual(json.loads(row["error_json"])["code"], "RECONCILIATION_BLOCKED")
        finally:
            client.stop()

    def test_dispatch_queued_jobs_skips_busy_conv_and_serializes_same_conv_batch(self) -> None:
        client = self._make_client(execution_mode="worker", enable_async_harvest=False)
        conv_busy = "11111111-1111-4111-8111-111111111111"
        conv_idle = "22222222-2222-4222-8222-222222222222"
        client._store_owner(conv_busy, "t1", "p1", "acct3")
        client._store_owner(conv_idle, "t1", "p1", "acct4")
        try:
            self._insert_job(
                job_id="cgj_busy_running",
                conv_id=conv_busy,
                status="running",
                phase="harvesting",
                account="acct3",
                created_at="2026-12-12T10:11:00Z",
            )
            self._insert_job(
                job_id="cgj_busy_queued",
                conv_id=conv_busy,
                status="queued",
                account="acct3",
                created_at="2026-12-12T10:12:00Z",
            )
            self._insert_job(
                job_id="cgj_idle_q1",
                conv_id=conv_idle,
                status="queued",
                account="acct4",
                created_at="2026-12-12T10:12:01Z",
            )
            self._insert_job(
                job_id="cgj_idle_q2",
                conv_id=conv_idle,
                status="queued",
                account="acct4",
                created_at="2026-12-12T10:12:02Z",
            )

            dispatched: list[str] = []
            with patch.object(
                client,
                "_dispatch_queued_work_item_job",
                side_effect=lambda jid: dispatched.append(jid) or True,
            ):
                count = client._dispatch_queued_jobs()

            self.assertEqual(count, 1)
            self.assertEqual(dispatched, ["cgj_idle_q1"])
        finally:
            client.stop()

    def test_harvest_binds_reply_by_user_message_id_and_refuses_cross_contamination(self) -> None:
        client = self._make_client(enable_async_harvest=False)
        conv_id = "6b1d1dbf-e140-43ee-bc33-58f51dfab98b"
        client._store_owner(conv_id, "t1", "p1", "acct3")

        user_1 = str(uuid.uuid4())
        user_2 = str(uuid.uuid4())
        asst_1_text = "AIMBA-RELEASE-TRAIN DIFF " + ("x" * 500)
        asst_2_text = "UNRELATED AMBA PR REVIEW VERDICT: APPROVE"
        now_ep = time.time()
        sub_iso = datetime.fromtimestamp(now_ep - 30.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        try:
            self._insert_job(
                job_id="cgj_job2",
                conv_id=conv_id,
                status="running",
                phase="harvesting",
                submitted_at=sub_iso,
                base_asst_count=0,
                user_message_id=user_2,
            )

            # Snapshot 1: Job 1's assistant reply is complete (and newer than
            # Job 2's submitted_at!), while Job 2's assistant reply is still
            # in_progress. Under the old code, Job 2 blindly harvested asst_1!
            snap_in_progress = json.dumps({
                "mapping": dict([
                    _make_node(user_1, parent=None, role="user", text="prompt 1", create_time=now_ep - 60.0),
                    _make_node("asst_1", parent=user_1, role="assistant", text=asst_1_text, create_time=now_ep - 5.0),
                    _make_node(user_2, parent="asst_1", role="user", text="prompt 2", create_time=now_ep - 30.0),
                    _make_node(
                        "asst_2_stream",
                        parent=user_2,
                        role="assistant",
                        text="partial...",
                        create_time=now_ep - 2.0,
                        status="in_progress",
                        end_turn=False,
                    ),
                ])
            })

            # Snapshot 2: Job 2's assistant reply completes after intermediate
            # thoughts + tool call nodes descending from user_2.
            snap_done = json.dumps({
                "mapping": dict([
                    _make_node(user_1, parent=None, role="user", text="prompt 1", create_time=now_ep - 60.0),
                    _make_node("asst_1", parent=user_1, role="assistant", text=asst_1_text, create_time=now_ep - 5.0),
                    _make_node(user_2, parent="asst_1", role="user", text="prompt 2", create_time=now_ep - 30.0),
                    _make_node(
                        "asst_2_thought",
                        parent=user_2,
                        role="assistant",
                        text="thinking",
                        create_time=now_ep - 4.0,
                        status="finished_successfully",
                        end_turn=False,
                        content_type="thoughts",
                    ),
                    _make_node(
                        "asst_2_tool",
                        parent="asst_2_thought",
                        role="assistant",
                        text="print(1)",
                        create_time=now_ep - 3.0,
                        status="finished_successfully",
                        end_turn=False,
                        recipient="python",
                        content_type="code",
                    ),
                    _make_node(
                        "asst_2_final",
                        parent="asst_2_tool",
                        role="assistant",
                        text=asst_2_text,
                        create_time=now_ep - 1.0,
                        status="finished_successfully",
                        end_turn=True,
                        recipient="all",
                    ),
                ])
            })

            snapshots = [snap_in_progress, snap_done]

            def fake_api(account="acct3"):
                raw = snapshots.pop(0)
                return SimpleNamespace(
                    account=account,
                    live_tail_once=lambda cid, timeout=90: (None, raw, 200, None),
                    last_status=200,
                    last_failure_status=None,
                )

            with patch.object(client._cli, "ChatGPTAPI", side_effect=fake_api):
                # Poll 1: MUST NOT cross-contaminate with asst_1!
                client._harvest_one(self._get_job("cgj_job2"))
                mid = self._get_job("cgj_job2")
                self.assertEqual(mid["status"], "running")
                self.assertEqual(mid["phase"], "harvesting")

                # Poll 2: MUST capture asst_2_text and match its exact SHA-256.
                client._harvest_one(mid)
                done = self._get_job("cgj_job2")
                self.assertEqual(done["status"], "succeeded")
                res = json.loads(done["result_json"])
                self.assertEqual(res["response_chars"], len(asst_2_text))
                self.assertEqual(
                    res["reply_sha256"],
                    hashlib.sha256(asst_2_text.encode("utf-8")).hexdigest(),
                )
        finally:
            client.stop()

    def test_harvest_does_not_leak_later_turn_reply_into_earlier_job(self) -> None:
        client = self._make_client(enable_async_harvest=False)
        conv_id = "6b1d1dbf-e140-43ee-bc33-58f51dfab98b"
        client._store_owner(conv_id, "t1", "p1", "acct3")

        user_1 = str(uuid.uuid4())
        user_2 = str(uuid.uuid4())
        asst_1_text = "REPLY FOR TURN 1 ONLY"
        asst_2_text = "REPLY FOR TURN 2 ONLY"
        now_ep = time.time()

        raw_both = json.dumps({
            "mapping": dict([
                _make_node(user_1, parent=None, role="user", text="p1", create_time=now_ep - 40.0),
                _make_node("asst_1", parent=user_1, role="assistant", text=asst_1_text, create_time=now_ep - 30.0),
                _make_node(user_2, parent="asst_1", role="user", text="p2", create_time=now_ep - 20.0),
                _make_node("asst_2", parent=user_2, role="assistant", text=asst_2_text, create_time=now_ep - 10.0),
            ])
        })

        try:
            self._insert_job(
                job_id="cgj_turn1",
                conv_id=conv_id,
                status="running",
                phase="harvesting",
                submitted_at=_now_iso(),
                base_asst_count=0,
                user_message_id=user_1,
            )

            def fake_api(account="acct3"):
                return SimpleNamespace(
                    account=account,
                    live_tail_once=lambda cid, timeout=90: (None, raw_both, 200, None),
                    last_status=200,
                    last_failure_status=None,
                )

            with patch.object(client._cli, "ChatGPTAPI", side_effect=fake_api):
                client._harvest_one(self._get_job("cgj_turn1"))

            row1 = self._get_job("cgj_turn1")
            self.assertEqual(row1["status"], "succeeded")
            res1 = json.loads(row1["result_json"])
            self.assertEqual(
                res1["reply_sha256"],
                hashlib.sha256(asst_1_text.encode("utf-8")).hexdigest(),
            )
        finally:
            client.stop()

    def test_harvest_waits_when_user_message_id_absent_from_mapping(self) -> None:
        client = self._make_client(enable_async_harvest=False)
        conv_id = "6b1d1dbf-e140-43ee-bc33-58f51dfab98b"
        client._store_owner(conv_id, "t1", "p1", "acct3")
        now_ep = time.time()
        raw_other = json.dumps({
            "mapping": dict([
                _make_node(str(uuid.uuid4()), parent=None, role="user", text="other", create_time=now_ep - 5.0),
                _make_node("asst_other", parent="nonexistent", role="assistant", text="OTHER REPLY", create_time=now_ep - 1.0),
            ])
        })
        try:
            self._insert_job(
                job_id="cgj_missing_user_node",
                conv_id=conv_id,
                status="running",
                phase="harvesting",
                submitted_at=_now_iso(),
                base_asst_count=0,
                user_message_id=str(uuid.uuid4()),
            )
            with patch.object(
                client._cli,
                "ChatGPTAPI",
                side_effect=lambda account="acct3": SimpleNamespace(
                    account=account,
                    live_tail_once=lambda cid, timeout=90: (None, raw_other, 200, None),
                    last_status=200,
                    last_failure_status=None,
                ),
            ):
                client._harvest_one(self._get_job("cgj_missing_user_node"))
            row = self._get_job("cgj_missing_user_node")
            self.assertEqual(row["status"], "running")
            self.assertEqual(row["phase"], "harvesting")
        finally:
            client.stop()

    def test_concurrent_session_sends_same_conv_serialize_end_to_end(self) -> None:
        conv_id = "6b1d1dbf-e140-43ee-bc33-58f51dfab98b"
        events_lock = threading.Lock()
        send_log: list[tuple[str, str]] = []
        submitted_user_ids: list[str] = []
        mapping_nodes: dict[str, dict] = {}
        last_node_id: list[str | None] = [None]
        job1_harvest_gate = threading.Event()

        def fake_send_prompt(api, cid, prompt_path):
            uid = str(uuid.uuid4())
            api.last_user_message_id = uid
            api.last_fast_submit_acked = True
            api.last_status = 200
            api.last_failure_status = None
            prompt_text = Path(prompt_path).read_text(encoding="utf-8")
            with events_lock:
                # Assert no previous turn is still unharvested when a new send executes!
                send_log.append(("send", prompt_text))
                submitted_user_ids.append(uid)
                now_ep = time.time()
                k_u, v_u = _make_node(uid, parent=last_node_id[0], role="user", text=prompt_text, create_time=now_ep)
                mapping_nodes[k_u] = v_u
                last_node_id[0] = k_u
            conv_obj = SimpleNamespace(reply_complete=False, send_truncated=False)
            return 200, None, conv_obj

        def fake_live_tail_once(cid, timeout=90):
            with events_lock:
                turn_idx = len(submitted_user_ids)
                if turn_idx == 1 and not job1_harvest_gate.is_set():
                    # Hold Turn 1 in harvesting briefly so Job 2 definitely attempts claim
                    return None, json.dumps({"mapping": dict(mapping_nodes)}), 200, None
                uid = submitted_user_ids[-1]
                asst_id = f"asst_turn_{turn_idx}"
                if asst_id not in mapping_nodes:
                    reply_text = f"BOUND_REPLY_{turn_idx}"
                    k_a, v_a = _make_node(
                        asst_id,
                        parent=uid,
                        role="assistant",
                        text=reply_text,
                        create_time=time.time() + turn_idx,
                    )
                    mapping_nodes[k_a] = v_a
                    last_node_id[0] = k_a
                    send_log.append(("harvest_ready", reply_text))
                raw = json.dumps({"mapping": dict(mapping_nodes)})
            return None, raw, 200, None

        def fake_api(account="acct3"):
            return SimpleNamespace(
                account=account,
                live_tail_once=fake_live_tail_once,
                last_status=200,
                last_failure_status=None,
                last_fast_submit_acked=False,
                last_user_message_id=None,
            )

        def fake_backoff(*_args, **_kwargs) -> float:
            return 0.05 if job1_harvest_gate.is_set() else 0.5

        with patch.object(
            ChatGPTDirectClient,
            "_probe_and_recover_auth_unavailable_accounts",
            return_value=[],
        ):
            client = self._make_client(enable_async_harvest=True, max_workers=2)
            client._harvest_initial_delay_seconds = 0.0
            client._harvest_account_min_interval_seconds = 0.0
            client._store_owner(conv_id, "t1", "p1", "acct3")
            try:
                with (
                    patch.object(client._cli, "ChatGPTAPI", side_effect=fake_api),
                    patch.object(client._cli, "send_prompt", side_effect=fake_send_prompt),
                    patch.object(client, "_active_accounts", return_value=["acct3"]),
                    patch.object(client, "_load_rotation_state", return_value={"unavailable": {}}),
                    patch.object(client, "_compute_harvest_backoff_seconds", side_effect=fake_backoff),
                ):
                    j1 = client.enqueue(
                        principal_id="p1",
                        tenant_id="t1",
                        operation="session.send",
                        arguments={"conversation_id": conv_id, "prompt": "PROMPT_ONE"},
                        idempotency_key=str(uuid.uuid4()),
                    )
                    # Wait until Job 1 is in harvesting before enqueuing Job 2
                    deadline = time.time() + 5.0
                    while time.time() < deadline:
                        if self._get_job(j1["job_id"])["phase"] == "harvesting":
                            break
                        time.sleep(0.02)
                    self.assertEqual(self._get_job(j1["job_id"])["phase"], "harvesting")

                    j2 = client.enqueue(
                        principal_id="p1",
                        tenant_id="t1",
                        operation="session.send",
                        arguments={"conversation_id": conv_id, "prompt": "PROMPT_TWO"},
                        idempotency_key=str(uuid.uuid4()),
                    )
                    # Give Job 2 time to attempt claim while Job 1 is still harvesting.
                    time.sleep(0.15)
                    self.assertEqual(self._get_job(j2["job_id"])["status"], "queued")
                    with events_lock:
                        self.assertEqual(len(submitted_user_ids), 1)

                    # Release Job 1's harvest -> Job 1 completes -> Job 2 automatically wakes & runs!
                    job1_harvest_gate.set()
                    with client._db_lock, client._connect() as conn:
                        conn.execute(
                            "UPDATE chatgpt_jobs SET harvest_after=? WHERE job_id=?",
                            ("2000-01-01T00:00:00Z", j1["job_id"]),
                        )
                    client._harvest_wakeup.set()

                    deadline = time.time() + 10.0
                    while time.time() < deadline:
                        r1 = self._get_job(j1["job_id"])
                        r2 = self._get_job(j2["job_id"])
                        if r1["status"] == "succeeded" and r2["status"] == "succeeded":
                            break
                        time.sleep(0.05)

                    r1 = self._get_job(j1["job_id"])
                    r2 = self._get_job(j2["job_id"])
                    self.assertEqual(r1["status"], "succeeded")
                    self.assertEqual(r2["status"], "succeeded")

                    res1 = json.loads(r1["result_json"])
                    res2 = json.loads(r2["result_json"])
                    self.assertEqual(
                        res1["reply_sha256"],
                        hashlib.sha256(b"BOUND_REPLY_1").hexdigest(),
                    )
                    self.assertEqual(
                        res2["reply_sha256"],
                        hashlib.sha256(b"BOUND_REPLY_2").hexdigest(),
                    )
                    # Strict serialization: Turn 1 send -> Turn 1 harvest -> Turn 2 send -> Turn 2 harvest
                    self.assertEqual(
                        send_log,
                        [
                            ("send", "PROMPT_ONE"),
                            ("harvest_ready", "BOUND_REPLY_1"),
                            ("send", "PROMPT_TWO"),
                            ("harvest_ready", "BOUND_REPLY_2"),
                        ],
                    )
            finally:
                client.stop()

    def test_execute_job_non_conv_busy_deferral_does_not_redispatch_spin_loop(self) -> None:
        client = self._make_client(enable_async_harvest=False)
        conv_id = "c1111111-1111-4111-8111-111111111111"
        try:
            self._insert_job(
                job_id="cgj_non_conv_busy_queued",
                conv_id=conv_id,
                status="queued",
                phase=None,
            )
            with (
                patch.object(client, "_claim_job", return_value=None),
                patch.object(
                    client, "_maybe_redispatch_deferred_session_send"
                ) as mock_redispatch,
            ):
                client._execute_job("cgj_non_conv_busy_queued")
            mock_redispatch.assert_not_called()
        finally:
            client.stop()

    def test_dispatch_next_queued_session_send_respects_submitting_account_guard(self) -> None:
        client = self._make_client(enable_async_harvest=False)
        conv_free = "c2222222-2222-4222-8222-222222222222"
        conv_other = "c3333333-3333-4333-8333-333333333333"
        try:
            client._store_owner(conv_free, "t1", "p1", "acct3")
            client._store_owner(conv_other, "t1", "p1", "acct3")
            self._insert_job(
                job_id="cgj_acct_submitting",
                conv_id=conv_other,
                status="running",
                phase="submitting",
                account="acct3",
            )
            self._insert_job(
                job_id="cgj_waiting_same_acct",
                conv_id=conv_free,
                status="queued",
                phase=None,
            )
            with patch.object(client, "_dispatch_queued_work_item_job", return_value=True) as mock_disp:
                count = client._dispatch_next_queued_session_send(conv_free)
            self.assertEqual(count, 0)
            mock_disp.assert_not_called()
        finally:
            client.stop()

    def test_record_job_failure_releases_db_lock_before_dispatch_next(self) -> None:
        client = self._make_client(enable_async_harvest=False)
        conv_id = "c4444444-4444-4444-8444-444444444444"
        try:
            self._insert_job(
                job_id="cgj_failing_send",
                conv_id=conv_id,
                status="running",
                phase="submitting",
                account="acct3",
            )
            lock_held_during_dispatch: list[bool] = []

            def fake_dispatch(cid: str) -> int:
                # Probe from a second thread whether _db_lock is still held.
                acquired = []

                def probe() -> None:
                    got = client._db_lock.acquire(blocking=False)
                    acquired.append(got)
                    if got:
                        client._db_lock.release()

                t = threading.Thread(target=probe)
                t.start()
                t.join(timeout=2.0)
                lock_held_during_dispatch.append(not acquired[0])
                return 0

            with patch.object(client, "_dispatch_next_queued_session_send", side_effect=fake_dispatch):
                client._record_job_failure("cgj_failing_send", "UPSTREAM_ERROR", unknown=False)
            self.assertEqual(lock_held_during_dispatch, [False])
        finally:
            client.stop()

    def test_work_item_submit_blocks_session_send_and_wakes_on_failure(self) -> None:
        client = self._make_client(enable_async_harvest=False)
        conv_id = "c5555555-5555-4555-8555-555555555555"
        try:
            self._insert_job(
                job_id="cgj_wi_running",
                conv_id=conv_id,
                operation="work_item.submit.v1",
                status="running",
                phase="harvesting",
                account="acct3",
            )
            self._insert_job(
                job_id="cgj_send_behind_wi",
                conv_id=conv_id,
                operation="session.send",
                status="queued",
                phase=None,
            )
            self.assertIsNone(client._claim_job("cgj_send_behind_wi"))
            with patch.object(client, "_dispatch_next_queued_session_send", return_value=1) as mock_wake:
                client._terminate_harvest_timeout(
                    self._get_job("cgj_wi_running"), attempts=5, elapsed_seconds=1801.0
                )
            mock_wake.assert_called_once_with(conv_id)
            claimed = client._claim_job("cgj_send_behind_wi")
            self.assertIsNotNone(claimed)
            self.assertEqual(claimed["job_id"], "cgj_send_behind_wi")
        finally:
            client.stop()

    def test_extract_reply_prefers_current_node_accepts_end_turn_none_and_logs_missing_user(self) -> None:
        client = self._make_client(enable_async_harvest=False)
        try:
            uid = str(uuid.uuid4())
            k_u, v_u = _make_node(uid, parent=None, role="user", text="Prompt", create_time=100.0)
            k_a_active, v_a_active = _make_node(
                "asst_active", parent=uid, role="assistant", text="ACTIVE_BRANCH_REPLY", create_time=101.0
            )
            v_a_active["message"]["end_turn"] = None
            k_a_stale, v_a_stale = _make_node(
                "asst_stale", parent=uid, role="assistant", text="OFF_BRANCH_NEWER_REPLY", create_time=200.0
            )
            raw = json.dumps({
                "current_node": k_a_active,
                "mapping": {k_u: v_u, k_a_active: v_a_active, k_a_stale: v_a_stale},
            })
            match, complete = client._extract_completed_assistant_reply_for_user_message(raw, uid)
            self.assertTrue(complete)
            self.assertIsNotNone(match)
            self.assertEqual(match[1], "ACTIVE_BRANCH_REPLY")

            # Explicit end_turn=False must still be rejected.
            v_a_active["message"]["end_turn"] = False
            raw_false = json.dumps({
                "current_node": k_a_active,
                "mapping": {k_u: v_u, k_a_active: v_a_active},
            })
            match_false, _ = client._extract_completed_assistant_reply_for_user_message(
                raw_false, uid, require_complete=False
            )
            self.assertIsNone(match_false)

            # Missing user_message_id emits structured warning log.
            with self.assertLogs("src.session_ops.chatgpt_direct_client", level="WARNING") as logs:
                missing_match, _ = client._extract_completed_assistant_reply_for_user_message(
                    raw, str(uuid.uuid4()), require_complete=False
                )
            self.assertIsNone(missing_match)
            self.assertTrue(
                any("chatgpt_harvest_user_node_missing" in entry for entry in logs.output)
            )
        finally:
            client.stop()


if __name__ == "__main__":
    unittest.main()
