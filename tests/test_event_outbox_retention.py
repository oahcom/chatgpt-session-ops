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


def _insert_outbox(db: sqlite3.Connection, event_id: str, created_at: float) -> None:
    db.execute(
        "INSERT INTO event_outbox(event_id,event_key,tenant_id,principal_id,name,data_json,created_at) "
        "VALUES(?,?,?,?,?,?,?)",
        (
            event_id,
            f"test:key:{event_id}",
            "tenant-a",
            "issuer:user-a",
            "chatgpt.job.completed",
            json.dumps({"job_id": f"job-{event_id}", "status": "succeeded"}),
            created_at,
        ),
    )


class EventOutboxRetentionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self._tmp.name) / "events.sqlite3")
        self.now = [2_000_000_000.0]
        self.store = MCPEventsStore(
            self.db_path,
            encryption_key=b"k" * 32,
            clock=lambda: self.now[0],
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_created_at_index_created_idempotently(self) -> None:
        with sqlite3.connect(self.db_path) as conn:
            indexes = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='event_outbox'"
                ).fetchall()
            }
        self.assertIn("idx_event_outbox_created_at", indexes)
        # Re-initializing an existing DB remains idempotent.
        MCPEventsStore(self.db_path, encryption_key=b"k" * 32, clock=lambda: self.now[0])

    def test_batch_limit_validation(self) -> None:
        for bad in (0, -1, 10001, True, False, "10"):
            with self.assertRaises(ValueError):
                self.store.cleanup_expired(batch_limit=bad)  # type: ignore[arg-type]

    def test_bounded_batch_cleanup_preserves_pending_and_active_invariants(self) -> None:
        old_ts = self.now[0] - 40 * 86400
        fresh_ts = self.now[0] - 60
        with self.store._db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "INSERT INTO event_subscriptions("
                "id,tenant_id,principal_id,name,arguments_json,callback_url,secret_enc,expires_at,active,generation,created_at"
                ") VALUES(?,?,?,?,?,?,?,?,1,1,?)",
                (
                    "sub_active",
                    "tenant-a",
                    "issuer:user-a",
                    "chatgpt.job.completed",
                    "{}",
                    "https://events.example.test/active",
                    self.store._encrypt_secret("sub_active", "whsec_" + "A" * 32),
                    None,
                    int(old_ts),
                ),
            )
            # 5 unreferenced expired events (oldest first: evt_0..evt_4)
            for idx in range(5):
                _insert_outbox(db, f"evt_{idx}", old_ts + idx)
            # 1 expired event with a pending delivery (MUST NOT be deleted)
            _insert_outbox(db, "evt_pending", old_ts + 10)
            db.execute(
                "INSERT INTO event_deliveries(event_id,subscription_id,status,generation) VALUES(?,?,'pending',1)",
                ("evt_pending", "sub_active"),
            )
            # 1 expired event with a sending delivery (MUST NOT be deleted)
            _insert_outbox(db, "evt_sending", old_ts + 11)
            db.execute(
                "INSERT INTO event_deliveries(event_id,subscription_id,status,generation) VALUES(?,?,'sending',1)",
                ("evt_sending", "sub_active"),
            )
            # 3 expired events with terminal deliveries
            for idx in range(3):
                eid = f"evt_term_{idx}"
                _insert_outbox(db, eid, old_ts + 20 + idx)
                db.execute(
                    "INSERT INTO event_deliveries(event_id,subscription_id,status,generation) VALUES(?,?,'delivered',1)",
                    (eid, "sub_active"),
                )
            # 1 fresh unreferenced event (MUST NOT be deleted)
            _insert_outbox(db, "evt_fresh", fresh_ts)

        # First bounded pass with batch_limit=2
        res1 = self.store.cleanup_expired(retention_seconds=30 * 86400, batch_limit=2)
        self.assertEqual(res1["deleted_deliveries"], 2)
        self.assertEqual(res1["deleted_events"], 2)

        # Drain remaining expired rows across bounded passes
        total_del = res1["deleted_deliveries"]
        total_ev = res1["deleted_events"]
        for _ in range(5):
            r = self.store.cleanup_expired(retention_seconds=30 * 86400, batch_limit=2)
            total_del += r["deleted_deliveries"]
            total_ev += r["deleted_events"]
        self.assertEqual(total_del, 3)
        self.assertEqual(total_ev, 8)  # 5 unreferenced + 3 terminal

        with sqlite3.connect(self.db_path) as conn:
            remaining_events = {
                row[0] for row in conn.execute("SELECT event_id FROM event_outbox").fetchall()
            }
            remaining_deliveries = {
                (row[0], row[1])
                for row in conn.execute("SELECT event_id, status FROM event_deliveries").fetchall()
            }
            active_subs = conn.execute(
                "SELECT id FROM event_subscriptions WHERE active=1"
            ).fetchall()

        self.assertEqual(remaining_events, {"evt_pending", "evt_sending", "evt_fresh"})
        self.assertEqual(
            remaining_deliveries,
            {("evt_pending", "pending"), ("evt_sending", "sending")},
        )
        self.assertEqual(len(active_subs), 1)

    def test_concurrent_subscription_renewal_is_not_expired_or_failed(self) -> None:
        expires_at = int(self.now[0]) - 1
        with self.store._db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "INSERT INTO event_subscriptions("
                "id,tenant_id,principal_id,name,arguments_json,callback_url,secret_enc,expires_at,active,generation,created_at"
                ") VALUES(?,?,?,?,?,?,?,?,1,1,?)",
                (
                    "sub_renewed", "tenant-a", "issuer:user-a", "chatgpt.job.completed",
                    "{}", "https://events.example.test/renewed",
                    self.store._encrypt_secret("sub_renewed", "whsec_" + "R" * 32),
                    expires_at, int(self.now[0]),
                ),
            )
            _insert_outbox(db, "evt_renewed", int(self.now[0]) - 10)
            db.execute(
                "INSERT INTO event_deliveries(event_id,subscription_id,status,generation) "
                "VALUES('evt_renewed','sub_renewed','pending',1)"
            )

        # Hold the SQLite writer lock while cleanup starts. Commit a renewal
        # before releasing it; cleanup must then observe the renewed expiry.
        renewal_conn = sqlite3.connect(self.db_path, timeout=10.0)
        renewal_conn.execute("BEGIN IMMEDIATE")
        started = threading.Event()
        results: list[dict[str, int]] = []
        errors: list[BaseException] = []

        def run_cleanup() -> None:
            started.set()
            try:
                results.append(self.store.cleanup_expired())
            except BaseException as exc:
                errors.append(exc)

        worker = threading.Thread(target=run_cleanup)
        worker.start()
        self.assertTrue(started.wait(2))
        renewal_conn.execute(
            "UPDATE event_subscriptions SET expires_at=?, active=1 WHERE id='sub_renewed'",
            (int(self.now[0]) + 86400,),
        )
        renewal_conn.commit()
        renewal_conn.close()
        worker.join(10)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["expired_subscriptions"], 0)

        with sqlite3.connect(self.db_path) as conn:
            subscription = conn.execute(
                "SELECT active, expires_at FROM event_subscriptions WHERE id='sub_renewed'"
            ).fetchone()
            delivery = conn.execute(
                "SELECT status, lease_until, lease_token FROM event_deliveries "
                "WHERE event_id='evt_renewed' AND subscription_id='sub_renewed'"
            ).fetchone()
        self.assertEqual(subscription, (1, int(self.now[0]) + 86400))
        self.assertEqual(delivery, ("pending", None, None))

    def test_dispatcher_retention_forwarding_and_info_logging(self) -> None:
        with self.assertRaises(ValueError):
            MCPEventDispatcher(self.store, retention_seconds=60)
        with self.assertRaises(ValueError):
            MCPEventDispatcher(self.store, retention_seconds=True)  # type: ignore[arg-type]

        class RecordingStore:
            def __init__(self, stats):
                self.calls = []
                self.stats = stats

            def cleanup_expired(self, **kwargs):
                self.calls.append(kwargs)
                return self.stats

            def deliver_pending(self, *, limit, authorize=None):
                return 0

        class OneLoopStop:
            def __init__(self):
                self.n = 0

            def is_set(self):
                self.n += 1
                return self.n > 3

        # Explicit retention_seconds forwarded and positive counts logged.
        store_pos = RecordingStore({
            "expired_subscriptions": 1,
            "deleted_deliveries": 2,
            "deleted_events": 3,
            "deleted_subscriptions": 0,
            "deleted_verifications": 4,
        })
        disp = MCPEventDispatcher(store_pos, poll_seconds=0.05, retention_seconds=7 * 86400)
        with patch("src.session_ops.mcp_event_dispatcher.logging.info") as log_info:
            disp._run(OneLoopStop())
        self.assertEqual(store_pos.calls, [{"retention_seconds": 7 * 86400}])
        log_info.assert_called_once()
        self.assertIn("deleted_events=%d", log_info.call_args.args[0])
        self.assertEqual(log_info.call_args.args[1:], (1, 2, 3, 0, 4))

        # Zero counts do not emit noisy INFO log; None retention calls without kwargs.
        class LegacyFakeStore:
            def __init__(self):
                self.called = 0

            def cleanup_expired(self):
                self.called += 1
                return {
                    "expired_subscriptions": 0,
                    "deleted_deliveries": 0,
                    "deleted_events": 0,
                    "deleted_subscriptions": 0,
                    "deleted_verifications": 0,
                }

            def deliver_pending(self, *, limit, authorize=None):
                return 0

        legacy = LegacyFakeStore()
        disp_default = MCPEventDispatcher(legacy, poll_seconds=0.05)
        with patch("src.session_ops.mcp_event_dispatcher.logging.info") as log_info:
            disp_default._run(OneLoopStop())
        self.assertEqual(legacy.called, 1)
        log_info.assert_not_called()

    def test_server_config_retention_env_parsing(self) -> None:
        base_env = {
            "SO_MCP_ISSUER": "https://auth.example.test/realms/demo",
            "SO_MCP_AUDIENCE": "https://mcp.example.test/so-mcp",
            "SO_MCP_DB": self.db_path,
            "SO_MCP_TENANT_CLAIM": "tenant_id",
        }
        with patch.dict(os.environ, base_env, clear=True):
            self.assertIsNone(load_events_retention_seconds())
            cfg = load_config()
            self.assertNotIn("events_retention_seconds", cfg)

        with patch.dict(os.environ, {**base_env, EVENTS_RETENTION_SECONDS_ENV: "604800"}, clear=True):
            self.assertEqual(load_events_retention_seconds(), 604800)
            cfg = load_config()
            self.assertEqual(cfg["events_retention_seconds"], 604800)

        for bad in ("abc", "86399", "31536001", "-1"):
            with patch.dict(os.environ, {**base_env, EVENTS_RETENTION_SECONDS_ENV: bad}, clear=True):
                with self.assertRaises(RuntimeError):
                    load_events_retention_seconds()


if __name__ == "__main__":
    unittest.main()
