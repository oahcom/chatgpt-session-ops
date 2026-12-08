import json
import os
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from src.session_ops.chatgpt_direct_client import (
    CHATGPT_SNAPSHOT_MAX_TOTAL_BYTES,
    CHATGPT_SNAPSHOT_TTL_DAYS,
)
from src.session_ops.direct_client_pkg.snapshot_session_storage import logger as snapshot_logger
from tests.test_so_mcp_p2_speed import ClientTestCase


def _iso_offset(seconds: float) -> str:
    return (
        (datetime.now(timezone.utc) + timedelta(seconds=seconds))
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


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


class TestSnapshotRetentionEviction(ClientTestCase):
    def setUp(self):
        super().setUp()
        self._extra_clients = []

    def tearDown(self):
        for client in reversed(self._extra_clients):
            try:
                client.stop()
            except Exception:
                pass
        super().tearDown()

    def _make_pair(self):
        worker = self.make_client(execution_mode="worker", enable_async_harvest=False)
        self._extra_clients.append(worker)
        gateway = self.make_client(execution_mode="gateway", enable_async_harvest=False)
        self._extra_clients.append(gateway)
        return worker, gateway

    def _insert_snapshot(
        self,
        worker,
        *,
        conv_id: str,
        captured_at: str,
        content: str = "hello",
        account: str = "acct5",
    ) -> None:
        with worker._db_lock, worker._connect() as conn:
            worker._upsert_conversation_snapshot_in_conn(
                conn,
                conversation_id=conv_id,
                tenant_id="t1",
                principal_id="p1",
                account=account,
                messages=[
                    {
                        "message_id": f"m_{conv_id[:8]}",
                        "role": "assistant",
                        "content": content,
                        "created_at": None,
                    }
                ],
                complete=True,
                source="harvest",
                captured_at=captured_at,
            )

    def test_default_retention_constants_and_captured_at_index(self):
        self.assertEqual(CHATGPT_SNAPSHOT_TTL_DAYS, 3)
        self.assertEqual(CHATGPT_SNAPSHOT_MAX_TOTAL_BYTES, 64 * 1024 * 1024)

        worker, _gateway = self._make_pair()
        with worker._connect() as conn:
            idx_row = conn.execute(
                "SELECT name, sql FROM sqlite_master "
                "WHERE type='index' AND name='idx_chatgpt_snapshots_captured_at'"
            ).fetchone()
        self.assertIsNotNone(idx_row)
        self.assertIn("captured_at", idx_row["sql"])

    def test_ttl_eviction_protects_active_jobs_and_refresh_requests(self):
        worker, gateway = self._make_pair()
        stale_evictable = str(uuid.uuid4())
        stale_queued_job = str(uuid.uuid4())
        stale_running_refresh = str(uuid.uuid4())
        fresh_conv = str(uuid.uuid4())

        stale_ts = _iso_offset(-4 * 86400)
        fresh_ts = _iso_offset(-3600)
        now_ts = _iso_offset(0)

        for cid, ts in (
            (stale_evictable, stale_ts),
            (stale_queued_job, stale_ts),
            (stale_running_refresh, stale_ts),
            (fresh_conv, fresh_ts),
        ):
            self._insert_snapshot(worker, conv_id=cid, captured_at=ts)

        with worker._db_lock, worker._connect() as conn:
            conn.execute(
                """INSERT INTO chatgpt_jobs(
                       job_id, tenant_id, principal_id, operation, idempotency_key,
                       status, conversation_id, created_at
                   ) VALUES(?,?,?,?,?,?,?,?)""",
                (
                    f"cgj_{uuid.uuid4()}",
                    "t1",
                    "p1",
                    "session.send",
                    str(uuid.uuid4()),
                    "queued",
                    stale_queued_job,
                    now_ts,
                ),
            )
            conn.execute(
                """INSERT INTO chatgpt_snapshot_refresh_requests(
                       conversation_id, tenant_id, principal_id, account,
                       status, request_gen, completed_gen, failed_gen,
                       requested_at, updated_at
                   ) VALUES(?,?,?,?, 'pending', 1, 0, 0, ?, ?)""",
                (stale_running_refresh, "t1", "p1", "acct5", now_ts, now_ts),
            )

        # Gateway must never perform eviction
        self.assertEqual(gateway._evict_stale_snapshots(), 0)

        with self.assertLogs(snapshot_logger, level="INFO") as logs:
            evicted = worker._evict_stale_snapshots()
        self.assertEqual(evicted, 1)
        self.assertTrue(any("chatgpt_snapshot_evicted rows=1" in line for line in logs.output))

        with worker._connect() as conn:
            remaining = {
                r["conversation_id"]
                for r in conn.execute("SELECT conversation_id FROM chatgpt_conversation_snapshots").fetchall()
            }
        self.assertNotIn(stale_evictable, remaining)
        self.assertIn(stale_queued_job, remaining)
        self.assertIn(stale_running_refresh, remaining)
        self.assertIn(fresh_conv, remaining)

        # Second call evicts 0 rows and emits no eviction info log
        with patch("src.session_ops.direct_client_pkg.snapshot_session_storage.logger.info") as mock_info:
            self.assertEqual(worker._evict_stale_snapshots(), 0)
            mock_info.assert_not_called()

    def test_budget_eviction_oldest_first_respects_max_rows_and_active_protection(self):
        worker, _gateway = self._make_pair()
        # Each payload ~600 KiB; 3 rows ~1.8 MiB > 1 MiB minimum budget
        payload = "X" * (600 * 1024)
        c_oldest_protected = str(uuid.uuid4())
        c_second_oldest = str(uuid.uuid4())
        c_third = str(uuid.uuid4())
        c_newest = str(uuid.uuid4())

        self._insert_snapshot(worker, conv_id=c_oldest_protected, captured_at=_iso_offset(-400), content=payload)
        self._insert_snapshot(worker, conv_id=c_second_oldest, captured_at=_iso_offset(-300), content=payload)
        self._insert_snapshot(worker, conv_id=c_third, captured_at=_iso_offset(-200), content=payload)
        self._insert_snapshot(worker, conv_id=c_newest, captured_at=_iso_offset(-100), content=payload)

        now_ts = _iso_offset(0)
        with worker._db_lock, worker._connect() as conn:
            conn.execute(
                """INSERT INTO chatgpt_jobs(
                       job_id, tenant_id, principal_id, operation, idempotency_key,
                       status, conversation_id, created_at
                   ) VALUES(?,?,?,?,?,?,?,?)""",
                (
                    f"cgj_{uuid.uuid4()}",
                    "t1",
                    "p1",
                    "session.send",
                    str(uuid.uuid4()),
                    "running",
                    c_oldest_protected,
                    now_ts,
                ),
            )

        with patch.dict(os.environ, {"SO_MCP_SNAPSHOT_MAX_TOTAL_BYTES": str(1024 * 1024)}):
            # max_rows=1 bounds eviction to 1 row per tick (c_second_oldest)
            self.assertEqual(worker._evict_stale_snapshots(max_rows=1), 1)
            with worker._connect() as conn:
                rem1 = {
                    r["conversation_id"]
                    for r in conn.execute("SELECT conversation_id FROM chatgpt_conversation_snapshots").fetchall()
                }
            self.assertIn(c_oldest_protected, rem1)
            self.assertNotIn(c_second_oldest, rem1)
            self.assertIn(c_third, rem1)
            self.assertIn(c_newest, rem1)

            # Next tick evicts c_third, leaving c_oldest_protected + c_newest (~1.2 MiB);
            # total still > 1 MiB, so c_newest is next candidate and gets evicted only if needed
            evicted2 = worker._evict_stale_snapshots(max_rows=10)
            self.assertEqual(evicted2, 2)
            with worker._connect() as conn:
                rem2 = {
                    r["conversation_id"]
                    for r in conn.execute("SELECT conversation_id FROM chatgpt_conversation_snapshots").fetchall()
                }
            self.assertEqual(rem2, {c_oldest_protected})

    def test_env_var_clamping_and_invalid_fallback(self):
        worker, _gateway = self._make_pair()
        c_two_days = str(uuid.uuid4())
        self._insert_snapshot(worker, conv_id=c_two_days, captured_at=_iso_offset(-2 * 86400 - 60))

        # Invalid env values fall back to defaults (3 days -> 2-day row kept)
        with patch.dict(
            os.environ,
            {
                "SO_MCP_SNAPSHOT_TTL_DAYS": "not-an-int",
                "SO_MCP_SNAPSHOT_MAX_TOTAL_BYTES": "bad-bytes",
            },
        ):
            self.assertEqual(worker._evict_stale_snapshots(), 0)

        # Clamped TTL=0 -> 1 day -> 2-day row evicted
        with patch.dict(os.environ, {"SO_MCP_SNAPSHOT_TTL_DAYS": "0"}):
            self.assertEqual(worker._evict_stale_snapshots(), 1)

    def test_eviction_serializes_with_concurrent_writer_via_begin_immediate(self):
        worker, _gateway = self._make_pair()
        conv_id = str(uuid.uuid4())
        stale_ts = _iso_offset(-5 * 86400)
        fresh_ts = _iso_offset(0)
        self._insert_snapshot(worker, conv_id=conv_id, captured_at=stale_ts)

        # External connection takes RESERVED write lock and refreshes captured_at before committing.
        # Because _evict_stale_snapshots starts with BEGIN IMMEDIATE, it must block until
        # the writer commits and then see the refreshed captured_at (evicting 0 rows).
        ext_conn = sqlite3.connect(str(worker.database_path), timeout=5.0, isolation_level=None)
        started = threading.Event()
        result = {}

        def _run_evict():
            started.set()
            result["evicted"] = worker._evict_stale_snapshots()

        try:
            ext_conn.execute("BEGIN IMMEDIATE")
            t = threading.Thread(target=_run_evict, daemon=True)
            t.start()
            self.assertTrue(started.wait(timeout=2.0))
            time.sleep(0.15)
            # Eviction thread must still be waiting on the write lock
            self.assertTrue(t.is_alive())
            ext_conn.execute(
                "UPDATE chatgpt_conversation_snapshots SET captured_at=? WHERE conversation_id=?",
                (fresh_ts, conv_id),
            )
            ext_conn.execute("COMMIT")
            t.join(timeout=5.0)
            self.assertFalse(t.is_alive())
        finally:
            ext_conn.close()

        self.assertEqual(result.get("evicted"), 0)
        with worker._connect() as conn:
            row = conn.execute(
                "SELECT captured_at FROM chatgpt_conversation_snapshots WHERE conversation_id=?",
                (conv_id,),
            ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["captured_at"], fresh_ts)

    def test_post_eviction_cache_miss_recovers_transparently_via_refresh(self):
        worker, gateway = self._make_pair()
        worker._record_worker_heartbeat(force=True)
        conv_id = str(uuid.uuid4())
        worker._store_owner(conv_id, "t1", "p1", "acct5")
        self._insert_snapshot(worker, conv_id=conv_id, captured_at=_iso_offset(-5 * 86400), content="old")

        # Evict the stale snapshot
        self.assertEqual(worker._evict_stale_snapshots(), 1)

        raw = _make_raw_mapping([("m_fresh", "assistant", "recovered from upstream")])
        fake_api = MagicMock()
        fake_api.live_tail_once.return_value = ("", raw, 200, "")

        # Run worker refresh pump in background while gateway.read_session triggers miss -> refresh
        stop_evt = threading.Event()

        def _pump():
            while not stop_evt.is_set():
                worker._record_worker_heartbeat(force=True)
                worker._process_snapshot_refresh_requests()
                time.sleep(0.05)

        with (
            patch.object(worker, "_active_accounts", return_value={"acct5"}),
            patch.object(worker, "_get_harvest_pacing_until", return_value=0.0),
            patch.object(worker._cli, "ChatGPTAPI", return_value=fake_api),
        ):
            pump_thread = threading.Thread(target=_pump, daemon=True)
            pump_thread.start()
            try:
                res = gateway.read_session(
                    principal_id="p1",
                    tenant_id="t1",
                    conversation_id=conv_id,
                    limit=5,
                    _refresh_timeout_seconds=5.0,
                )
            finally:
                stop_evt.set()
                pump_thread.join(timeout=5.0)

        self.assertEqual(len(res["messages"]), 1)
        self.assertEqual(res["messages"][0]["content"], "recovered from upstream")
