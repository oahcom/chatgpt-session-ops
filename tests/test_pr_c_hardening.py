import json
import os
import time
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from src.session_ops.chatgpt_direct_client import (
    CHATGPT_SNAPSHOT_MAX_BYTES,
    SessionOpsError,
)
from src.session_ops.mcp_server import _project_job
from tests.test_so_mcp_p2_speed import ClientTestCase


def _iso_offset(seconds: float) -> str:
    return (
        datetime.now(timezone.utc) + timedelta(seconds=seconds)
    ).isoformat(timespec="seconds").replace("+00:00", "Z")


def _make_raw_mapping(messages: list[tuple[str, str, str]]) -> str:
    mapping = {}
    for idx, (mid, role, text) in enumerate(messages):
        mapping[mid] = {
            "id": mid,
            "message": {
                "id": mid,
                "author": {"role": role},
                "content": {"parts": [text]},
                "status": "finished_successfully",
                "end_turn": True,
                "create_time": 1700000000.0 + idx,
            },
        }
    return json.dumps({"mapping": mapping})


class TestPRCHardening(ClientTestCase):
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

    def test_oversize_snapshot_trims_to_bounded_tail_window_without_deadlock(self):
        worker, gateway = self._make_pair()
        conv_id = str(uuid.uuid4())
        worker._store_owner(conv_id, "t1", "p1", "acct1")

        # Build >4 MiB multi-message conversation
        big_messages = [
            {"message_id": f"m{i}", "role": "assistant", "content": "A" * 1_500_000, "created_at": None}
            for i in range(4)
        ]
        with worker._db_lock, worker._connect() as conn:
            ok = worker._upsert_conversation_snapshot_in_conn(
                conn,
                conversation_id=conv_id,
                tenant_id="t1",
                principal_id="p1",
                account="acct1",
                messages=big_messages,
                complete=True,
                source="harvest",
            )
            self.assertTrue(ok)
            row = conn.execute(
                "SELECT messages_json, complete FROM chatgpt_conversation_snapshots WHERE conversation_id=?",
                (conv_id,),
            ).fetchone()
            self.assertLessEqual(len(row["messages_json"].encode("utf-8")), CHATGPT_SNAPSHOT_MAX_BYTES)
            self.assertEqual(row["complete"], 0)
            kept = json.loads(row["messages_json"])
            self.assertEqual(kept[-1]["message_id"], "m3")

        # Single message >4 MiB is also bounded cleanly without raising or refusing persistence
        single_huge = [
            {"message_id": "m_huge", "role": "assistant", "content": "B" * (CHATGPT_SNAPSHOT_MAX_BYTES + 10000), "created_at": None}
        ]
        bounded, trimmed = worker._bound_snapshot_messages(single_huge, max_bytes=CHATGPT_SNAPSHOT_MAX_BYTES)
        self.assertTrue(trimmed)
        self.assertEqual(len(bounded), 1)
        self.assertLessEqual(
            len(json.dumps(bounded, ensure_ascii=False, separators=(",", ":")).encode("utf-8")),
            CHATGPT_SNAPSHOT_MAX_BYTES,
        )

    def test_snapshot_freshness_enforces_account_and_rejects_same_second_stale_snapshot(self):
        worker, gateway = self._make_pair()
        conv_id = str(uuid.uuid4())
        worker._store_owner(conv_id, "t1", "p1", "acct1")
        same_sec = _iso_offset(-5)
        job_id = f"cgj_{uuid.uuid4()}"

        with worker._db_lock, worker._connect() as conn:
            # Succeeded job completed at same_sec
            conn.execute(
                """INSERT INTO chatgpt_jobs(
                       job_id, tenant_id, principal_id, operation, idempotency_key,
                       status, conversation_id, requested_account, resolved_account,
                       created_at, started_at, completed_at, phase
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    job_id, "t1", "p1", "session.send", str(uuid.uuid4()),
                    "succeeded", conv_id, "acct1", "acct1",
                    same_sec, same_sec, same_sec, "completed",
                ),
            )
            # 1. Snapshot from a DIFFERENT account must be rejected
            worker._upsert_conversation_snapshot_in_conn(
                conn,
                conversation_id=conv_id,
                tenant_id="t1",
                principal_id="p1",
                account="acct2",
                messages=[{"message_id": "m1", "role": "assistant", "content": "wrong acct", "created_at": None}],
                complete=True,
                source="harvest",
                source_job_id=job_id,
                captured_at=same_sec,
            )
            snap = conn.execute(
                "SELECT * FROM chatgpt_conversation_snapshots WHERE conversation_id=?",
                (conv_id,),
            ).fetchone()
            self.assertFalse(
                gateway._is_snapshot_fresh(
                    conn, snap, conversation_id=conv_id, tenant_id="t1", principal_id="p1", account="acct1"
                )
            )
            # 2. Snapshot from same second WITHOUT matching source_job_id must be rejected (no same-second false positive)
            worker._upsert_conversation_snapshot_in_conn(
                conn,
                conversation_id=conv_id,
                tenant_id="t1",
                principal_id="p1",
                account="acct1",
                messages=[{"message_id": "m1", "role": "assistant", "content": "same sec old", "created_at": None}],
                complete=True,
                source="refresh",
                source_job_id=None,
                captured_at=same_sec,
            )
            snap2 = conn.execute(
                "SELECT * FROM chatgpt_conversation_snapshots WHERE conversation_id=?",
                (conv_id,),
            ).fetchone()
            self.assertFalse(
                gateway._is_snapshot_fresh(
                    conn, snap2, conversation_id=conv_id, tenant_id="t1", principal_id="p1", account="acct1"
                )
            )
            # 3. Matching source_job_id + matching account is fresh
            worker._upsert_conversation_snapshot_in_conn(
                conn,
                conversation_id=conv_id,
                tenant_id="t1",
                principal_id="p1",
                account="acct1",
                messages=[{"message_id": "m2", "role": "assistant", "content": "exact job", "created_at": None}],
                complete=True,
                source="harvest",
                source_job_id=job_id,
                captured_at=same_sec,
            )
            snap3 = conn.execute(
                "SELECT * FROM chatgpt_conversation_snapshots WHERE conversation_id=?",
                (conv_id,),
            ).fetchone()
            self.assertTrue(
                gateway._is_snapshot_fresh(
                    conn, snap3, conversation_id=conv_id, tenant_id="t1", principal_id="p1", account="acct1"
                )
            )

    def test_refresh_queue_rerun_failure_and_success_interleaving_and_stale_token(self):
        worker, gateway = self._make_pair()
        worker._record_worker_heartbeat(force=True)
        conv_id = str(uuid.uuid4())
        worker._store_owner(conv_id, "t1", "p1", "acct1")

        # Enqueue gen=1; simulate gen=2 arriving while gen=1 is running
        gen1 = gateway._enqueue_snapshot_refresh(conversation_id=conv_id, tenant_id="t1", principal_id="p1", account="acct1")
        self.assertEqual(gen1, 1)

        def fail_once_then_succeed(*_args, **_kwargs):
            # While gen=1 is in flight, Caller B enqueues gen=2 (rerun_requested=1)
            if not state["ran_once"]:
                state["ran_once"] = True
                gen2 = gateway._enqueue_snapshot_refresh(
                    conversation_id=conv_id, tenant_id="t1", principal_id="p1", account="acct1"
                )
                self.assertEqual(gen2, 2)
                return ("", "", 503, "transient")
            return ("", _make_raw_mapping([("m2", "assistant", "gen2 fresh")]), 200, "")

        state = {"ran_once": False}
        fake_api = MagicMock()
        fake_api.live_tail_once.side_effect = fail_once_then_succeed

        with (
            patch.object(worker, "_active_accounts", return_value={"acct1"}),
            patch.object(worker, "_get_harvest_pacing_until", return_value=0.0),
            patch.object(worker._cli, "ChatGPTAPI", return_value=fake_api),
        ):
            def wait_for_refresh_idle(timeout=5.0):
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    with worker._harvest_in_flight_lock:
                        in_flight = (
                            conv_id
                            in worker._snapshot_refresh_in_flight_conversations
                        )
                    if not in_flight:
                        return
                    time.sleep(0.01)
                self.fail(
                    f"snapshot refresh for {conv_id} did not finish "
                    f"within {timeout:.1f}s"
                )

            # Run 1: gen=1 fails -> failed_gen=1, status resets to pending for gen=2
            worker._process_snapshot_refresh_requests()
            wait_for_refresh_idle()
            with worker._connect() as conn:
                r1 = conn.execute(
                    "SELECT status, failed_gen, completed_gen, error_code, rerun_requested "
                    "FROM chatgpt_snapshot_refresh_requests WHERE conversation_id=?",
                    (conv_id,),
                ).fetchone()
                self.assertEqual(r1["status"], "pending")
                self.assertEqual(r1["failed_gen"], 1)
                self.assertEqual(r1["completed_gen"], 0)
                self.assertEqual(r1["error_code"], "DEPENDENCY_UNAVAILABLE")
                self.assertEqual(r1["rerun_requested"], 0)

            # Run 2: gen=2 succeeds -> completed_gen=2, status=succeeded
            worker._process_snapshot_refresh_requests()
            wait_for_refresh_idle()
            with worker._connect() as conn:
                r2 = conn.execute(
                    "SELECT status, completed_gen FROM chatgpt_snapshot_refresh_requests WHERE conversation_id=?",
                    (conv_id,),
                ).fetchone()
                self.assertEqual(r2["status"], "succeeded")
                self.assertEqual(r2["completed_gen"], 2)

    def test_cooldown_sqlite_authoritative_across_worker_restart(self):
        worker, _gateway = self._make_pair()
        worker._persist_account_cooldown("acct1", time.time() + 120.0)
        # Clear in-memory cooldown dict to simulate worker restart
        with worker._harvest_rate_limit_lock:
            worker._harvest_account_cooldowns.clear()
        until = worker._get_harvest_cooldown_until("acct1")
        self.assertGreater(until, time.time() + 60.0)

        # Clearing strikes clears both memory and SQLite
        gen = worker._get_harvest_rate_limit_generation("acct1")
        worker._clear_harvest_rate_limit_strikes("acct1", gen)
        self.assertEqual(worker._get_harvest_cooldown_until("acct1"), 0.0)

        # SQLite read error (e.g., busy/locked) must fail closed rather than returning 0.0
        with patch.object(worker, "_connect", side_effect=RuntimeError("database is locked")):
            fail_closed_until = worker._get_harvest_cooldown_until("acct1")
        self.assertGreater(fail_closed_until, time.time())

    def test_gateway_refresh_poll_fails_fast_when_worker_heartbeat_goes_stale_mid_wait(self):
        worker, gateway = self._make_pair()
        worker._record_worker_heartbeat(force=True)
        conv_id = str(uuid.uuid4())
        worker._store_owner(conv_id, "t1", "p1", "acct1")

        # Advance monotonic clock by 3s after first sleep and wipe heartbeat
        fake_mono = {"t": 100.0}

        def next_mono():
            return fake_mono["t"]

        def fake_sleep(_dt):
            fake_mono["t"] += 3.0
            with worker._db_lock, worker._connect() as conn:
                conn.execute("DELETE FROM chatgpt_worker_heartbeat")

        with (
            patch("src.session_ops.chatgpt_direct_client.time.monotonic", side_effect=next_mono),
            patch("src.session_ops.chatgpt_direct_client.time.sleep", side_effect=fake_sleep),
        ):
            with self.assertRaises(SessionOpsError) as ctx:
                gateway.read_session(
                    principal_id="p1",
                    tenant_id="t1",
                    conversation_id=conv_id,
                    _refresh_timeout_seconds=35.0,
                )
        self.assertEqual(ctx.exception.code, "DEPENDENCY_UNAVAILABLE")
        self.assertIn("became stale", str(ctx.exception))

    def test_snapshot_eviction_respects_ttl_budget_and_skips_active_conversations(self):
        worker, _gateway = self._make_pair()
        old_conv = str(uuid.uuid4())
        active_conv = str(uuid.uuid4())
        fresh_conv = str(uuid.uuid4())
        old_ts = _iso_offset(-20 * 86400)
        now_ts = _iso_offset(0)

        with worker._db_lock, worker._connect() as conn:
            for cid, ts in ((old_conv, old_ts), (active_conv, old_ts), (fresh_conv, now_ts)):
                worker._upsert_conversation_snapshot_in_conn(
                    conn,
                    conversation_id=cid,
                    tenant_id="t1",
                    principal_id="p1",
                    account="acct1",
                    messages=[{"message_id": "m1", "role": "assistant", "content": "hi", "created_at": None}],
                    complete=True,
                    source="harvest",
                    captured_at=ts,
                )
            # Mark active_conv as having a running job -> must NOT be evicted
            conn.execute(
                """INSERT INTO chatgpt_jobs(
                       job_id, tenant_id, principal_id, operation, idempotency_key,
                       status, conversation_id, created_at
                   ) VALUES(?,?,?,?,?,?,?,?)""",
                (f"cgj_{uuid.uuid4()}", "t1", "p1", "session.send", str(uuid.uuid4()), "running", active_conv, now_ts),
            )

        evicted = worker._evict_stale_snapshots()
        self.assertEqual(evicted, 1)
        with worker._connect() as conn:
            remaining = {
                r["conversation_id"]
                for r in conn.execute("SELECT conversation_id FROM chatgpt_conversation_snapshots").fetchall()
            }
        self.assertNotIn(old_conv, remaining)
        self.assertIn(active_conv, remaining)
        self.assertIn(fresh_conv, remaining)

    def test_job_diagnostics_age_seconds_detects_long_stuck_redispatched_job(self):
        worker, gateway = self._make_pair()
        worker._record_worker_heartbeat(force=True)
        conv_id = str(uuid.uuid4())
        job_id = f"cgj_{uuid.uuid4()}"
        with worker._db_lock, worker._connect() as conn:
            # Created 3800s ago, but latest started_at was only 100s ago (re-dispatched)
            conn.execute(
                """INSERT INTO chatgpt_jobs(
                       job_id, tenant_id, principal_id, operation, idempotency_key,
                       status, conversation_id, requested_account, resolved_account,
                       created_at, started_at, phase
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""".replace(",?,?,?,?,?,?,?,?,?,?,?,?)", ",?,?,?,?,?,?,?,?,?,?,?)"),
                (
                    job_id, "t1", "p1", "session.create", str(uuid.uuid4()),
                    "running", conv_id, "acct1", "acct1",
                    _iso_offset(-3800), _iso_offset(-100), "RECONCILE_PENDING",
                ),
            )
        job = gateway.get_job(principal_id="p1", tenant_id="t1", job_id=job_id)
        self.assertLess(job["elapsed_seconds"], 200)
        self.assertGreaterEqual(job["age_seconds"], 3790)
        self.assertTrue(job["stall_warning"])
        self.assertEqual(job["stall_reason"], "running_exceeded_threshold")

        projected = _project_job(job)
        self.assertEqual(projected["age_seconds"], job["age_seconds"])
