import json
import time
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from src.session_ops.chatgpt_direct_client import SessionOpsError
from src.session_ops.mcp_server import _ProtocolError, _project_job
from tests.test_so_mcp_p2_speed import ClientTestCase


def _iso_offset(seconds: float) -> str:
    return (
        datetime.now(timezone.utc) + timedelta(seconds=seconds)
    ).isoformat(timespec="seconds").replace("+00:00", "Z")


def _make_raw_mapping(messages: list[tuple[str, str, str]], *, base_ts: float = 1700000000.0) -> str:
    mapping = {}
    prev_mid = None
    for idx, (mid, role, text) in enumerate(messages):
        node = {
            "id": mid,
            "parent": prev_mid,
            "children": [],
            "message": {
                "id": mid,
                "author": {"role": role},
                "content": {"parts": [text]},
                "status": "finished_successfully",
                "end_turn": True,
                "create_time": base_ts + idx,
            },
        }
        if prev_mid is not None:
            mapping[prev_mid]["children"].append(mid)
        mapping[mid] = node
        prev_mid = mid
    return json.dumps({"mapping": mapping, "current_node": prev_mid})


class TestPRBReadIsolationAndStallDiagnostics(ClientTestCase):
    def setUp(self):
        super().setUp()
        self._extra_clients = []

    def tearDown(self):
        for c in reversed(self._extra_clients):
            try:
                c.stop()
            except Exception:
                pass
        super().tearDown()

    def _make_pair(self):
        worker = self.make_client(execution_mode="worker", enable_async_harvest=False)
        self._extra_clients.append(worker)
        gateway = self.make_client(execution_mode="gateway", enable_async_harvest=False)
        self._extra_clients.append(gateway)
        return worker, gateway

    def _seed_owner(self, client, conv_id: str, account: str = "acct1", tenant: str = "t1", principal: str = "p1"):
        client._store_owner(conv_id, tenant, principal, account)

    def _seed_running_harvest_job(self, client, job_id: str, conv_id: str, account: str = "acct1"):
        now_ts = _iso_offset(-10)
        with client._db_lock, client._connect() as conn:
            conn.execute(
                """INSERT INTO chatgpt_jobs(
                       job_id, tenant_id, principal_id, operation, idempotency_key,
                       status, conversation_id, requested_account, resolved_account,
                       created_at, started_at, phase, harvest_attempts, submitted_at, base_asst_count
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    job_id, "t1", "p1", "session.send", str(uuid.uuid4()),
                    "running", conv_id, account, account,
                    now_ts, now_ts, "harvesting", 0, now_ts, 0,
                ),
            )
            conn.execute(
                """INSERT INTO chatgpt_session_send_attempts(
                       job_id, attempt_id, idempotency_key, state, created_at, updated_at
                   ) VALUES(?,?,?,?,?,?)""",
                (job_id, f"att_{uuid.uuid4()}", str(uuid.uuid4()), "SUBMITTED", now_ts, now_ts),
            )

    def test_gateway_serves_fresh_snapshot_without_upstream_even_during_cooldown(self):
        worker, gateway = self._make_pair()
        conv_id = str(uuid.uuid4())
        job_id = f"cgj_{uuid.uuid4()}"
        self._seed_owner(worker, conv_id, "acct1")
        self._seed_running_harvest_job(worker, job_id, conv_id, "acct1")

        base_ts = float(int(time.time())) + 10.0
        raw = _make_raw_mapping([
            ("u1", "user", "hello"),
            ("a1", "assistant", "worker harvested reply " + ("漢" * 100)),
        ], base_ts=base_ts)
        fake_api = MagicMock()
        fake_api.live_tail_once.return_value = ("", raw, 200, "")

        with worker._connect() as conn:
            row = conn.execute("SELECT * FROM chatgpt_jobs WHERE job_id=?", (job_id,)).fetchone()

        with patch.object(worker._cli, "ChatGPTAPI", return_value=fake_api):
            worker._harvest_one(row)

        # Simulate account now in 429 cooldown and unavailable to gateway
        worker._record_harvest_rate_limit("acct1", retry_after=90.0)
        with (
            patch.object(gateway, "_active_accounts", return_value=set()),
            patch.object(gateway._cli, "ChatGPTAPI", side_effect=AssertionError("gateway must never call upstream")),
        ):
            page = gateway.read_session(
                principal_id="p1",
                tenant_id="t1",
                conversation_id=conv_id,
                limit=1,
            )

        self.assertEqual(len(page["messages"]), 1)
        self.assertEqual(page["messages"][0]["message_id"], str(base_ts + 1.0))
        self.assertIn("worker harvested reply", page["messages"][0]["content"])
        self.assertTrue(page["complete"])

    def test_gateway_in_flight_send_invalidates_stale_snapshot_and_routes_to_worker(self):
        worker, gateway = self._make_pair()
        worker._record_worker_heartbeat(force=True)
        conv_id = str(uuid.uuid4())
        self._seed_owner(worker, conv_id, "acct1")

        # Seed older snapshot S1
        with worker._db_lock, worker._connect() as conn:
            worker._upsert_conversation_snapshot_in_conn(
                conn,
                conversation_id=conv_id,
                tenant_id="t1",
                principal_id="p1",
                account="acct1",
                messages=[{"message_id": "a1", "role": "assistant", "content": "old S1", "created_at": None}],
                complete=True,
                source="harvest",
                source_job_id=f"cgj_{uuid.uuid4()}",
                captured_at=_iso_offset(-60),
            )
        # Seed an in-flight running job on this conversation -> S1 is now stale
        self._seed_running_harvest_job(worker, f"cgj_{uuid.uuid4()}", conv_id, "acct1")

        raw_s2 = _make_raw_mapping([
            ("a1", "assistant", "old S1"),
            ("u2", "user", "new prompt"),
            ("a2", "assistant", "fresh S2"),
        ])
        fake_api = MagicMock()
        fake_api.live_tail_once.return_value = ("", raw_s2, 200, "")

        orig_sleep = time.sleep
        refreshed = {"done": False}

        def pump_worker(_dt):
            if not refreshed["done"]:
                refreshed["done"] = True
                with (
                    patch.object(worker, "_active_accounts", return_value={"acct1"}),
                    patch.object(worker, "_get_harvest_pacing_until", return_value=0.0),
                    patch.object(worker._cli, "ChatGPTAPI", return_value=fake_api),
                ):
                    worker._process_snapshot_refresh_requests()
            orig_sleep(0.01)

        with (
            patch.object(gateway._cli, "ChatGPTAPI", side_effect=AssertionError("gateway must not call upstream")),
            patch("src.session_ops.chatgpt_direct_client.time.sleep", side_effect=pump_worker),
        ):
            page = gateway.read_session(
                principal_id="p1",
                tenant_id="t1",
                conversation_id=conv_id,
                limit=1,
                _refresh_timeout_seconds=5.0,
            )

        self.assertEqual(page["messages"][0]["message_id"], "1700000002.0")
        self.assertEqual(page["messages"][0]["content"], "fresh S2")

    def test_snapshot_monotonic_revision_accepts_regeneration_and_epoch_reset(self):
        client = self.make_client(execution_mode="all", enable_async_harvest=False)
        self._extra_clients.append(client)
        conv_id = str(uuid.uuid4())
        with client._db_lock, client._connect() as conn:
            client._upsert_conversation_snapshot_in_conn(
                conn,
                conversation_id=conv_id,
                tenant_id="t1",
                principal_id="p1",
                account="acct1",
                messages=[{"message_id": "a1", "role": "assistant", "content": "v1", "created_at": None}],
                complete=True,
                source="harvest",
            )
            client._upsert_conversation_snapshot_in_conn(
                conn,
                conversation_id=conv_id,
                tenant_id="t1",
                principal_id="p1",
                account="acct1",
                messages=[{"message_id": "a1", "role": "assistant", "content": "v2 regenerated", "created_at": None}],
                complete=True,
                source="refresh",
            )
            row1 = conn.execute(
                "SELECT snapshot_epoch, snapshot_seq, messages_json FROM chatgpt_conversation_snapshots WHERE conversation_id=?",
                (conv_id,),
            ).fetchone()
            self.assertEqual(row1["snapshot_epoch"], 1)
            self.assertEqual(row1["snapshot_seq"], 2)
            self.assertIn("v2 regenerated", row1["messages_json"])

            client._upsert_conversation_snapshot_in_conn(
                conn,
                conversation_id=conv_id,
                tenant_id="t1",
                principal_id="p1",
                account="acct2",
                messages=[{"message_id": "a0", "role": "assistant", "content": "new epoch", "created_at": None}],
                complete=True,
                source="refresh",
            )
            row2 = conn.execute(
                "SELECT snapshot_epoch, snapshot_seq FROM chatgpt_conversation_snapshots WHERE conversation_id=?",
                (conv_id,),
            ).fetchone()
            self.assertEqual(row2["snapshot_epoch"], 2)
            self.assertEqual(row2["snapshot_seq"], 1)

    def test_refresh_queue_reentry_coalescing_lease_recovery_and_ownership(self):
        worker, gateway = self._make_pair()
        worker._record_worker_heartbeat(force=True)
        conv_id = str(uuid.uuid4())
        self._seed_owner(worker, conv_id, "acct1")

        # Ownership enforced BEFORE touching snapshot or refresh queue
        with self.assertRaises(SessionOpsError) as ctx:
            gateway.read_session(principal_id="wrong-p", tenant_id="t1", conversation_id=conv_id)
        self.assertEqual(ctx.exception.code, "NOT_FOUND")
        with worker._connect() as conn:
            self.assertIsNone(
                conn.execute("SELECT 1 FROM chatgpt_snapshot_refresh_requests WHERE conversation_id=?", (conv_id,)).fetchone()
            )

        # Enqueue gen=1 -> coalesce pending -> stays gen=1
        gen1 = gateway._enqueue_snapshot_refresh(conversation_id=conv_id, tenant_id="t1", principal_id="p1", account="acct1")
        gen1_dup = gateway._enqueue_snapshot_refresh(conversation_id=conv_id, tenant_id="t1", principal_id="p1", account="acct1")
        self.assertEqual(gen1, 1)
        self.assertEqual(gen1_dup, 1)

        # Simulate active running claim, then another caller arrives -> sets rerun_requested=1 and gen=2
        with worker._db_lock, worker._connect() as conn:
            conn.execute(
                "UPDATE chatgpt_snapshot_refresh_requests SET status='running', claim_token='tok1', lease_expires_at=? WHERE conversation_id=?",
                (_iso_offset(60), conv_id),
            )
        gen2 = gateway._enqueue_snapshot_refresh(conversation_id=conv_id, tenant_id="t1", principal_id="p1", account="acct1")
        self.assertEqual(gen2, 2)
        with worker._connect() as conn:
            req = conn.execute("SELECT status, rerun_requested, request_gen FROM chatgpt_snapshot_refresh_requests WHERE conversation_id=?", (conv_id,)).fetchone()
            self.assertEqual(req["status"], "running")
            self.assertEqual(req["rerun_requested"], 1)
            self.assertEqual(req["request_gen"], 2)

        # Simulate expired lease -> worker reclaims and completes
        with worker._db_lock, worker._connect() as conn:
            conn.execute(
                "UPDATE chatgpt_snapshot_refresh_requests SET lease_expires_at=?, rerun_requested=0 WHERE conversation_id=?",
                (_iso_offset(-10), conv_id),
            )
        raw = _make_raw_mapping([("m1", "assistant", "reclaimed ok")])
        fake_api = MagicMock()
        fake_api.live_tail_once.return_value = ("", raw, 200, "")
        with (
            patch.object(worker, "_active_accounts", return_value={"acct1"}),
            patch.object(worker, "_get_harvest_pacing_until", return_value=0.0),
            patch.object(worker._cli, "ChatGPTAPI", return_value=fake_api),
        ):
            processed = worker._process_snapshot_refresh_requests()
        self.assertEqual(processed, 1)

        # Re-entry after succeeded increments request_gen cleanly
        gen3 = gateway._enqueue_snapshot_refresh(conversation_id=conv_id, tenant_id="t1", principal_id="p1", account="acct1")
        self.assertEqual(gen3, 3)

    def test_job_diagnostics_priority_cross_process_cooldown_and_mcp_projection(self):
        worker, gateway = self._make_pair()
        conv_id = str(uuid.uuid4())
        job_id = f"cgj_{uuid.uuid4()}"
        self._seed_owner(worker, conv_id, "acct1")
        self._seed_running_harvest_job(worker, job_id, conv_id, "acct1")

        # 1. Worker heartbeat missing/stale -> highest priority, cooldown unknown (None, not fake 0.0)
        with worker._db_lock, worker._connect() as conn:
            conn.execute("DELETE FROM chatgpt_worker_heartbeat")
        job_stale = gateway.get_job(principal_id="p1", tenant_id="t1", job_id=job_id)
        self.assertTrue(job_stale["worker_heartbeat_stale"])
        self.assertTrue(job_stale["stall_warning"])
        self.assertEqual(job_stale["stall_reason"], "worker_heartbeat_stale")
        self.assertIsNone(job_stale["account_cooldown_remaining_seconds"])

        # 2. Worker heartbeat alive + worker persists 429 cooldown -> gateway sees account_cooldown
        worker._record_worker_heartbeat(force=True)
        worker._record_harvest_rate_limit("acct1", retry_after=120.0)
        job_cd = gateway.get_job(principal_id="p1", tenant_id="t1", job_id=job_id)
        self.assertFalse(job_cd["worker_heartbeat_stale"])
        self.assertTrue(job_cd["stall_warning"])
        self.assertEqual(job_cd["stall_reason"], "account_cooldown")
        self.assertGreater(job_cd["account_cooldown_remaining_seconds"], 0.0)

        # 3. Clear cooldown + backdate started_at > 900s -> running_exceeded_threshold
        worker._persist_account_cooldown("acct1", None)
        with worker._db_lock, worker._connect() as conn:
            conn.execute(
                "UPDATE chatgpt_jobs SET started_at=?, created_at=? WHERE job_id=?",
                (_iso_offset(-1000), _iso_offset(-1000), job_id),
            )
        job_long = gateway.get_job(principal_id="p1", tenant_id="t1", job_id=job_id)
        self.assertTrue(job_long["stall_warning"])
        self.assertEqual(job_long["stall_reason"], "running_exceeded_threshold")
        self.assertGreaterEqual(job_long["elapsed_seconds"], 990)

        # Verify MCP _project_job passes through all 8 additive diagnostic fields cleanly
        projected = _project_job(job_long)
        self.assertEqual(projected["phase"], "harvesting")
        self.assertEqual(projected["stall_reason"], "running_exceeded_threshold")
        self.assertTrue(projected["stall_warning"])
        self.assertEqual(projected["harvest_attempts"], 0)
        self.assertFalse(projected["worker_heartbeat_stale"])
        self.assertEqual(projected["account_cooldown_remaining_seconds"], 0.0)

        bad = dict(job_long)
        bad["stall_warning"] = "yes"
        with self.assertRaises(_ProtocolError):
            _project_job(bad)

        # 4. Terminal job clears stall_warning
        with worker._db_lock, worker._connect() as conn:
            conn.execute(
                "UPDATE chatgpt_jobs SET status='succeeded', phase='completed', completed_at=? WHERE job_id=?",
                (_iso_offset(0), job_id),
            )
        job_done = gateway.get_job(principal_id="p1", tenant_id="t1", job_id=job_id)
        self.assertFalse(job_done["stall_warning"])
        self.assertIsNone(job_done["stall_reason"])

    def test_wait_jobs_include_reply_uses_snapshot_and_bounds_missing_refresh(self):
        worker, gateway = self._make_pair()
        conv_id = str(uuid.uuid4())
        job_id = f"cgj_{uuid.uuid4()}"
        self._seed_owner(worker, conv_id, "acct1")
        self._seed_running_harvest_job(worker, job_id, conv_id, "acct1")

        with worker._db_lock, worker._connect() as conn:
            conn.execute(
                "UPDATE chatgpt_jobs SET status='succeeded', phase='completed', completed_at=? WHERE job_id=?",
                (_iso_offset(0), job_id),
            )
        with patch.object(gateway._cli, "ChatGPTAPI", side_effect=AssertionError("gateway must not call upstream")):
            waited = gateway.wait_jobs(
                principal_id="p1",
                tenant_id="t1",
                job_ids=[job_id],
                timeout_seconds=2,
                include_reply=True,
            )
        self.assertFalse(waited["timed_out"])
        self.assertEqual(waited["jobs"][0]["status"], "succeeded")
        self.assertNotIn("latest_reply", waited["jobs"][0])
