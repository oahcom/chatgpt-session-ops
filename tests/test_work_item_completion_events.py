from __future__ import annotations

import base64
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src.session_ops.authority import Principal, PrincipalRecord, SecureWorkItemStore, StaticPrincipalDirectory
from src.session_ops.mcp_events import MCPEventsStore


class Callback:
    def __init__(self) -> None:
        self.requests: list[tuple[str, bytes, dict[str, str]]] = []

    def post(self, url: str, body: bytes, headers: dict[str, str]):
        self.requests.append((url, body, dict(headers)))
        payload = json.loads(body)
        if payload.get("type") == "verification":
            return 200, json.dumps({"challenge": payload["challenge"]}).encode()
        return 204, b""


class WorkItemCompletionEventTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.database = Path(self.tmp.name) / "work-items.sqlite3"
        self.callback = Callback()
        self.events = MCPEventsStore(
            str(self.database),
            encryption_key=b"k" * 32,
            post_json=self.callback.post,
        )
        self.principal = Principal("tenant-a", "owner-a")
        self.delegate = Principal("tenant-a", "delegate-a")
        self.store = SecureWorkItemStore(
            self.database,
            principal_directory=StaticPrincipalDirectory([
                PrincipalRecord("delegate-a", "tenant-a"),
            ]),
            completion_event_publisher=self.events.publish_work_item_terminal_in_transaction,
            completion_event_notifier=self.events.notify_dispatcher,
        )
        self.store.initialize()

    def _subscribe(
        self,
        callback_url: str = "https://events.example.test/work-item-completed",
        principal: Principal | None = None,
        job_id: str | None = None,
    ) -> str:
        principal = principal or self.principal
        auth = SimpleNamespace(principal=SimpleNamespace(
            tenant_id=principal.tenant_id,
            principal_id=principal.principal_id,
        ))
        delivery = {
            "mode": "webhook",
            "url": callback_url,
            "secret": "whsec_" + base64.b64encode(b"s" * 32).decode(),
        }
        with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
            subscription = self.events.subscribe(auth, {
                "name": "chatgpt.work_item.completed",
                "arguments": ({"work_item_id": job_id} if job_id else {}),
                "delivery": delivery,
            })
        return subscription["id"]

    def _create_linked_item(self):
        item = self.store.create_work_item(self.principal)
        session_id = "12345678-1234-4234-8234-123456789abc"
        attempt_id = "att_12345678-1234-4234-8234-123456789abc"
        self.store._record_trusted_landing(
            session_id,
            match="confirmed",
            evidence_complete=True,
            work_item_id=item.work_item_id,
            attempt_id=attempt_id,
        )
        self.store.link_session(self.principal, session_id, item.work_item_id, attempt_id)
        return item, session_id

    def test_work_item_commit_wakes_dispatcher_only_after_outbox_is_durable(self):
        item, _session_id = self._create_linked_item()
        wakeup = __import__("threading").Event()
        self.events.set_dispatcher_wakeup(wakeup.set)
        notified = []

        def notify_after_commit():
            with self.events._db() as db:
                row = db.execute(
                    "SELECT count(*) AS n FROM event_outbox WHERE event_key=?",
                    (f"chatgpt.work_item.terminal:{item.work_item_id}",),
                ).fetchone()
            notified.append(row["n"])
            wakeup.set()

        self.store._completion_event_notifier = notify_after_commit
        self.store.finish_work_item(self.principal, item.work_item_id, status="completed")
        self.assertEqual(notified, [1])
        self.assertTrue(wakeup.is_set())

    def test_notifier_failure_after_work_item_commit_does_not_fail_operation(self):
        item = self.store.create_work_item(self.principal)
        self.store._completion_event_notifier = lambda: (_ for _ in ()).throw(RuntimeError("wake failed"))
        with self.assertLogs("so-mcp.authority", level="ERROR") as captured:
            result = self.store.finish_work_item(self.principal, item.work_item_id, "completed")
        self.assertEqual(result.status, "completed")
        self.assertTrue(any("dispatcher notification failed after WorkItem commit" in line
                            for line in captured.output))
        with self.events._db() as db:
            row = db.execute(
                "SELECT name,data_json FROM event_outbox WHERE event_key=?",
                ("chatgpt.work_item.terminal:" + item.work_item_id,),
            ).fetchone()
            count = db.execute(
                "SELECT COUNT(*) FROM event_outbox WHERE event_key=?",
                ("chatgpt.work_item.terminal:" + item.work_item_id,),
            ).fetchone()[0]
        self.assertIsNotNone(row)
        self.assertEqual(count, 1)
        self.assertEqual(row["name"], "chatgpt.work_item.completed")

    def test_terminal_transition_atomically_enqueues_one_event_for_work_item(self):
        self._subscribe()
        item, source_session = self._create_linked_item()
        result = self.store.finish_work_item(self.principal, item.work_item_id, "completed")
        self.assertEqual(result.status, "completed")
        historical_links = self.store.list_sessions(self.principal, item.work_item_id, include_unlinked=True)
        self.assertEqual(len(historical_links), 1)
        self.assertIsNotNone(historical_links[0].unlinked_at)
        self.assertIsNone(self.store.get_active_link(self.principal, source_session))
        with self.events._db() as db:
            event = db.execute("SELECT * FROM event_outbox").fetchone()
            delivery = db.execute("SELECT status FROM event_deliveries").fetchone()
        payload = json.loads(event["data_json"])
        self.assertEqual(event["tenant_id"], self.principal.tenant_id)
        self.assertEqual(event["principal_id"], self.principal.principal_id)
        self.assertEqual(payload["work_item_id"], item.work_item_id)
        self.assertEqual(payload["status"], "completed")
        self.assertEqual(payload["source_conversation_ids"], [source_session])
        self.assertNotIn("conversation_id", payload)
        self.assertEqual(delivery["status"], "pending")
        self.assertEqual(self.events.deliver_pending(), 1)
        with self.events._db() as db:
            delivered = db.execute("SELECT status FROM event_deliveries").fetchone()["status"]
        self.assertEqual(delivered, "delivered")
        callback_event = json.loads(self.callback.requests[-1][1])
        self.assertEqual(callback_event["data"]["work_item_id"], item.work_item_id)
        self.assertEqual(self.callback.requests[-1][0], "https://events.example.test/work-item-completed")
    def test_multiple_linked_sessions_are_payload_context_not_delivery_routes(self):
        first_session = "12345678-1234-4234-8234-123456789abc"
        second_session = "22345678-1234-4234-8234-123456789abc"
        self._subscribe("https://events.example.test/chat-one")
        self._subscribe("https://events.example.test/chat-two")
        item, _ = self._create_linked_item()
        second_attempt = "att_22345678-1234-4234-8234-123456789abc"
        self.store._record_trusted_landing(
            second_session,
            match="confirmed",
            evidence_complete=True,
            work_item_id=item.work_item_id,
            attempt_id=second_attempt,
        )
        self.store.link_session(self.principal, second_session, item.work_item_id, second_attempt)
        self.store.finish_work_item(self.principal, item.work_item_id, "completed")
        with self.events._db() as db:
            event_count = db.execute("SELECT count(*) FROM event_outbox").fetchone()[0]
            delivery_count = db.execute("SELECT count(*) FROM event_deliveries").fetchone()[0]
            payload = json.loads(db.execute("SELECT data_json FROM event_outbox").fetchone()[0])
        self.assertEqual(event_count, 1)
        self.assertEqual(delivery_count, 2)
        self.assertEqual(set(payload["source_conversation_ids"]), {first_session, second_session})
        self.assertEqual(self.events.deliver_pending(), 2)
        delivered = [(url, json.loads(body)["data"]) for url, body, _headers in self.callback.requests
                     if json.loads(body).get("type") != "verification"]
        self.assertEqual({url for url, _data in delivered}, {
            "https://events.example.test/chat-one", "https://events.example.test/chat-two"})
        self.assertTrue(all(set(data["source_conversation_ids"]) == {first_session, second_session}
                            for _url, data in delivered))
    def test_each_subscribed_work_chat_receives_owner_events_via_its_callback(self):
        self._subscribe("https://events.example.test/first")
        self._subscribe("https://events.example.test/other")
        item, _ = self._create_linked_item()
        self.store.finish_work_item(self.principal, item.work_item_id, "completed")
        self.assertEqual(self.events.deliver_pending(), 2)
        delivered = [(url, json.loads(body)["data"]) for url, body, _headers in self.callback.requests
                     if json.loads(body).get("type") != "verification"]
        self.assertEqual({url for url, _data in delivered}, {
            "https://events.example.test/first", "https://events.example.test/other"})
        self.assertTrue(all(data["work_item_id"] == item.work_item_id for _url, data in delivered))
        self.assertTrue(all("conversation_id" not in data for _url, data in delivered))

    def test_subscription_resource_and_event_type_isolation(self):
        item_a = self.store.create_work_item(self.principal)
        item_b = self.store.create_work_item(self.principal)
        tenant_b = Principal("tenant-b", "owner-b")
        item_c = self.store.create_work_item(tenant_b)
        sub_a = self._subscribe("https://events.example.test/resource-a", job_id=item_a.work_item_id)
        sub_b = self._subscribe("https://events.example.test/resource-b", job_id=item_b.work_item_id)
        sub_c = self._subscribe(
            "https://events.example.test/tenant-b", principal=tenant_b,
            job_id=item_c.work_item_id,
        )
        job_auth = SimpleNamespace(principal=SimpleNamespace(
            tenant_id=self.principal.tenant_id, principal_id=self.principal.principal_id,
        ))
        with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
            job_sub = self.events.subscribe(job_auth, {
                "name": "chatgpt.job.completed", "arguments": {"job_id": "job-one"},
                "delivery": {
                    "mode": "webhook", "url": "https://events.example.test/job-only",
                    "secret": "whsec_" + base64.b64encode(b"j" * 32).decode(),
                },
            })
            job_sub_two = self.events.subscribe(job_auth, {
                "name": "chatgpt.job.completed", "arguments": {"job_id": "job-two"},
                "delivery": {
                    "mode": "webhook", "url": "https://events.example.test/job-only-two",
                    "secret": "whsec_" + base64.b64encode(b"k" * 32).decode(),
                },
            })

        self.store.finish_work_item(self.principal, item_a.work_item_id, "completed")
        self.store.finish_work_item(self.principal, item_b.work_item_id, "completed")
        self.store.finish_work_item(tenant_b, item_c.work_item_id, "completed")

        # Add one real trigger-produced Job event for the same principal.
        with self.events._db() as db:
            db.execute("""CREATE TABLE chatgpt_jobs (
                job_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, principal_id TEXT NOT NULL,
                status TEXT NOT NULL, completed_at TEXT, error_json TEXT,
                outcome_unknown INTEGER NOT NULL DEFAULT 0,
                terminal_version INTEGER NOT NULL DEFAULT 0
            )""")
            db.execute("BEGIN IMMEDIATE")
            self.events.install_job_terminal_event_triggers_in_transaction(db)
            db.execute(
                "INSERT INTO chatgpt_jobs(job_id,tenant_id,principal_id,status) VALUES('job-one','tenant-a','owner-a','running')"
            )
            db.execute(
                "INSERT INTO chatgpt_jobs(job_id,tenant_id,principal_id,status) VALUES('job-two','tenant-a','owner-a','running')"
            )
            db.execute(
                "UPDATE chatgpt_jobs SET status='succeeded',completed_at='2026-11-30T00:00:00Z' WHERE job_id='job-one'"
            )
            db.execute(
                "UPDATE chatgpt_jobs SET status='succeeded',completed_at='2026-11-30T00:00:00Z' WHERE job_id='job-two'"
            )
            db.commit()

        with self.events._db() as db:
            rows = db.execute(
                """SELECT s.id,s.tenant_id,e.event_key,e.name FROM event_deliveries d
                   JOIN event_subscriptions s ON s.id=d.subscription_id
                   JOIN event_outbox e ON e.event_id=d.event_id"""
            ).fetchall()
        by_subscription = {}
        for row in rows:
            by_subscription.setdefault(row["id"], set()).add((row["event_key"], row["name"]))
        self.assertEqual(by_subscription[sub_a], {
            (f"chatgpt.work_item.terminal:{item_a.work_item_id}", "chatgpt.work_item.completed"),
        })
        self.assertEqual(by_subscription[sub_b], {
            (f"chatgpt.work_item.terminal:{item_b.work_item_id}", "chatgpt.work_item.completed"),
        })
        self.assertEqual(by_subscription[sub_c], {
            (f"chatgpt.work_item.terminal:{item_c.work_item_id}", "chatgpt.work_item.completed"),
        })
        self.assertEqual(by_subscription[job_sub["id"]], {
            ("chatgpt.job.terminal:job-one:1", "chatgpt.job.completed"),
        })
        self.assertEqual(by_subscription[job_sub_two["id"]], {
            ("chatgpt.job.terminal:job-two:1", "chatgpt.job.completed"),
        })

    def test_work_item_publisher_rejects_untrusted_identity_and_metadata_without_writes(self):
        from src.session_ops.authority import UnconfirmedSession

        def reject(work_item_id, *, status="completed", tenant="tenant-a", principal="owner-a",
                   terminalize=True, source_ids=None, expected=ValueError):
            with self.events._db() as db:
                db.execute("BEGIN IMMEDIATE")
                if terminalize and work_item_id != "wi_missing":
                    db.execute(
                        "UPDATE work_items SET status='completed',updated_at='2026-11-30T00:00:00Z' WHERE work_item_id=?",
                        (work_item_id,),
                    )
                before = (
                    db.execute("SELECT COUNT(*) FROM event_outbox").fetchone()[0],
                    db.execute("SELECT COUNT(*) FROM event_deliveries").fetchone()[0],
                )
                with self.assertRaises(expected):
                    self.events.publish_work_item_terminal_in_transaction(
                        db, tenant_id=tenant, principal_id=principal,
                        work_item_id=work_item_id, status=status,
                        completed_at="2099-01-01T00:00:00Z",
                        source_conversation_ids=source_ids,
                    )
                after = (
                    db.execute("SELECT COUNT(*) FROM event_outbox").fetchone()[0],
                    db.execute("SELECT COUNT(*) FROM event_deliveries").fetchone()[0],
                )
                self.assertEqual(after, before)
                db.rollback()

        reject("wi_missing")
        item = self.store.create_work_item(self.principal)
        reject(item.work_item_id, tenant="tenant-wrong")
        item = self.store.create_work_item(self.principal)
        reject(item.work_item_id, principal="owner-wrong")
        item = self.store.create_work_item(self.principal)
        reject(item.work_item_id, terminalize=False)
        item = self.store.create_work_item(self.principal)
        reject(item.work_item_id, status="cancelled")

        linked_item, session_id = self._create_linked_item()
        reject(linked_item.work_item_id, source_ids=(session_id,))
        reject(linked_item.work_item_id, source_ids=[""])
        reject(linked_item.work_item_id, source_ids=["not-a-conversation-id"], expected=UnconfirmedSession)
        reject(linked_item.work_item_id, source_ids=[session_id, session_id])

    def test_work_item_publisher_uses_authoritative_row_and_is_idempotent(self):
        item, session_id = self._create_linked_item()
        with self.events._db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "UPDATE work_items SET status='completed',updated_at='2026-11-30T00:00:00Z' WHERE work_item_id=?",
                (item.work_item_id,),
            )
            first = self.events.publish_work_item_terminal_in_transaction(
                db, tenant_id=self.principal.tenant_id, principal_id=self.principal.principal_id,
                work_item_id=item.work_item_id, status="completed",
                completed_at="caller-value-is-ignored",
            )
            self.assertTrue(db.in_transaction, "publisher must not commit the caller's transaction")
            second = self.events.publish_work_item_terminal_in_transaction(
                db, tenant_id=self.principal.tenant_id, principal_id=self.principal.principal_id,
                work_item_id=item.work_item_id, status="completed",
                completed_at="different-caller-value-is-ignored",
            )
            self.assertTrue(db.in_transaction, "idempotent publisher must retain caller transaction ownership")
            self.assertEqual(first, second)
            db.commit()
        with self.events._db() as db:
            rows = db.execute(
                "SELECT name,data_json FROM event_outbox WHERE event_key=?",
                (f"chatgpt.work_item.terminal:{item.work_item_id}",),
            ).fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["name"], "chatgpt.work_item.completed")
            payload = json.loads(rows[0]["data_json"])
            self.assertEqual(payload["completed_at"], "2026-11-30T00:00:00Z")
            self.assertEqual(payload["source_conversation_ids"], [session_id])
            self.assertNotIn("job_id", payload)
            self.assertEqual(db.execute(
                "SELECT COUNT(*) FROM event_outbox WHERE event_key LIKE 'chatgpt.job.terminal:%'"
            ).fetchone()[0], 0)
    def test_replay_backfill_targets_subscribed_work_chats_not_source_sessions(self):
        self.events.clock = lambda: 1000.0
        item, _session_id = self._create_linked_item()
        self.store.finish_work_item(self.principal, item.work_item_id, "completed")
        with self.events._db() as db:
            replay_event_id = db.execute(
                "SELECT event_id FROM event_outbox WHERE event_key=?",
                (f"chatgpt.work_item.terminal:{item.work_item_id}",),
            ).fetchone()["event_id"]
        self._subscribe("https://events.example.test/replay-first")
        self._subscribe("https://events.example.test/replay-other")
        with self.events._db() as db:
            rows = db.execute("SELECT s.callback_url FROM event_deliveries d JOIN event_subscriptions s "
                "ON s.id=d.subscription_id WHERE d.event_id=?", (replay_event_id,)).fetchall()
        self.assertEqual({row["callback_url"] for row in rows}, {
            "https://events.example.test/replay-first", "https://events.example.test/replay-other"})
    def test_empty_filter_subscription_uses_callback_as_destination(self):
        self._subscribe("https://events.example.test/subscribed-chat")
        item = self.store.create_work_item(self.principal)
        self.store.finish_work_item(self.principal, item.work_item_id, "completed")
        self.assertEqual(self.events.deliver_pending(), 1)
        delivered = [(url, json.loads(body)) for url, body, _headers in self.callback.requests
                     if json.loads(body).get("type") != "verification"]
        self.assertEqual(len(delivered), 1)
        self.assertEqual(delivered[0][0], "https://events.example.test/subscribed-chat")
        self.assertNotIn("conversation_id", delivered[0][1]["data"])
    def test_one_owner_callback_subscription_aggregates_multiple_distinct_workitems(self):
        self._subscribe()
        first, _ = self._create_linked_item()
        second = self.store.create_work_item(self.principal)
        self.store.finish_work_item(self.principal, first.work_item_id, "completed")
        self.store.finish_work_item(self.principal, second.work_item_id, "completed")
        self.assertEqual(self.events.deliver_pending(), 2)
        payloads = [json.loads(body)["data"] for _url, body, _headers in self.callback.requests
                    if json.loads(body).get("type") != "verification"]
        self.assertEqual({payload["work_item_id"] for payload in payloads}, {first.work_item_id, second.work_item_id})
    def test_owner_callback_does_not_receive_another_principals_workitems(self):
        self._subscribe()
        other = Principal("tenant-a", "another-owner")
        foreign = self.store.create_work_item(other)
        self.store.finish_work_item(other, foreign.work_item_id, "completed")
        self.assertEqual(self.events.deliver_pending(), 0)
    def test_multiple_owners_receive_only_their_events_at_their_callback_urls(self):
        other = Principal("tenant-a", "another-owner")
        self._subscribe("https://events.example.test/owner-a", principal=self.principal)
        self._subscribe("https://events.example.test/owner-b", principal=other)
        first = self.store.create_work_item(self.principal)
        second = self.store.create_work_item(other)
        self.store.finish_work_item(self.principal, first.work_item_id, "completed")
        self.store.finish_work_item(other, second.work_item_id, "completed")
        self.assertEqual(self.events.deliver_pending(), 2)
        delivered = [(url, json.loads(body)["data"]["work_item_id"]) for url, body, _headers in self.callback.requests
                     if json.loads(body).get("type") != "verification"]
        self.assertEqual(dict(delivered), {
            "https://events.example.test/owner-a": first.work_item_id,
            "https://events.example.test/owner-b": second.work_item_id})
    def test_multiple_owners_can_share_one_destination_chat_without_cross_delivery(self):
        other = Principal("tenant-a", "another-owner")
        shared_callback = "https://events.example.test/shared-work-chat"
        owner_a_subscription = self._subscribe(shared_callback, principal=self.principal)
        owner_b_subscription = self._subscribe(shared_callback, principal=other)
        self.assertNotEqual(owner_a_subscription, owner_b_subscription)

        first = self.store.create_work_item(self.principal)
        second = self.store.create_work_item(other)
        self.store.finish_work_item(self.principal, first.work_item_id, "completed")
        self.store.finish_work_item(other, second.work_item_id, "completed")

        self.assertEqual(self.events.deliver_pending(), 2)
        delivered = [
            (url, json.loads(body))
            for url, body, _headers in self.callback.requests
            if json.loads(body).get("type") != "verification"
        ]
        self.assertEqual(len(delivered), 2)
        self.assertEqual({url for url, _event in delivered}, {shared_callback})
        self.assertEqual(
            {event["data"]["work_item_id"] for _url, event in delivered},
            {first.work_item_id, second.work_item_id},
        )

        with self.events._db() as db:
            rows = db.execute(
                """SELECT e.event_id, e.principal_id AS event_principal,
                          s.principal_id AS subscription_principal
                   FROM event_deliveries d
                   JOIN event_outbox e ON e.event_id=d.event_id
                   JOIN event_subscriptions s ON s.id=d.subscription_id"""
            ).fetchall()
        self.assertEqual(len(rows), 2)
        owner_by_event = {row["event_id"]: row["event_principal"] for row in rows}
        subscription_owner_by_event = {
            row["event_id"]: row["subscription_principal"] for row in rows
        }
        self.assertEqual(owner_by_event, subscription_owner_by_event)
        self.assertEqual(
            set(owner_by_event.values()),
            {self.principal.principal_id, other.principal_id},
        )
        self.assertEqual(
            {event["eventId"] for _url, event in delivered}, set(owner_by_event)
        )

    def test_subscribed_chat_receives_completion_without_source_session_link(self):
        self._subscribe()
        item = self.store.create_work_item(self.principal)
        self.store.finish_work_item(self.principal, item.work_item_id, "completed")
        with self.events._db() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM event_outbox").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM event_deliveries").fetchone()[0], 1)
        self.assertEqual(self.events.deliver_pending(), 1)
        delivered = [json.loads(body)["data"] for _url, body, _headers in self.callback.requests
                     if json.loads(body).get("type") != "verification"]
        self.assertEqual(len(delivered), 1)
        self.assertNotIn("source_conversation_ids", delivered[0])
    def test_legacy_destination_subscriptions_are_disabled_on_schema_upgrade(self):
        self._subscribe()
        item = self.store.create_work_item(self.principal)
        self.store.finish_work_item(self.principal, item.work_item_id, "completed")
        with self.events._db() as db:
            db.execute("DROP TABLE event_schema_metadata")
        reopened = MCPEventsStore(str(self.database), encryption_key=b"k" * 32,
                                  post_json=self.callback.post)
        with reopened._db() as db:
            row = db.execute("SELECT active FROM event_subscriptions").fetchone()
            delivery = db.execute("SELECT status FROM event_deliveries").fetchone()
        self.assertEqual(row["active"], 0)
        self.assertEqual(delivery["status"], "failed")
    def test_delegated_completion_notifies_work_item_owner(self):
        self._subscribe(principal=self.principal)
        self._subscribe(
            "https://events.example.test/delegate",
            principal=self.delegate,
        )
        item, _session_id = self._create_linked_item()
        self.store.grant(self.principal, item.work_item_id, self.delegate.principal_id, "write")

        from src.session_ops.authority import NotAuthorized
        with self.assertRaises(NotAuthorized):
            self.store.finish_work_item(self.delegate, item.work_item_id, "completed")
        self.assertEqual(self.store.get_work_item(self.principal, item.work_item_id).status, "active")
        self.store.finish_work_item(self.principal, item.work_item_id, "completed")
        with self.events._db() as db:
            event = db.execute("SELECT tenant_id, principal_id FROM event_outbox").fetchone()
            deliveries = db.execute(
                "SELECT s.principal_id FROM event_deliveries d "
                "JOIN event_subscriptions s ON s.id=d.subscription_id"
            ).fetchall()
        self.assertEqual(event["tenant_id"], self.principal.tenant_id)
        self.assertEqual(event["principal_id"], self.principal.principal_id)
        self.assertEqual([row["principal_id"] for row in deliveries], [self.principal.principal_id])


    def test_cancelled_work_item_emits_failed_completion_event(self):
        self._subscribe()
        item, _session_id = self._create_linked_item()
        self.store.finish_work_item(self.principal, item.work_item_id, "cancelled")
        with self.events._db() as db:
            event = db.execute("SELECT data_json FROM event_outbox").fetchone()
        payload = json.loads(event["data_json"])
        self.assertEqual(payload["work_item_id"], item.work_item_id)
        self.assertEqual(payload["status"], "cancelled")
        self.assertEqual(payload["summary"], "Work item cancelled")

    def test_repeated_terminal_status_does_not_duplicate_completion_event(self):
        item, _session_id = self._create_linked_item()
        self.store.finish_work_item(self.principal, item.work_item_id, "completed", request_id="finish-once")
        self.store.finish_work_item(self.principal, item.work_item_id, "completed", request_id="finish-once")
        with self.events._db() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM event_outbox").fetchone()[0], 1)

    def test_event_insert_failure_rolls_back_terminal_transition(self):
        item, _session_id = self._create_linked_item()

        def fail_after_insert(db, **kwargs):
            self.events.publish_work_item_terminal_in_transaction(db, **kwargs)
            raise RuntimeError("injected outbox failure")

        store = SecureWorkItemStore(
            self.database,
            completion_event_publisher=fail_after_insert,
        )
        with self.assertRaisesRegex(RuntimeError, "injected outbox failure"):
            store.finish_work_item(self.principal, item.work_item_id, "completed")

        self.assertEqual(store.get_work_item(self.principal, item.work_item_id).status, "active")
        self.assertEqual(len(store.list_sessions(self.principal, item.work_item_id)), 1)
        with self.events._db() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM event_outbox").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM event_deliveries").fetchone()[0], 0)


    def test_delegate_cannot_subscribe_to_owner_work_item_filter(self):
        item = self.store.create_work_item(self.principal)
        delegate = Principal("tenant-a", "delegate-a")
        conn = self.store._connect()
        try:
            conn.execute(
                "INSERT INTO work_item_grants(work_item_id, principal_id, scope, granted_at) VALUES (?, ?, 'read', ?)",
                (item.work_item_id, delegate.principal_id, "2026-11-28T12:00:00Z"),
            )
        finally:
            conn.close()
        # The owner can target its own WorkItem explicitly.
        owner_delivery = {
            "mode": "webhook",
            "url": "https://events.example.test/owner-job",
            "secret": "whsec_" + base64.b64encode(b"o" * 32).decode(),
        }
        owner_auth = SimpleNamespace(principal=SimpleNamespace(
            tenant_id=self.principal.tenant_id,
            principal_id=self.principal.principal_id,
        ))
        with (
            patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"),
            patch.object(self.events, "_verify_callback") as owner_verify,
        ):
            self.events.subscribe(owner_auth, {
                "name": "chatgpt.work_item.completed",
                "arguments": {"work_item_id": item.work_item_id},
                "delivery": owner_delivery,
            })
        owner_verify.assert_called_once()

        delegate_auth = SimpleNamespace(principal=SimpleNamespace(
            tenant_id=delegate.tenant_id,
            principal_id=delegate.principal_id,
        ))
        delivery = {
            "mode": "webhook",
            "url": "https://events.example.test/delegate-job",
            "secret": "whsec_" + base64.b64encode(b"s" * 32).decode(),
        }
        with patch.object(self.events, "_verify_callback") as verify:
            with self.assertRaisesRegex(ValueError, "owned by the subscriber"):
                self.events.subscribe(delegate_auth, {
                    "name": "chatgpt.work_item.completed",
                    "arguments": {"work_item_id": item.work_item_id},
                    "delivery": delivery,
                })
        verify.assert_not_called()

    def test_require_owner_rejects_delegated_writer_even_with_write_grant(self):
        from src.session_ops.authority import NotAuthorized

        item = self.store.create_work_item(self.principal)
        self.store.grant(self.principal, item.work_item_id, self.delegate.principal_id, "write")
        self.store.require_owner(self.principal, item.work_item_id)
        with self.assertRaises(NotAuthorized):
            self.store.require_owner(self.delegate, item.work_item_id)

    def test_events_store_rejects_in_memory_database(self):
        with self.assertRaisesRegex(ValueError, "file-backed SQLite database"):
            MCPEventsStore(":memory:", encryption_key=b"k" * 32)

    def test_completion_event_belongs_to_owner_not_delegated_writer(self):
        from src.session_ops.authority import NotAuthorized

        def authorize_resource(*, tenant_id, principal_id, event_name, job_id, work_item_id, event_data):
            self.assertEqual(event_name, "chatgpt.work_item.completed")
            self.assertIsNone(job_id)
            self.assertEqual(work_item_id, item.work_item_id)
            self.assertEqual(event_data["work_item_id"], item.work_item_id)
            principal = Principal(tenant_id, principal_id)
            try:
                self.store.get_work_item(principal, work_item_id)
                return True
            except NotAuthorized:
                return False

        grantee = Principal("tenant-a", "writer-a")
        item, session_id = self._create_linked_item()
        conn = self.store._connect()
        try:
            conn.execute(
                "INSERT INTO work_item_grants(work_item_id, principal_id, scope, granted_at) VALUES (?, ?, 'write', ?)",
                (item.work_item_id, grantee.principal_id, "2026-11-28T12:00:00Z"),
            )
        finally:
            conn.close()

        # The WorkItem owner and delegated writer each have a subscription.
        self._subscribe()
        writer_auth = SimpleNamespace(principal=SimpleNamespace(
            tenant_id=grantee.tenant_id,
            principal_id=grantee.principal_id,
        ))
        writer_delivery = {
            "mode": "webhook",
            "url": "https://events.example.test/writer",
            "secret": "whsec_" + base64.b64encode(b"r" * 32).decode(),
        }
        with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
            self.events.subscribe(writer_auth, {
                "name": "chatgpt.work_item.completed",
                "arguments": {},
                "delivery": writer_delivery,
            })

        self.store.finish_work_item(self.principal, item.work_item_id, "completed")

        # Revoking the delegated write grant must not redirect the owner's
        # event to the delegate or leak it to the delegate's subscription.
        conn = self.store._connect()
        try:
            conn.execute(
                "DELETE FROM work_item_grants WHERE work_item_id=? AND principal_id=? AND scope='write'",
                (item.work_item_id, grantee.principal_id),
            )
        finally:
            conn.close()

        checked_principals = []
        def authorize(**kwargs):
            checked_principals.append(kwargs["principal_id"])
            return authorize_resource(**kwargs)

        self.assertEqual(self.events.deliver_pending(authorize=authorize), 1)
        self.assertEqual(checked_principals, [self.principal.principal_id])
        event_posts = [
            json.loads(body)
            for _url, body, _headers in self.callback.requests
            if "eventId" in json.loads(body)
        ]
        self.assertEqual(len(event_posts), 1)
        self.assertEqual(event_posts[0]["data"]["source_conversation_ids"], [session_id])
        with self.events._db() as db:
            rows = db.execute(
                """SELECT d.status, s.principal_id FROM event_deliveries d
                   JOIN event_subscriptions s ON s.id=d.subscription_id"""
            ).fetchall()
        self.assertEqual([(row["status"], row["principal_id"]) for row in rows], [
            ("delivered", self.principal.principal_id)
        ])

    def test_outbox_ingestion_time_is_independent_of_business_completion_time(self):
        now = 1_800_000_000
        self.events.clock = lambda: now
        self._subscribe()
        completed_at = "2020-01-01T00:00:00Z"
        item = self.store.create_work_item(self.principal)
        conn = self.store._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE work_items SET status='completed',updated_at=? WHERE work_item_id=?",
                (completed_at, item.work_item_id),
            )
            self.events.publish_work_item_terminal_in_transaction(
                conn,
                tenant_id=self.principal.tenant_id,
                principal_id=self.principal.principal_id,
                work_item_id=item.work_item_id,
                status="completed",
                completed_at="2099-01-01T00:00:00Z",
            )
            conn.commit()
        finally:
            conn.close()
        with self.events._db() as db:
            row = db.execute("SELECT created_at, data_json FROM event_outbox WHERE event_key=?", (f"chatgpt.work_item.terminal:{item.work_item_id}",)).fetchone()
        self.assertEqual(row["created_at"], now)
        self.assertEqual(json.loads(row["data_json"])["completed_at"], completed_at)
        self.events.cleanup_expired(retention_seconds=86400)
        with self.events._db() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM event_outbox WHERE event_key=?", (f"chatgpt.work_item.terminal:{item.work_item_id}",)).fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT status FROM event_deliveries WHERE event_id=(SELECT event_id FROM event_outbox WHERE event_key=?)", (f"chatgpt.work_item.terminal:{item.work_item_id}",)).fetchone()["status"], "pending")

    def test_transactional_publisher_rejects_a_different_database(self):
        other_db = Path(self.tmp.name) / "other.sqlite3"
        other_events = MCPEventsStore(str(other_db), encryption_key=b"z" * 32)
        conn = self.store._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            with self.assertRaisesRegex(ValueError, "same SQLite database"):
                other_events.publish_work_item_terminal_in_transaction(
                    conn,
                    tenant_id=self.principal.tenant_id,
                    principal_id=self.principal.principal_id,
                    work_item_id="wi_12345678-1234-4234-8234-123456789abc",
                    status="completed",
                    completed_at="2026-11-28T12:00:00Z",
                )
        finally:
            conn.rollback()
            conn.close()
