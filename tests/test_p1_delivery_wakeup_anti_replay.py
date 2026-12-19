from __future__ import annotations

import json
import tempfile
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src.session_ops import mcp_events, wakeup
from src.session_ops.events_store.delivery_wakeup import MAX_DELIVERY_ATTEMPTS

KEY = b"k" * 32
AUTH = SimpleNamespace(
    principal=SimpleNamespace(tenant_id="tenant-test", principal_id="principal-test")
)


class DeliveryWakeupAntiReplayTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.database = str(Path(self.temp.name) / "events.sqlite3")
        self.now = [1_800_000_000]
        self.webhook_posts: list[str] = []

        def fake_post(url: str, body: bytes, headers: dict[str, str]):
            payload = json.loads(body.decode("utf-8"))
            if payload.get("type") == "verification":
                return 200, json.dumps({"challenge": payload["challenge"]}).encode("utf-8")
            self.webhook_posts.append(headers["webhook-id"])
            return 200, b"ok"

        self.store = mcp_events.MCPEventsStore(
            self.database, encryption_key=KEY, clock=lambda: self.now[0], post_json=fake_post
        )
        self._gate_reader = patch.object(
            mcp_events.MCPEventsStore,
            "_load_research_gate",
            autospec=True,
            return_value={"classification": "SKIP_RESEARCH", "decision_status": "READY"},
        )
        self._gate_reader.start()
        self.addCleanup(self._gate_reader.stop)

    def _subscribe_session(self) -> str:
        return self.store.subscribe(
            AUTH,
            {
                "name": "chatgpt.work_item.completed",
                "arguments": {},
                "delivery": {"mode": "session", "account": "test-account", "target_role": "Implementer"},
            },
        )["id"]

    def _subscribe_webhook(self) -> str:
        return self.store.subscribe(
            AUTH,
            {
                "name": "chatgpt.work_item.completed",
                "arguments": {},
                "delivery": {
                    "mode": "webhook",
                    "url": "https://example.invalid/hook",
                    "secret": "whsec_" + "s" * 32,
                },
            },
        )["id"]

    def _seed_expired_sending(
        self, sub_id: str, event_id: str, *, attempts: int = 1, inflight_state: str | None = None
    ) -> None:
        now = self.now[0]
        payload = {
            "work_item_id": "wi-" + event_id,
            "status": "completed",
            "summary": "test",
            "job_id": "job-" + event_id,
            "execution": {"job_id": "job-" + event_id, "execution_attempt_id": "attempt-" + event_id},
            "chain_depth": 0,
        }
        with self.store._db() as db:
            db.execute(
                """INSERT INTO event_outbox
                   (event_id,event_key,tenant_id,principal_id,name,data_json,created_at)
                   VALUES(?,?,?,?,?,?,?)""",
                (event_id, "test:" + event_id, "tenant-test", "principal-test",
                 "chatgpt.work_item.completed", json.dumps(payload), now - 120),
            )
            db.execute(
                """INSERT INTO event_deliveries
                   (event_id,subscription_id,status,attempts,next_attempt_at,
                    lease_until,lease_token,generation)
                   SELECT ?,id,'sending',?,0,?,?,generation
                   FROM event_subscriptions WHERE id=?""",
                (event_id, attempts, now - 10, "tok-" + event_id, sub_id),
            )
            if inflight_state is not None:
                wk_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"session-wakeup:{event_id}:{sub_id}"))
                db.execute(
                    """INSERT INTO session_wakeup_inflight
                       (wakeup_id,event_id,subscription_id,state,created_at,updated_at)
                       VALUES(?,?,?,?,?,?)""",
                    (wk_id, event_id, sub_id, inflight_state, now - 60, now - 60),
                )

    def _delivery_row(self, event_id: str, sub_id: str):
        with self.store._db() as db:
            return db.execute(
                "SELECT * FROM event_deliveries WHERE event_id=? AND subscription_id=?",
                (event_id, sub_id),
            ).fetchone()

    def test_active_inflight_states_never_reset_or_replayed(self):
        sub_id = self._subscribe_session()
        for state in ("sending", "accepted", "uncertain"):
            with self.subTest(inflight_state=state):
                event_id = f"evt-{state}"
                self._seed_expired_sending(sub_id, event_id, attempts=1, inflight_state=state)
                calls = []
                with patch.object(
                    wakeup, "send_session_wakeup", side_effect=lambda *a, **kw: calls.append((a, kw))
                ):
                    self.store._deliver_pending_locked()
                row = self._delivery_row(event_id, sub_id)
                self.assertEqual(calls, [])
                self.assertEqual(row["status"], "sending")
                self.assertEqual(row["lease_token"], "tok-" + event_id)

    def test_prepared_inflight_recovers_and_delivers_once(self):
        sub_id = self._subscribe_session()
        event_id = "evt-prepared"
        self._seed_expired_sending(sub_id, event_id, attempts=1, inflight_state="prepared")
        calls = []

        def fake_send(payload, *, work_item_id, account, target_role, **kwargs):
            calls.append((payload["event_id"], work_item_id))
            return {
                "wakeup_id": payload["wakeup_id"], "event_id": payload["event_id"],
                "work_item_id": work_item_id, "decision": "FINISH", "reason": "ok",
                "next_role": None, "result_ref": None, "expected_state": "completed",
            }

        with patch.object(wakeup, "send_session_wakeup", fake_send):
            self.store._deliver_pending_locked()
        row = self._delivery_row(event_id, sub_id)
        self.assertEqual(calls, [(event_id, "wi-" + event_id)])
        self.assertEqual(row["status"], "delivered")

    def test_prepared_inflight_hits_max_attempts_and_inactive_sub_cleanup(self):
        sub_id = self._subscribe_session()
        self._seed_expired_sending(
            sub_id, "evt-max", attempts=MAX_DELIVERY_ATTEMPTS, inflight_state="prepared"
        )
        self._seed_expired_sending(sub_id, "evt-inactive", attempts=1, inflight_state="prepared")
        with self.store._db() as db:
            db.execute("UPDATE event_subscriptions SET active=0 WHERE id=?", (sub_id,))
        calls = []
        with patch.object(
            wakeup, "send_session_wakeup", side_effect=lambda *a, **kw: calls.append((a, kw))
        ):
            self.store._deliver_pending_locked()
        self.assertEqual(calls, [])
        row_max = self._delivery_row("evt-max", sub_id)
        self.assertEqual((row_max["status"], row_max["last_status"]), ("failed", 599))
        row_inactive = self._delivery_row("evt-inactive", sub_id)
        self.assertEqual((row_inactive["status"], row_inactive["last_status"]), ("failed", 410))

    def test_webhook_expired_lease_recovers_and_exhausted_fails_599(self):
        sub_id = self._subscribe_webhook()
        self._seed_expired_sending(sub_id, "evt-wh-ok", attempts=1, inflight_state=None)
        self._seed_expired_sending(
            sub_id, "evt-wh-max", attempts=MAX_DELIVERY_ATTEMPTS, inflight_state=None
        )
        self.store._deliver_pending_locked()
        self.assertEqual(self.webhook_posts, ["evt-wh-ok"])
        self.assertEqual(self._delivery_row("evt-wh-ok", sub_id)["status"], "delivered")
        row_max = self._delivery_row("evt-wh-max", sub_id)
        self.assertEqual((row_max["status"], row_max["last_status"]), ("failed", 599))


if __name__ == "__main__":
    unittest.main()
