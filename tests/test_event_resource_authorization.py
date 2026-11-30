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
                job_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, principal_id TEXT NOT NULL,
                status TEXT NOT NULL, terminal_version INTEGER NOT NULL, error_json TEXT,
                completed_at TEXT, outcome_unknown INTEGER NOT NULL DEFAULT 0
            )""")
            db.executemany("""INSERT INTO chatgpt_jobs
                (job_id,tenant_id,principal_id,status,terminal_version,error_json,completed_at,outcome_unknown)
                VALUES(?,?,?,?,?,?,?,?)""", [
                ("job-a", "tenant-a", "owner-a", "succeeded", 1, None, "2026-11-30T00:00:00Z", 0),
                ("job-b", "tenant-b", "owner-b", "failed", 1, '{"code":"OTHER"}', "2026-11-30T00:00:00Z", 0),
                ("job-c", "tenant-a", "owner-a", "failed", 1, '{"code":"CANCELLED"}', "2026-11-30T00:00:00Z", 0),
            ])
            db.commit()
        finally:
            db.close()

    def tearDown(self):
        self.tmp.cleanup()

    def authorize(self, principal, event_name, *, job_id=None, work_item_id=None, event_data=None):
        if event_data is None:
            if event_name.startswith("chatgpt.job."):
                status = {
                    "chatgpt.job.completed": "succeeded",
                    "chatgpt.job.failed": "failed",
                    "chatgpt.job.cancelled": "cancelled",
                }.get(event_name)
                with sqlite3.connect(self.database) as db:
                    row = db.execute(
                        "SELECT completed_at,outcome_unknown,error_json FROM chatgpt_jobs WHERE job_id=?",
                        (job_id,),
                    ).fetchone()
                if row is None:
                    event_data = {"job_id": job_id, "status": status, "terminal_version": 1}
                else:
                    error = json.loads(row[2]) if row[2] is not None else {}
                    event_data = {
                        "job_id": job_id, "status": status, "terminal_version": 1,
                        "completed_at": row[0], "outcome_unknown": bool(row[1]),
                    }
                    if isinstance(error.get("code"), str):
                        event_data["error_code"] = error["code"]
            elif event_name.startswith("chatgpt.work_item."):
                event_data = {
                    "work_item_id": work_item_id,
                    "status": event_name.rsplit(".", 1)[1],
                }
        return authorize_event_resources(
            self.store, tenant_id=principal.tenant_id, principal_id=principal.principal_id,
            event_name=event_name, job_id=job_id, work_item_id=work_item_id,
            event_data=event_data,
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
        with sqlite3.connect(self.database) as db:
            db.execute("UPDATE work_items SET status='completed' WHERE work_item_id=?", (self.item.work_item_id,))
        self.assertTrue(self.authorize(
            self.owner, "chatgpt.work_item.completed", work_item_id=self.item.work_item_id,
        ))
        self.assertFalse(self.authorize(
            self.owner, "chatgpt.job.completed", job_id="job-a",
            work_item_id=self.item.work_item_id,
        ))

    def _set_job(self, job_id, *, status, terminal_version=1, error_json=None,
                 tenant_id="tenant-a", principal_id="owner-a"):
        with sqlite3.connect(self.database) as db:
            db.execute(
                "UPDATE chatgpt_jobs SET status=?,terminal_version=?,error_json=?,tenant_id=?,principal_id=? WHERE job_id=?",
                (status, terminal_version, error_json, tenant_id, principal_id, job_id),
            )

    def test_authoritative_completed_failed_and_cancelled_events_are_allowed(self):
        self.assertTrue(self.authorize(self.owner, "chatgpt.job.completed", job_id="job-a"))
        self.assertTrue(self.authorize(self.other, "chatgpt.job.failed", job_id="job-b"))
        self.assertTrue(self.authorize(self.owner, "chatgpt.job.cancelled", job_id="job-c"))

    def test_unknown_job_event_name_is_rejected(self):
        self.assertFalse(self.authorize(self.owner, "chatgpt.job.paused", job_id="job-a"))

    def test_persisted_status_and_event_name_must_match(self):
        self.assertFalse(self.authorize(self.owner, "chatgpt.job.completed", job_id="job-b"))
        self._set_job("job-a", status="succeeded")
        self.assertFalse(self.authorize(self.owner, "chatgpt.job.failed", job_id="job-a"))

    def test_cancelled_classification_uses_authoritative_error_json(self):
        self.assertFalse(self.authorize(self.other, "chatgpt.job.cancelled", job_id="job-b"))
        self.assertFalse(self.authorize(self.owner, "chatgpt.job.failed", job_id="job-c"))

    def test_terminal_version_must_be_present_exact_and_current(self):
        for event_data in (
            {"job_id": "job-a", "status": "succeeded"},
            {"job_id": "job-a", "status": "succeeded", "terminal_version": 2},
            {"job_id": "job-a", "status": "succeeded", "terminal_version": 0},
        ):
            self.assertFalse(self.authorize(
                self.owner, "chatgpt.job.completed", job_id="job-a", event_data=event_data,
            ))
        self._set_job("job-a", status="succeeded", terminal_version=2)
        self.assertFalse(self.authorize(
            self.owner, "chatgpt.job.completed", job_id="job-a",
            event_data={"job_id": "job-a", "status": "succeeded", "terminal_version": 1},
        ))

    def test_event_payload_status_cannot_override_persisted_status(self):
        self.assertFalse(self.authorize(
            self.owner, "chatgpt.job.completed", job_id="job-a",
            event_data={"job_id": "job-a", "status": "failed", "terminal_version": 1},
        ))

    def test_job_tenant_and_principal_are_checked_against_authoritative_row(self):
        self.assertFalse(self.authorize(self.other, "chatgpt.job.completed", job_id="job-a"))
        self._set_job("job-a", status="succeeded", tenant_id="tenant-b", principal_id="owner-a")
        self.assertFalse(self.authorize(self.owner, "chatgpt.job.completed", job_id="job-a"))

    def test_mixed_job_and_work_item_identity_is_rejected(self):
        self.assertFalse(self.authorize(
            self.owner, "chatgpt.job.completed", job_id="job-a",
            work_item_id=self.item.work_item_id,
        ))
        self.assertFalse(self.authorize(
            self.owner, "chatgpt.work_item.completed", work_item_id=self.item.work_item_id,
            event_data={"work_item_id": self.item.work_item_id, "status": "completed", "job_id": "job-a"},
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
        with sqlite3.connect(self.database) as db:
            db.execute("UPDATE work_items SET status='completed' WHERE work_item_id=?", (self.item.work_item_id,))
        with self.events._db() as db:
            db.execute("BEGIN IMMEDIATE")
            for event_id, name, data, sub in (
                ("evt_typed_job", "chatgpt.job.completed",
                 {"job_id": "job-a", "status": "succeeded", "terminal_version": 1,
                  "completed_at": "2026-11-30T00:00:00Z", "outcome_unknown": False}, job_sub["id"]),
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

    def _set_work_item_status(self, status):
        with sqlite3.connect(self.database) as db:
            db.execute("UPDATE work_items SET status=? WHERE work_item_id=?", (status, self.item.work_item_id))

    def test_work_item_terminal_event_requires_matching_persisted_status(self):
        cases = (("active", "completed", False), ("active", "cancelled", False),
                 ("completed", "cancelled", False), ("cancelled", "completed", False),
                 ("completed", "completed", True), ("cancelled", "cancelled", True))
        for persisted, claimed, expected in cases:
            with self.subTest(persisted=persisted, claimed=claimed):
                self._set_work_item_status(persisted)
                result = self.authorize(
                    self.owner, f"chatgpt.work_item.{claimed}", work_item_id=self.item.work_item_id,
                )
                self.assertIs(result, expected)

    def _job_payload(self, job_id="job-a", event_name="chatgpt.job.completed"):
        status = {"chatgpt.job.completed": "succeeded", "chatgpt.job.failed": "failed",
                  "chatgpt.job.cancelled": "cancelled"}[event_name]
        with sqlite3.connect(self.database) as db:
            row = db.execute("SELECT completed_at,outcome_unknown,error_json FROM chatgpt_jobs WHERE job_id=?", (job_id,)).fetchone()
        payload = {"job_id": job_id, "status": status, "terminal_version": 1,
                   "completed_at": row[0], "outcome_unknown": bool(row[1])}
        error = json.loads(row[2]) if row[2] is not None else {}
        if isinstance(error.get("code"), str):
            payload["error_code"] = error["code"]
        return payload

    def test_job_completed_at_must_match_authoritative_row(self):
        payload = self._job_payload()
        self.assertTrue(self.authorize(self.owner, "chatgpt.job.completed", job_id="job-a", event_data=payload))
        for mutate in (lambda p: p.update(completed_at="tampered"), lambda p: p.pop("completed_at")):
            changed = dict(payload); mutate(changed)
            self.assertFalse(self.authorize(self.owner, "chatgpt.job.completed", job_id="job-a", event_data=changed))
        with sqlite3.connect(self.database) as db:
            db.execute("UPDATE chatgpt_jobs SET completed_at=NULL WHERE job_id='job-a'")
        payload = self._job_payload()
        self.assertTrue(self.authorize(self.owner, "chatgpt.job.completed", job_id="job-a", event_data=payload))
        payload["completed_at"] = "unexpected"
        self.assertFalse(self.authorize(self.owner, "chatgpt.job.completed", job_id="job-a", event_data=payload))

    def test_job_outcome_unknown_requires_exact_boolean_equivalence(self):
        payload = self._job_payload()
        self.assertTrue(self.authorize(self.owner, "chatgpt.job.completed", job_id="job-a", event_data=payload))
        with sqlite3.connect(self.database) as db:
            db.execute("UPDATE chatgpt_jobs SET outcome_unknown=1 WHERE job_id='job-a'")
        payload = self._job_payload()
        self.assertTrue(self.authorize(self.owner, "chatgpt.job.completed", job_id="job-a", event_data=payload))
        payload["outcome_unknown"] = False
        self.assertFalse(self.authorize(self.owner, "chatgpt.job.completed", job_id="job-a", event_data=payload))
        payload["outcome_unknown"] = True
        payload["outcome_unknown"] = "false"
        self.assertFalse(self.authorize(self.owner, "chatgpt.job.completed", job_id="job-a", event_data=payload))

    def test_job_error_code_presence_and_value_are_authoritative(self):
        self.assertTrue(self.authorize(self.other, "chatgpt.job.failed", job_id="job-b"))
        payload = self._job_payload("job-b", "chatgpt.job.failed")
        payload["error_code"] = "ALTERED"
        self.assertFalse(self.authorize(self.other, "chatgpt.job.failed", job_id="job-b", event_data=payload))
        payload = self._job_payload()
        self.assertTrue(self.authorize(self.owner, "chatgpt.job.completed", job_id="job-a", event_data=payload))
        payload["error_code"] = None
        self.assertFalse(self.authorize(self.owner, "chatgpt.job.completed", job_id="job-a", event_data=payload))
        payload["error_code"] = "UNPERSISTED"
        self.assertFalse(self.authorize(self.owner, "chatgpt.job.completed", job_id="job-a", event_data=payload))
        with sqlite3.connect(self.database) as db:
            db.execute("UPDATE chatgpt_jobs SET error_json=? WHERE job_id='job-a'", ('{"code":"AUTHORITATIVE"}',))
        payload = self._job_payload()
        self.assertTrue(self.authorize(self.owner, "chatgpt.job.completed", job_id="job-a", event_data=payload))
        payload.pop("error_code")
        self.assertFalse(self.authorize(self.owner, "chatgpt.job.completed", job_id="job-a", event_data=payload))

    def test_cancelled_job_requires_persisted_cancel_code_and_matching_metadata(self):
        self.assertTrue(self.authorize(self.owner, "chatgpt.job.cancelled", job_id="job-c"))
        payload = self._job_payload("job-c", "chatgpt.job.cancelled")
        payload["completed_at"] = "wrong"
        self.assertFalse(self.authorize(self.owner, "chatgpt.job.cancelled", job_id="job-c", event_data=payload))

    def test_unknown_event_type_and_missing_typed_resource_fail_closed(self):
        self.assertFalse(self.authorize(self.owner, "chatgpt.unknown", job_id="job-a"))
        self.assertFalse(self.authorize(self.owner, "chatgpt.job.completed"))
        self.assertFalse(self.authorize(self.owner, "chatgpt.work_item.completed"))


if __name__ == "__main__":
    unittest.main()
