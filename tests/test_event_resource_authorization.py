from __future__ import annotations

import base64
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src.session_ops.authority import Principal, SecureWorkItemStore, authorize_event_resources
from src.session_ops.mcp_events import MCPEventsStore


class EventResourceAuthorizationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.database = Path(self.tmp.name) / "events.sqlite3"
        self.events = MCPEventsStore(str(self.database), encryption_key=b"a" * 32)
        self.store = SecureWorkItemStore(self.database)
        self.store.initialize()
        self.owner = Principal("tenant-a", "owner-a")
        self.other = Principal("tenant-b", "owner-b")
        self.item = self.store.create_work_item(self.owner)
        self.other_item = self.store.create_work_item(self.other)
        db = sqlite3.connect(self.database)
        try:
            db.execute("""CREATE TABLE chatgpt_jobs (
                job_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, principal_id TEXT NOT NULL
            )""")
            db.executemany("INSERT INTO chatgpt_jobs VALUES(?,?,?)", [
                ("job-a", "tenant-a", "owner-a"),
                ("job-b", "tenant-b", "owner-b"),
            ])
            db.commit()
        finally:
            db.close()

    def tearDown(self):
        self.tmp.cleanup()

    def authorize(self, principal, event_name, *, job_id=None, work_item_id=None):
        return authorize_event_resources(
            self.store, tenant_id=principal.tenant_id, principal_id=principal.principal_id,
            event_name=event_name, job_id=job_id, work_item_id=work_item_id,
        )

    def test_job_access_does_not_authorize_associated_work_item(self):
        self.assertFalse(self.authorize(
            self.owner, "chatgpt.job.completed", job_id="job-a",
            work_item_id=self.other_item.work_item_id,
        ))

    def test_work_item_access_does_not_authorize_associated_job(self):
        self.assertFalse(self.authorize(
            self.owner, "chatgpt.work_item.completed", job_id="job-b",
            work_item_id=self.item.work_item_id,
        ))

    def test_work_item_identifier_cannot_be_used_as_job_identifier(self):
        self.assertFalse(self.authorize(
            self.owner, "chatgpt.job.completed", job_id=self.item.work_item_id,
        ))

    def test_tenant_and_principal_mismatch_are_rejected(self):
        self.assertFalse(self.authorize(
            self.other, "chatgpt.job.completed", job_id="job-a",
        ))
        self.assertFalse(self.authorize(
            self.other, "chatgpt.work_item.completed", work_item_id=self.item.work_item_id,
        ))

    def test_authorized_job_and_work_item_resources_are_accepted(self):
        self.assertTrue(self.authorize(self.owner, "chatgpt.job.completed", job_id="job-a"))
        self.assertTrue(self.authorize(
            self.owner, "chatgpt.work_item.completed", work_item_id=self.item.work_item_id,
        ))
        self.assertTrue(self.authorize(
            self.owner, "chatgpt.job.completed", job_id="job-a",
            work_item_id=self.item.work_item_id,
        ))

    def test_authorized_subscribers_receive_their_typed_resource_events(self):
        requests = []
        def post_json(_url, body, _headers):
            payload = json.loads(body)
            requests.append(payload)
            if payload.get("type") == "verification":
                return 200, json.dumps({"challenge": payload["challenge"]}).encode()
            return 204, b""
        self.events.post_json = post_json
        auth = SimpleNamespace(principal=SimpleNamespace(
            tenant_id="tenant-a", principal_id="owner-a",
        ))
        delivery = {
            "mode": "webhook", "url": "https://events.example.test/typed",
            "secret": "whsec_" + base64.b64encode(b"s" * 32).decode(),
        }
        with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
            job_sub = self.events.subscribe(auth, {
                "name": "chatgpt.job.completed", "arguments": {"job_id": "job-a"},
                "delivery": delivery,
            })
            item_sub = self.events.subscribe(auth, {
                "name": "chatgpt.work_item.completed",
                "arguments": {"work_item_id": self.item.work_item_id},
                "delivery": {**delivery, "url": "https://events.example.test/typed-work-item"},
            })
        with self.events._db() as db:
            db.execute("BEGIN IMMEDIATE")
            for event_id, name, data, sub in (
                ("evt_typed_job", "chatgpt.job.completed",
                 {"job_id": "job-a", "status": "succeeded"}, job_sub["id"]),
                ("evt_typed_work_item", "chatgpt.work_item.completed",
                 {"work_item_id": self.item.work_item_id, "status": "completed"}, item_sub["id"]),
            ):
                db.execute(
                    "INSERT INTO event_outbox(event_id,event_key,tenant_id,principal_id,name,data_json,created_at) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (event_id, "test-fixture:" + event_id, "tenant-a", "owner-a", name,
                     json.dumps(data, separators=(",", ":"), sort_keys=True),
                     int(self.events.clock())),
                )
                generation = db.execute(
                    "SELECT generation FROM event_subscriptions WHERE id=?", (sub,),
                ).fetchone()["generation"]
                db.execute(
                    "INSERT INTO event_deliveries(event_id,subscription_id,status,generation) "
                    "VALUES(?,?,'pending',?)", (event_id, sub, generation),
                )
        self.assertEqual(self.events.deliver_pending(authorize=lambda **kwargs: authorize_event_resources(
            self.store, **kwargs
        )), 2)
        delivered = [payload for payload in requests if "eventId" in payload]
        self.assertEqual({payload["eventId"] for payload in delivered}, {
            "evt_typed_job", "evt_typed_work_item",
        })

    def test_unknown_event_type_and_missing_typed_resource_fail_closed(self):
        self.assertFalse(self.authorize(self.owner, "chatgpt.unknown", job_id="job-a"))
        self.assertFalse(self.authorize(self.owner, "chatgpt.job.completed"))
        self.assertFalse(self.authorize(self.owner, "chatgpt.work_item.completed"))


if __name__ == "__main__":
    unittest.main()
