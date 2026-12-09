"""Tests for bounded event_outbox retention cleanup, indexing, and config."""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from src.session_ops.mcp_event_dispatcher import MCPEventDispatcher
from src.session_ops.mcp_events import MCPEventsStore
from src.session_ops.server_config import (
    EVENTS_RETENTION_SECONDS_ENV,
    load_config,
    load_events_retention_seconds,
)


def _insert_outbox(db: sqlite3.Connection, eid: str, created_at: float) -> None:
    db.execute(
        "INSERT INTO event_outbox(event_id,event_key,tenant_id,principal_id,name,data_json,created_at) VALUES(?,?,?,?,?,?,?)",
        (eid, f"test:key:{eid}", "tenant-a", "issuer:user-a", "chatgpt.job.completed", json.dumps({"job_id": f"job-{eid}", "status": "succeeded"}), created_at),
    )


def _insert_sub(db: sqlite3.Connection, store: MCPEventsStore, sid: str, expires_at: int | None, created_at: int) -> None:
    db.execute(
        "INSERT INTO event_subscriptions(id,tenant_id,principal_id,name,arguments_json,callback_url,secret_enc,expires_at,active,generation,created_at) VALUES(?,?,?,?,?,?,?,?,1,1,?)",
        (sid, "tenant-a", "issuer:user-a", "chatgpt.job.completed", "{}", f"https://events.example.test/{sid}", store._encrypt_secret(sid, "whsec_" + "A" * 32), expires_at, created_at),
    )


def _insert_del(db: sqlite3.Connection, eid: str, sid: str, status: str, tok: str | None = None) -> None:
    db.execute("INSERT INTO event_deliveries(event_id,subscription_id,status,generation,lease_token) VALUES(?,?,?,1,?)", (eid, sid, status, tok))


class EventOutboxRetentionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self._tmp.name) / "events.sqlite3")
        self.now = [2_000_000_000.0]
        self.store = MCPEventsStore(self.db_path, encryption_key=b"k" * 32, clock=lambda: self.now[0])

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_indexes_and_bounded_query_plans(self) -> None:
        with sqlite3.connect(self.db_path) as conn:
            indexes = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
            plans = [
                (("idx_event_subscriptions_active_expiry",), "SELECT id FROM event_subscriptions WHERE active=1 AND expires_at IS NOT NULL AND expires_at<=? ORDER BY expires_at, id LIMIT ?", (1000, 100)),
                (("idx_event_subscriptions_active_expiry", "idx_event_deliveries_sub_status"), "UPDATE event_deliveries SET status='failed', last_status=410 WHERE rowid IN (SELECT d.rowid FROM event_subscriptions s CROSS JOIN event_deliveries d ON d.subscription_id=s.id WHERE s.active=0 AND s.expires_at IS NOT NULL AND s.expires_at<=? AND d.status IN ('pending','sending') LIMIT ?)", (1000, 100)),
                (("idx_event_outbox_created_at",), "DELETE FROM event_deliveries WHERE rowid IN (SELECT d.rowid FROM event_outbox e CROSS JOIN event_deliveries d ON d.event_id=e.event_id WHERE e.created_at<? AND d.status IN ('delivered','failed') ORDER BY e.created_at LIMIT ?)", (1000, 100)),
                (("idx_event_outbox_created_at",), "DELETE FROM event_outbox WHERE event_id IN (SELECT e.event_id FROM event_outbox e WHERE e.created_at<? AND NOT EXISTS (SELECT 1 FROM event_deliveries d WHERE d.event_id=e.event_id) ORDER BY e.created_at LIMIT ?)", (1000, 100)),
                (("idx_event_subscriptions_active_expiry", "idx_event_subscriptions_active_created"), "DELETE FROM event_subscriptions WHERE id IN (SELECT s.id FROM event_subscriptions s WHERE s.active=0 AND ((s.expires_at IS NOT NULL AND s.expires_at<=?) OR s.created_at<?) AND NOT EXISTS (SELECT 1 FROM event_deliveries d WHERE d.subscription_id=s.id) LIMIT ?)", (1000, 500, 100)),
                (("idx_callback_verifications_verified_until",), "DELETE FROM callback_verifications WHERE rowid IN (SELECT rowid FROM callback_verifications WHERE verified_until<=? LIMIT ?)", (1000, 100)),
            ]
            for expected_idxs, sql, params in plans:
                plan = " ".join(r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql, params))
                for idx in expected_idxs:
                    self.assertIn(idx, indexes)
                    self.assertIn(idx, plan)
                self.assertNotIn("SCAN ", plan)
                self.assertNotIn("TEMP B-TREE", plan)
        MCPEventsStore(self.db_path, encryption_key=b"k" * 32, clock=lambda: self.now[0])

    def test_cleanup_waits_for_inflight_delivery_barrier(self) -> None:
        exp = int(self.now[0]) - 10
        with self.store._db() as db:
            db.execute("BEGIN IMMEDIATE")
            _insert_sub(db, self.store, "sub_inflight", exp, exp - 100)
            _insert_outbox(db, "evt_inflight", exp - 50)
            _insert_del(db, "evt_inflight", "sub_inflight", "sending", "tok1")
        done = threading.Event()
        with self.store._delivery_lock.delivery():
            worker = threading.Thread(target=lambda: (self.store.cleanup_expired(), done.set()))
            worker.start()
            self.assertFalse(done.wait(0.15))
            with self.store._db() as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("UPDATE event_deliveries SET status='delivered', lease_token=NULL WHERE event_id='evt_inflight'")
        worker.join(5)
        self.assertTrue(done.is_set())
        with sqlite3.connect(self.db_path) as conn:
            self.assertEqual(conn.execute("SELECT status, last_status FROM event_deliveries WHERE event_id='evt_inflight'").fetchone(), ("delivered", None))

    def test_batch_limit_validation(self) -> None:
        for bad in (0, -1, 10001, True, False, "10"):
            self.assertRaises(ValueError, self.store.cleanup_expired, batch_limit=bad)  # type: ignore[arg-type]

    def test_bounded_batch_cleanup_preserves_pending_and_active_invariants(self) -> None:
        old_ts, fresh_ts = self.now[0] - 40 * 86400, self.now[0] - 60
        with self.store._db() as db:
            db.execute("BEGIN IMMEDIATE")
            _insert_sub(db, self.store, "sub_active", None, int(old_ts))
            for idx in range(5):
                _insert_outbox(db, f"evt_{idx}", old_ts + idx)
            for eid, st, off in (("evt_pending", "pending", 10), ("evt_sending", "sending", 11)):
                _insert_outbox(db, eid, old_ts + off)
                _insert_del(db, eid, "sub_active", st)
            for idx in range(3):
                eid = f"evt_term_{idx}"
                _insert_outbox(db, eid, old_ts + 20 + idx)
                _insert_del(db, eid, "sub_active", "delivered")
            _insert_outbox(db, "evt_fresh", fresh_ts)

        res1 = self.store.cleanup_expired(retention_seconds=30 * 86400, batch_limit=2)
        self.assertEqual((res1["deleted_deliveries"], res1["deleted_events"]), (2, 2))
        total_del, total_ev = res1["deleted_deliveries"], res1["deleted_events"]
        for _ in range(5):
            r = self.store.cleanup_expired(retention_seconds=30 * 86400, batch_limit=2)
            total_del += r["deleted_deliveries"]
            total_ev += r["deleted_events"]
        self.assertEqual((total_del, total_ev), (3, 8))

        with sqlite3.connect(self.db_path) as conn:
            self.assertEqual({r[0] for r in conn.execute("SELECT event_id FROM event_outbox")}, {"evt_pending", "evt_sending", "evt_fresh"})
            self.assertEqual({(r[0], r[1]) for r in conn.execute("SELECT event_id, status FROM event_deliveries")}, {("evt_pending", "pending"), ("evt_sending", "sending")})
            self.assertEqual(len(conn.execute("SELECT id FROM event_subscriptions WHERE active=1").fetchall()), 1)

    def test_concurrent_subscription_renewal_is_not_expired_or_failed(self) -> None:
        expires_at = int(self.now[0]) - 1
        with self.store._db() as db:
            db.execute("BEGIN IMMEDIATE")
            _insert_sub(db, self.store, "sub_renewed", expires_at, int(self.now[0]))
            _insert_outbox(db, "evt_renewed", int(self.now[0]) - 10)
            _insert_del(db, "evt_renewed", "sub_renewed", "pending")

        renewal_conn = sqlite3.connect(self.db_path, timeout=10.0)
        renewal_conn.execute("BEGIN IMMEDIATE")
        conn_acquired = threading.Event()
        orig_connect = self.store._connect
        def tracked_connect():
            conn = orig_connect()
            conn_acquired.set()
            return conn
        results, errors = [], []
        def run_cleanup() -> None:
            try:
                with patch.object(self.store, "_connect", side_effect=tracked_connect):
                    results.append(self.store.cleanup_expired())
            except BaseException as exc:
                errors.append(exc)

        worker = threading.Thread(target=run_cleanup)
        worker.start()
        self.assertTrue(conn_acquired.wait(2))
        renewal_conn.execute("UPDATE event_subscriptions SET expires_at=?, active=1 WHERE id='sub_renewed'", (int(self.now[0]) + 86400,))
        renewal_conn.commit()
        renewal_conn.close()
        worker.join(10)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(results[0]["expired_subscriptions"], 0)
        with sqlite3.connect(self.db_path) as conn:
            self.assertEqual(conn.execute("SELECT active, expires_at FROM event_subscriptions WHERE id='sub_renewed'").fetchone(), (1, int(self.now[0]) + 86400))
            self.assertEqual(conn.execute("SELECT status, lease_until, lease_token FROM event_deliveries WHERE event_id='evt_renewed' AND subscription_id='sub_renewed'").fetchone(), ("pending", None, None))

    def test_expired_subscription_pending_deliveries_fail_in_bounded_batches(self) -> None:
        expires_at = int(self.now[0]) - 10
        with self.store._db() as db:
            db.execute("BEGIN IMMEDIATE")
            _insert_sub(db, self.store, "sub_exp", expires_at, expires_at - 100)
            for idx in range(5):
                _insert_outbox(db, f"evt_exp_{idx}", expires_at - 50 + idx)
                _insert_del(db, f"evt_exp_{idx}", "sub_exp", "pending")
        self.assertEqual(self.store.cleanup_expired(batch_limit=2)["expired_subscriptions"], 1)
        with sqlite3.connect(self.db_path) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM event_deliveries WHERE status='failed' AND last_status=410").fetchone()[0], 2)
            self.assertEqual(conn.execute("SELECT count(*) FROM event_deliveries WHERE status='pending'").fetchone()[0], 3)
        self.store.cleanup_expired(batch_limit=2)
        self.store.cleanup_expired(batch_limit=2)
        with sqlite3.connect(self.db_path) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM event_deliveries WHERE status='failed' AND last_status=410").fetchone()[0], 5)
            self.assertEqual(conn.execute("SELECT count(*) FROM event_deliveries WHERE status='pending'").fetchone()[0], 0)

    def test_dispatcher_retention_forwarding_and_info_logging(self) -> None:
        for bad in (60, True):
            self.assertRaises(ValueError, MCPEventDispatcher, self.store, retention_seconds=bad)  # type: ignore[arg-type]

        class OneLoopStop:
            n = 0
            def is_set(self):
                self.n += 1
                return self.n > 3

        class RecordingStore:
            def __init__(self, stats):
                self.calls, self.stats = [], stats
            def cleanup_expired(self, **kw):
                self.calls.append(kw); return self.stats
            def deliver_pending(self, *, limit, authorize=None): return 0

        store_pos = RecordingStore({"expired_subscriptions": 1, "deleted_deliveries": 2, "deleted_events": 3, "deleted_subscriptions": 0, "deleted_verifications": 4})
        disp = MCPEventDispatcher(store_pos, poll_seconds=0.05, retention_seconds=7 * 86400)
        with patch("src.session_ops.mcp_event_dispatcher.logging.info") as log_info:
            disp._run(OneLoopStop())
        self.assertEqual(store_pos.calls, [{"retention_seconds": 7 * 86400}])
        log_info.assert_called_once()
        self.assertIn("deleted_events=%d", log_info.call_args.args[0])
        self.assertEqual(log_info.call_args.args[1:], (1, 2, 3, 0, 4))

        class LegacyFakeStore:
            called = 0
            def cleanup_expired(self):
                self.called += 1; return {}
            def deliver_pending(self, *, limit, authorize=None): return 0

        legacy = LegacyFakeStore()
        with patch("src.session_ops.mcp_event_dispatcher.logging.info") as log_info:
            MCPEventDispatcher(legacy, poll_seconds=0.05)._run(OneLoopStop())
        self.assertEqual(legacy.called, 1)
        log_info.assert_not_called()

    def test_server_config_retention_env_parsing(self) -> None:
        base = {"SO_MCP_ISSUER": "https://auth.example.test/realms/demo", "SO_MCP_AUDIENCE": "https://mcp.example.test/so-mcp", "SO_MCP_DB": self.db_path, "SO_MCP_TENANT_CLAIM": "tenant_id"}
        with patch.dict(os.environ, base, clear=True):
            self.assertIsNone(load_events_retention_seconds())
            self.assertNotIn("events_retention_seconds", load_config())
        with patch.dict(os.environ, {**base, EVENTS_RETENTION_SECONDS_ENV: "604800"}, clear=True):
            self.assertEqual(load_events_retention_seconds(), 604800)
            self.assertEqual(load_config()["events_retention_seconds"], 604800)
        for bad in ("abc", "86399", "31536001", "-1"):
            with patch.dict(os.environ, {**base, EVENTS_RETENTION_SECONDS_ENV: bad}, clear=True):
                self.assertRaises(RuntimeError, load_events_retention_seconds)
