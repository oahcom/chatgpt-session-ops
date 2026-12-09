"""Tests for bounded event_outbox retention cleanup, indexing, and config."""
from __future__ import annotations

import json, os, sqlite3, tempfile, threading, unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src.session_ops.mcp_event_dispatcher import MCPEventDispatcher
from src.session_ops.mcp_events import MCPEventsStore
from src.session_ops.server_config import EVENTS_RETENTION_SECONDS_ENV, load_config, load_events_retention_seconds


def _ev(db: sqlite3.Connection, eid: str, ts: float) -> None:
    db.execute("INSERT INTO event_outbox(event_id,event_key,tenant_id,principal_id,name,data_json,created_at) VALUES(?,?,?,?,?,?,?)", (eid, f"k:{eid}", "t1", "u1", "chatgpt.job.completed", json.dumps({"job_id": eid}), ts))


def _sub(db: sqlite3.Connection, store: MCPEventsStore, sid: str, exp: int | None, ts: int) -> None:
    db.execute("INSERT INTO event_subscriptions(id,tenant_id,principal_id,name,arguments_json,callback_url,secret_enc,expires_at,active,generation,created_at) VALUES(?,?,?,?,?,?,?,?,1,1,?)", (sid, "t1", "u1", "chatgpt.job.completed", "{}", f"https://events.example.test/{sid}", store._encrypt_secret(sid, "whsec_" + "A" * 32), exp, ts))


def _dl(db: sqlite3.Connection, eid: str, sid: str, st: str, tok: str | None = None) -> None:
    db.execute("INSERT INTO event_deliveries(event_id,subscription_id,status,generation,lease_token) VALUES(?,?,?,1,?)", (eid, sid, st, tok))


class EventOutboxRetentionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self._tmp.name) / "events.sqlite3")
        self.now = [2_000_000_000.0]
        self.store = MCPEventsStore(self.db_path, encryption_key=b"k" * 32, clock=lambda: self.now[0])

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _q(self, sql: str, p: tuple = ()) -> list[tuple]:
        with sqlite3.connect(self.db_path) as c:
            return c.execute(sql, p).fetchall()

    def test_indexes_and_bounded_query_plans(self) -> None:
        idxs = {r[0] for r in self._q("SELECT name FROM sqlite_master WHERE type='index'")}
        plans = [
            (("idx_event_subscriptions_active_expiry",), "SELECT id FROM event_subscriptions WHERE active=1 AND expires_at IS NOT NULL AND expires_at<=? ORDER BY expires_at, id LIMIT ?", (1000, 100)),
            (("idx_event_subscriptions_active_expiry", "idx_event_deliveries_sub_status"), "UPDATE event_deliveries SET status='failed', last_status=410 WHERE rowid IN (SELECT d.rowid FROM event_subscriptions s CROSS JOIN event_deliveries d ON d.subscription_id=s.id WHERE s.active=0 AND s.expires_at IS NOT NULL AND s.expires_at<=? AND d.status IN ('pending','sending') LIMIT ?)", (1000, 100)),
            (("idx_event_outbox_created_at",), "DELETE FROM event_deliveries WHERE rowid IN (SELECT d.rowid FROM event_outbox e CROSS JOIN event_deliveries d ON d.event_id=e.event_id WHERE e.created_at<? AND d.status IN ('delivered','failed') ORDER BY e.created_at LIMIT ?)", (1000, 100)),
            (("idx_event_outbox_created_at",), "DELETE FROM event_outbox WHERE event_id IN (SELECT e.event_id FROM event_outbox e WHERE e.created_at<? AND NOT EXISTS (SELECT 1 FROM event_deliveries d WHERE d.event_id=e.event_id) ORDER BY e.created_at LIMIT ?)", (1000, 100)),
            (("idx_event_subscriptions_active_expiry", "idx_event_subscriptions_active_created"), "DELETE FROM event_subscriptions WHERE id IN (SELECT s.id FROM event_subscriptions s WHERE s.active=0 AND ((s.expires_at IS NOT NULL AND s.expires_at<=?) OR s.created_at<?) AND NOT EXISTS (SELECT 1 FROM event_deliveries d WHERE d.subscription_id=s.id) LIMIT ?)", (1000, 500, 100)),
            (("idx_callback_verifications_verified_until",), "DELETE FROM callback_verifications WHERE rowid IN (SELECT rowid FROM callback_verifications WHERE verified_until<=? LIMIT ?)", (1000, 100)),
        ]
        for want, sql, p in plans:
            plan = " ".join(r[3] for r in self._q("EXPLAIN QUERY PLAN " + sql, p))
            for i in want:
                self.assertIn(i, idxs); self.assertIn(i, plan)
            self.assertNotIn("SCAN ", plan); self.assertNotIn("TEMP B-TREE", plan)
        MCPEventsStore(self.db_path, encryption_key=b"k" * 32, clock=lambda: self.now[0])

    def test_cleanup_waits_for_inflight_delivery_barrier(self) -> None:
        exp = int(self.now[0]) - 10
        with self.store._db() as db:
            db.execute("BEGIN IMMEDIATE")
            _sub(db, self.store, "sub_inf", exp, exp - 100)
            _ev(db, "evt_inf", exp - 50); _dl(db, "evt_inf", "sub_inf", "sending", "tok1")
        done = threading.Event()
        with self.store._delivery_lock.delivery():
            w = threading.Thread(target=lambda: (self.store.cleanup_expired(), done.set()))
            w.start(); self.assertFalse(done.wait(0.15))
            with self.store._db() as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("UPDATE event_deliveries SET status='delivered', lease_token=NULL WHERE event_id='evt_inf'")
        w.join(5); self.assertTrue(done.is_set())
        self.assertEqual(self._q("SELECT status, last_status FROM event_deliveries WHERE event_id='evt_inf'")[0], ("delivered", None))

    def test_batch_limit_validation(self) -> None:
        for bad in (0, -1, 10001, True, False, "10"):
            self.assertRaises(ValueError, self.store.cleanup_expired, batch_limit=bad)  # type: ignore[arg-type]

    def test_bounded_batch_cleanup_invariants(self) -> None:
        old, fresh = self.now[0] - 40 * 86400, self.now[0] - 60
        with self.store._db() as db:
            db.execute("BEGIN IMMEDIATE")
            _sub(db, self.store, "sub_a", None, int(old))
            for i in range(5): _ev(db, f"e{i}", old + i)
            for eid, st, off in (("ep", "pending", 10), ("es", "sending", 11)):
                _ev(db, eid, old + off); _dl(db, eid, "sub_a", st)
            for i in range(3):
                _ev(db, f"et{i}", old + 20 + i); _dl(db, f"et{i}", "sub_a", "delivered")
            _ev(db, "ef", fresh)
        r1 = self.store.cleanup_expired(retention_seconds=30 * 86400, batch_limit=2)
        self.assertEqual((r1["deleted_deliveries"], r1["deleted_events"]), (2, 2))
        td, te = r1["deleted_deliveries"], r1["deleted_events"]
        for _ in range(5):
            r = self.store.cleanup_expired(retention_seconds=30 * 86400, batch_limit=2)
            td += r["deleted_deliveries"]; te += r["deleted_events"]
        self.assertEqual((td, te), (3, 8))
        self.assertEqual({r[0] for r in self._q("SELECT event_id FROM event_outbox")}, {"ep", "es", "ef"})
        self.assertEqual(set(self._q("SELECT event_id, status FROM event_deliveries")), {("ep", "pending"), ("es", "sending")})
        self.assertEqual(len(self._q("SELECT id FROM event_subscriptions WHERE active=1")), 1)

    def test_concurrent_subscribe_and_cleanup_orderings(self) -> None:
        auth = SimpleNamespace(principal=SimpleNamespace(tenant_id="t1", principal_id="u1"))
        req = {"name": "chatgpt.job.completed", "arguments": {}, "delivery": {"mode": "webhook", "url": "https://events.example.test/cb", "secret": "whsec_" + "B" * 32}, "ttlMs": 3600_000}
        with patch.object(self.store, "_verify_callback", return_value=None):
            sid = self.store.subscribe(auth, req)["id"]
            with self.store._db() as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("UPDATE event_subscriptions SET expires_at=? WHERE id=?", (int(self.now[0]) - 1, sid))
                for i in range(2):
                    _ev(db, f"er{i}", int(self.now[0]) - 10 + i); _dl(db, f"er{i}", sid, "pending")
            hold = sqlite3.connect(self.db_path, timeout=10.0)
            hold.execute("BEGIN IMMEDIATE")
            got, orig = threading.Event(), self.store._connect
            def trk():
                c = orig(); got.set(); return c
            w = threading.Thread(target=lambda: self.store.subscribe(auth, req))
            with patch.object(self.store, "_connect", side_effect=trk):
                w.start(); self.assertTrue(got.wait(2))
            hold.execute("UPDATE event_subscriptions SET active=0, generation=generation+1 WHERE id=?", (sid,))
            hold.execute("UPDATE event_deliveries SET status='failed', last_status=410 WHERE event_id='er0'")
            hold.commit(); hold.close(); w.join(10)
            self.assertEqual(self._q("SELECT active, generation FROM event_subscriptions WHERE id=?", (sid,))[0], (1, 2))
            self.assertEqual(self._q("SELECT count(*) FROM event_deliveries WHERE subscription_id=? AND status='failed' AND last_status=410", (sid,))[0][0], 2)
            with self.store._db() as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("UPDATE event_subscriptions SET expires_at=? WHERE id=?", (int(self.now[0]) - 1, sid))
                _ev(db, "erf", int(self.now[0]) - 5); _dl(db, "erf", sid, "pending")
            hold = sqlite3.connect(self.db_path, timeout=10.0)
            hold.execute("BEGIN IMMEDIATE"); got.clear(); out: list[dict[str, int]] = []
            w = threading.Thread(target=lambda: out.append(self.store.cleanup_expired()))
            with patch.object(self.store, "_connect", side_effect=trk):
                w.start(); self.assertTrue(got.wait(2))
            hold.execute("UPDATE event_subscriptions SET expires_at=?, active=1 WHERE id=?", (int(self.now[0]) + 3600, sid))
            hold.commit(); hold.close(); w.join(10)
            self.assertEqual(out[0]["expired_subscriptions"], 0)
            self.assertEqual(self._q("SELECT active, generation FROM event_subscriptions WHERE id=?", (sid,))[0], (1, 2))
            self.assertEqual(self._q("SELECT status FROM event_deliveries WHERE event_id='erf'")[0][0], "pending")

    def test_expired_sub_deliveries_fail_in_bounded_batches(self) -> None:
        exp = int(self.now[0]) - 10
        with self.store._db() as db:
            db.execute("BEGIN IMMEDIATE")
            _sub(db, self.store, "sub_e", exp, exp - 100)
            for i in range(5):
                _ev(db, f"ee{i}", exp - 50 + i); _dl(db, f"ee{i}", "sub_e", "pending")
        self.assertEqual(self.store.cleanup_expired(batch_limit=2)["expired_subscriptions"], 1)
        self.assertEqual(self._q("SELECT count(*) FROM event_deliveries WHERE status='failed' AND last_status=410")[0][0], 2)
        self.assertEqual(self._q("SELECT count(*) FROM event_deliveries WHERE status='pending'")[0][0], 3)
        self.store.cleanup_expired(batch_limit=2); self.store.cleanup_expired(batch_limit=2)
        self.assertEqual(self._q("SELECT count(*) FROM event_deliveries WHERE status='failed' AND last_status=410")[0][0], 5)
        self.assertEqual(self._q("SELECT count(*) FROM event_deliveries WHERE status='pending'")[0][0], 0)

    def test_dispatcher_retention_forwarding_and_logging(self) -> None:
        for bad in (60, True):
            self.assertRaises(ValueError, MCPEventDispatcher, self.store, retention_seconds=bad)  # type: ignore[arg-type]
        class Stop:
            n = 0
            def is_set(self): self.n += 1; return self.n > 3
        calls = []
        sp = SimpleNamespace(cleanup_expired=lambda **kw: (calls.append(kw), {"expired_subscriptions": 1, "deleted_deliveries": 2, "deleted_events": 3, "deleted_subscriptions": 0, "deleted_verifications": 4})[1], deliver_pending=lambda *, limit, authorize=None: 0)
        with patch("src.session_ops.mcp_event_dispatcher.logging.info") as log:
            MCPEventDispatcher(sp, poll_seconds=0.05, retention_seconds=7 * 86400)._run(Stop())
        self.assertEqual(calls, [{"retention_seconds": 7 * 86400}])
        log.assert_called_once(); self.assertIn("deleted_events=%d", log.call_args.args[0])
        self.assertEqual(log.call_args.args[1:], (1, 2, 3, 0, 4))
        lc = []
        leg = SimpleNamespace(cleanup_expired=lambda: (lc.append(1), {})[1], deliver_pending=lambda *, limit, authorize=None: 0)
        with patch("src.session_ops.mcp_event_dispatcher.logging.info") as log:
            MCPEventDispatcher(leg, poll_seconds=0.05)._run(Stop())
        self.assertEqual(len(lc), 1); log.assert_not_called()

    def test_server_config_retention_env_parsing(self) -> None:
        base = {"SO_MCP_ISSUER": "https://auth.example.test/realms/demo", "SO_MCP_AUDIENCE": "https://mcp.example.test/so-mcp", "SO_MCP_DB": self.db_path, "SO_MCP_TENANT_CLAIM": "tenant_id"}
        with patch.dict(os.environ, base, clear=True):
            self.assertIsNone(load_events_retention_seconds()); self.assertNotIn("events_retention_seconds", load_config())
        with patch.dict(os.environ, {**base, EVENTS_RETENTION_SECONDS_ENV: "604800"}, clear=True):
            self.assertEqual(load_events_retention_seconds(), 604800); self.assertEqual(load_config()["events_retention_seconds"], 604800)
        for bad in ("abc", "86399", "31536001", "-1"):
            with patch.dict(os.environ, {**base, EVENTS_RETENTION_SECONDS_ENV: bad}, clear=True):
                self.assertRaises(RuntimeError, load_events_retention_seconds)
