from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src.session_ops import mcp_events, wakeup


KEY = b"k" * 32
AUTH = SimpleNamespace(
    principal=SimpleNamespace(tenant_id="tenant-test", principal_id="principal-test")
)


class SessionDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.database = str(Path(self.temp.name) / "events.sqlite3")
        self.now = [1_800_000_000]
        self.store = mcp_events.MCPEventsStore(
            self.database, encryption_key=KEY, clock=lambda: self.now[0]
        )

    def _subscribe(self):
        result = self.store.subscribe(AUTH, {
            "name": "chatgpt.work_item.completed",
            "arguments": {},
            "delivery": {
                "mode": "session",
                "account": "test-account",
                "target_role": "executor",
            },
        })
        return result["id"]

    def _event(self, event_id, work_item_id, *, chain_depth=0, created_at=None):
        created_at = self.now[0] if created_at is None else created_at
        with self.store._db() as db:
            db.execute(
                """INSERT INTO event_outbox
                   (event_id,event_key,tenant_id,principal_id,name,data_json,created_at)
                   VALUES(?,?,?,?,?,?,?)""",
                (
                    event_id, "test:" + event_id, "tenant-test", "principal-test",
                    "chatgpt.work_item.completed",
                    json.dumps({
                        "work_item_id": work_item_id,
                        "status": "completed",
                        "summary": "test",
                        "chain_depth": chain_depth,
                    }),
                    created_at,
                ),
            )
            db.execute(
                """INSERT OR IGNORE INTO event_deliveries
                   (event_id,subscription_id,status,generation)
                   SELECT ?,id,'pending',generation FROM event_subscriptions WHERE id=?""",
                (event_id, self.subscription_id),
            )

    def _rows(self):
        with self.store._db() as db:
            return db.execute(
                """SELECT d.*, i.state AS inflight_state
                   FROM event_deliveries d
                   LEFT JOIN session_wakeup_inflight i
                     ON i.event_id=d.event_id AND i.subscription_id=d.subscription_id
                   ORDER BY d.event_id"""
            ).fetchall()

    def _fake_success(self, calls):
        def fake(payload, *, work_item_id, account, target_role, **kwargs):
            calls.append((payload["event_id"], work_item_id, account, target_role))
            return {"decision": "FINISH"}
        return fake

    def test_duplicate_event_wakes_once(self):
        self.subscription_id = self._subscribe()
        self._event("evt-duplicate", "wi-duplicate")
        calls = []
        with patch.object(wakeup, "send_session_wakeup", self._fake_success(calls)):
            self.store._deliver_pending_locked()
            self.store._deliver_pending_locked()
        self.assertEqual(len(calls), 1)
        self.assertEqual(
            self._rows()[0]["status"], "delivered"
        )

    def test_out_of_order_events_do_not_execute_out_of_order(self):
        self.subscription_id = self._subscribe()
        self._event("evt-first", "wi-ordered", created_at=self.now[0])
        self._event("evt-second", "wi-ordered", created_at=self.now[0] + 1)
        calls = []
        with patch.object(wakeup, "send_session_wakeup", self._fake_success(calls)):
            self.store._deliver_pending_locked(limit=1)
            self.assertEqual([item[0] for item in calls], ["evt-first"])
            self.store._deliver_pending_locked(limit=1)
        self.assertEqual([item[0] for item in calls], ["evt-first", "evt-second"])

    def test_quota_exhaustion_pauses_and_is_observable(self):
        self.subscription_id = self._subscribe()
        self._event("evt-quota", "wi-quota")

        def quota(*args, **kwargs):
            raise wakeup.TransportFailure(wakeup.FAIL_RATE_LIMIT, "quota", True)

        with patch.object(wakeup, "send_session_wakeup", quota):
            self.store._deliver_pending_locked()

        row = self._rows()[0]
        self.assertEqual(row["status"], "pending")
        self.assertGreater(row["next_attempt_at"], self.now[0])
        self.assertEqual(row["last_status"], 429)

    def test_chain_depth_four_rejects_derivation(self):
        self.subscription_id = self._subscribe()
        self._event("evt-depth-four", "wi-depth-four", chain_depth=4)
        calls = []
        with patch.object(wakeup, "send_session_wakeup", self._fake_success(calls)):
            self.store._deliver_pending_locked()
        row = self._rows()[0]
        self.assertEqual(row["status"], "dead")
        self.assertEqual(calls, [])
        with self.store._db() as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM event_deliveries WHERE event_id='evt-depth-four'"
                ).fetchone()[0],
                1,
            )

    def test_retry_limit_enters_dead_and_cannot_be_revived(self):
        self.subscription_id = self._subscribe()
        self._event("evt-retry-limit", "wi-retry-limit")
        with self.store._db() as db:
            db.execute(
                """UPDATE event_deliveries SET attempts=5, status='pending'
                   WHERE event_id='evt-retry-limit' AND subscription_id=?""",
                (self.subscription_id,),
            )
        calls = []

        def transient(*args, **kwargs):
            calls.append(1)
            raise wakeup.TransportFailure(wakeup.FAIL_UNKNOWN, "temporary", True)

        with patch.object(wakeup, "send_session_wakeup", transient):
            self.store._deliver_pending_locked()
        row = self._rows()[0]
        self.assertEqual(row["status"], "failed")
        self.assertEqual(calls, [])
        with patch.object(wakeup, "send_session_wakeup", transient):
            self.store._deliver_pending_locked()
        self.assertEqual(calls, [])

    def test_crash_recovers_from_outbox(self):
        self.subscription_id = self._subscribe()
        self._event("evt-crash-recovery", "wi-crash")
        with self.store._db() as db:
            db.execute(
                """UPDATE event_deliveries SET status='sending', lease_until=?
                   WHERE event_id='evt-crash-recovery' AND subscription_id=?""",
                (self.now[0] - 1, self.subscription_id),
            )

        # A prepared intent is recoverable: no send was started, and the
        # outbox/delivery row remains the sole source of work.
        self.store = mcp_events.MCPEventsStore(
            self.database, encryption_key=KEY, clock=lambda: self.now[0]
        )
        calls = []
        with patch.object(wakeup, "send_session_wakeup", self._fake_success(calls)):
            self.store._deliver_pending_locked()
        self.assertEqual(len(calls), 1)
        self.assertEqual(self._rows()[0]["status"], "delivered")


if __name__ == "__main__":
    unittest.main()
