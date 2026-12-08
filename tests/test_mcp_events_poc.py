"""Protocol and storage tests for the isolated ChatGPT MCP Events PoC."""
import base64
import io
import json
import multiprocessing
import os
import sqlite3
import tempfile
import time
import threading
import unittest
import uuid
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src.session_ops.mcp_events import (
    EVENT_SCHEMA_VERSION,
    CallbackEndpointError,
    MCPEventsStore,
    _post_public_https,
    _secret_key,
)
from src.session_ops.mcp_event_dispatcher import MCPEventDispatcher


def _deliver_in_separate_process(database, encryption_key, now, result_queue):
    store = MCPEventsStore(
        database,
        post_json=lambda _url, _body, _headers: (204, b""),
        encryption_key=encryption_key,
        clock=lambda: now,
    )
    try:
        result_queue.put(("ok", store.deliver_pending(limit=1)))
    except Exception as exc:  # pragma: no cover - child-process diagnostic
        result_queue.put(("error", repr(exc)))


class TestCallbackEndToEndDeadline(unittest.TestCase):
    def test_one_absolute_deadline_covers_dns_and_transport(self):
        observed = {}
        url = "https://callback.example.test/events"

        def resolve(_url, _description, *, deadline):
            observed["dns_deadline"] = deadline
            time.sleep(0.02)
            return "93.184.216.34"

        class FakePinnedHandler:
            def __init__(self, pinned_ip, *, deadline):
                observed["pinned_ip"] = pinned_ip
                observed["handler_deadline"] = deadline

            def cancel_deadlines(self):
                observed["cancelled"] = True

        class FakeResponse:
            status = 204

            def geturl(self):
                return url

            def read(self, _limit):
                return b""

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        class FakeOpener:
            def open(self, _request, *, timeout):
                observed["transport_timeout"] = timeout
                return FakeResponse()

        started = time.monotonic()
        with (
            patch(
                "src.session_ops.mcp_events._resolve_validated_address",
                side_effect=resolve,
            ),
            patch(
                "src.session_ops.mcp_events._PinnedHTTPSHandler",
                FakePinnedHandler,
            ),
            patch(
                "src.session_ops.mcp_events.urllib.request.build_opener",
                return_value=FakeOpener(),
            ),
        ):
            status, body = _post_public_https(url, b"{}", {}, timeout=0.2)

        self.assertEqual((status, body), (204, b""))
        self.assertEqual(observed["dns_deadline"], observed["handler_deadline"])
        self.assertEqual(observed["pinned_ip"], "93.184.216.34")
        self.assertLess(observed["transport_timeout"], 0.2)
        self.assertTrue(observed["cancelled"])
        self.assertLessEqual(observed["dns_deadline"] - started, 0.22)
        self.assertGreaterEqual(observed["dns_deadline"] - started, 0.19)


class FakeCallback:
    def __init__(self):
        self.requests = []
        self.fail_statuses = []

    def post(self, url, body, headers):
        self.requests.append((url, body, dict(headers)))
        if self.fail_statuses:
            return self.fail_statuses.pop(0), b"{}"
        payload = json.loads(body)
        if payload.get("type") == "verification":
            return 200, json.dumps({"challenge": payload["challenge"]}).encode()
        return 204, b""


class MCPEventsCallbackTransportTests(unittest.TestCase):
    def test_http_error_response_body_is_closed_after_bounded_read(self):
        class CloseErrorBody(io.BytesIO):
            def close(self):
                super().close()
                raise OSError("simulated response close failure")

        response_body = CloseErrorBody(b"callback unavailable")

        class HTTPErrorOpener:
            def open(self, request, timeout):
                raise urllib.error.HTTPError(
                    request.full_url,
                    503,
                    "Service Unavailable",
                    {},
                    response_body,
                )

        with patch(
            "src.session_ops.mcp_events._resolve_validated_address",
            return_value="93.184.216.34",
        ), patch(
            "src.session_ops.mcp_events.urllib.request.build_opener",
            return_value=HTTPErrorOpener(),
        ):
            status, body = _post_public_https(
                "https://callback.example.test/events",
                b"{}",
                {},
                timeout=0.1,
            )

        self.assertEqual(status, 503)
        self.assertEqual(body, b"callback unavailable")
        self.assertTrue(response_body.closed)

    def test_http_error_close_failure_does_not_mask_response_read_error(self):
        class ReadAndCloseErrorBody:
            def __init__(self):
                self.close_called = False

            def read(self, _limit=-1):
                raise OSError("simulated response read failure")

            def close(self):
                self.close_called = True
                raise OSError("simulated response close failure")

        response_body = ReadAndCloseErrorBody()

        class HTTPErrorOpener:
            def open(self, request, timeout):
                raise urllib.error.HTTPError(
                    request.full_url,
                    503,
                    "Service Unavailable",
                    {},
                    response_body,
                )

        with patch(
            "src.session_ops.mcp_events._resolve_validated_address",
            return_value="93.184.216.34",
        ), patch(
            "src.session_ops.mcp_events.urllib.request.build_opener",
            return_value=HTTPErrorOpener(),
        ):
            with self.assertRaisesRegex(OSError, "simulated response read failure"):
                _post_public_https(
                    "https://callback.example.test/events",
                    b"{}",
                    {},
                    timeout=0.1,
                )

        self.assertTrue(response_body.close_called)


class MCPEventsStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "events.sqlite3")
        self.callback = FakeCallback()
        self.store = MCPEventsStore(self.db, post_json=self.callback.post, encryption_key=b"k" * 32)
        self.auth = SimpleNamespace(
            principal=SimpleNamespace(tenant_id="tenant-a", principal_id="issuer:user-a")
        )
        self.delivery = {
            "mode": "webhook",
            "url": "https://events.example.test/callback/abc",
            "secret": "whsec_" + base64.b64encode(b"s" * 32).decode(),
        }

    def tearDown(self):
        self.tmp.cleanup()

    def subscribe(self, **kwargs):
        return self.store.subscribe(self.auth, {
            "name": "chatgpt.job.completed",
            "arguments": kwargs,
            "delivery": self.delivery,
        })

    def _insert_job_event_fixture(self, *args, **kwargs):
        tenant_id, principal_id, job_id, summary = args[:4]
        event_id = kwargs.get("event_id") or ("evt_test_" + uuid.uuid4().hex)
        status = kwargs.get("status", "succeeded")
        event_name = "chatgpt.job.completed"
        data = {"job_id": job_id, "status": status, "summary": summary,
                "completed_at": kwargs.get("completed_at", "2026-11-30T00:00:00Z")}
        for key in ("error_code", "outcome_unknown", "source_conversation_ids"):
            if kwargs.get(key) is not None:
                data[key] = kwargs[key]
        with self.store._db() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                "SELECT tenant_id,principal_id,name,data_json FROM event_outbox WHERE event_id=?",
                (event_id,),
            ).fetchone()
            canonical_data = json.dumps(data, separators=(",", ":"), sort_keys=True)
            if existing is not None and (
                existing["tenant_id"], existing["principal_id"], existing["name"], existing["data_json"]
            ) != (tenant_id, principal_id, event_name, canonical_data):
                raise ValueError("event_id was reused with a different event")
            if existing is None:
                db.execute(
                    "INSERT INTO event_outbox(event_id,event_key,tenant_id,principal_id,name,data_json,created_at) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (event_id, "test-fixture:event:" + event_id, tenant_id, principal_id,
                     event_name, canonical_data,
                     float(self.store.clock())),
                )
                subs = db.execute(
                    "SELECT id,generation,arguments_json FROM event_subscriptions "
                    "WHERE tenant_id=? AND principal_id=? AND name=? AND active=1",
                    (tenant_id, principal_id, event_name),
                ).fetchall()
                for sub in subs:
                    if json.loads(sub["arguments_json"]).get("job_id") not in (None, job_id):
                        continue
                    db.execute(
                        "INSERT INTO event_deliveries(event_id,subscription_id,status,generation) "
                        "VALUES(?,?,'pending',?)", (event_id, sub["id"], sub["generation"]),
                    )
        self.store.notify_dispatcher()
        return event_id

    def test_event_catalog_uses_job_filter_and_callback_as_destination(self):
        definition = next(
            event for event in self.store.event_catalog()
            if event["name"] == "chatgpt.work_item.completed"
        )
        properties = definition["payloadSchema"]["properties"]
        self.assertNotIn("conversation_id", properties)
        self.assertIn("source_conversation_ids", properties)
        input_properties = definition["inputSchema"]["properties"]
        self.assertEqual(set(input_properties), {"work_item_id"})
        self.assertNotIn("required", definition["inputSchema"])
        self.assertIn("Work chat that created the subscription", definition["description"])

    def test_legacy_job_publisher_is_disabled_and_cannot_create_legacy_event_keys(self):
        with self.store._db() as db:
            before = db.execute("SELECT COUNT(*) FROM event_outbox").fetchone()[0]
        with self.assertRaisesRegex(RuntimeError, "legacy Job completion publishing is disabled"):
            self.store.publish_job_completed(
                "tenant-a", "issuer:user-a", "legacy-job", "must not publish",
                event_id="evt_legacy_disabled",
            )
        with self.store._db() as db:
            after = db.execute("SELECT COUNT(*) FROM event_outbox").fetchone()[0]
            legacy = db.execute(
                "SELECT COUNT(*) FROM event_outbox WHERE event_key LIKE 'legacy:event:%'"
            ).fetchone()[0]
        self.assertEqual(after, before)
        self.assertEqual(legacy, 0)

    def test_store_instances_share_lifecycle_lock_for_normalized_path_aliases(self):
        database_path = Path(self.db)
        alias = str(database_path.parent / "unused" / ".." / database_path.name)
        second_store = MCPEventsStore(
            alias,
            post_json=lambda _url, _body, _headers: (204, b""),
            encryption_key=b"k" * 32,
        )
        self.assertIs(second_store._delivery_lock, self.store._delivery_lock)

    def test_subscribe_rejects_caller_supplied_conversation_routing_filter(self):
        with self.assertRaisesRegex(ValueError, "only an optional job_id filter"):
            self.subscribe(conversation_id="12345678-1234-4234-8234-123456789abc")
        self.assertEqual(self.callback.requests, [])

    def test_subscribe_verifies_challenge_and_persists_subscription(self):
        with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
            result = self.subscribe(job_id="task-1")
        self.assertTrue(result["id"].startswith("sub_"))
        self.assertTrue(result["refreshBefore"].endswith("Z"))
        self.assertEqual(len(self.callback.requests), 1)
        _, body, headers = self.callback.requests[0]
        self.assertEqual(json.loads(body)["type"], "verification")
        self.assertTrue(headers["webhook-id"].startswith("msg_verification_"))
        self.assertTrue(headers["webhook-signature"].startswith("v1,"))
        self.assertEqual(headers["X-MCP-Subscription-Id"], result["id"])
        with self.store._db() as db:
            stored = db.execute("SELECT secret_enc FROM event_subscriptions").fetchone()[0]
        self.assertNotIn(self.delivery["secret"].encode(), bytes(stored))
        with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
            refreshed = self.subscribe(job_id="task-1")
        self.assertEqual(refreshed["id"], result["id"])
        self.assertEqual(self.store.health_snapshot()["callbacks"]["subscription_refreshes"], 1)
        self.delivery = {
            **self.delivery,
            "secret": "whsec_" + base64.b64encode(b"r" * 32).decode(),
        }
        with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
            rotated = self.subscribe(job_id="task-1")
        self.assertEqual(rotated["id"], result["id"])
        self.assertEqual(len(self.callback.requests), 2)
        self.assertEqual(self.store.health_snapshot()["callbacks"]["subscription_refreshes"], 2)

    def test_callback_verification_cache_is_bound_to_subscription_id(self):
        with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
            self.subscribe(job_id="job-a")
        self.assertEqual(len(self.callback.requests), 1)

        self.store._verify_callback(
            "tenant-a",
            "issuer:user-a",
            self.delivery["url"],
            self.delivery["secret"],
            "sub_different_filter_identity",
        )
        self.assertEqual(len(self.callback.requests), 2)

    def test_callback_verification_cache_expires_after_24_hours(self):
        now = [1_700_000_000]
        self.store.clock = lambda: now[0]
        with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
            subscription = self.subscribe()
        self.assertEqual(len(self.callback.requests), 1)

        now[0] += 24 * 60 * 60 + 1
        self.store._verify_callback(
            "tenant-a",
            "issuer:user-a",
            self.delivery["url"],
            self.delivery["secret"],
            subscription["id"],
        )
        self.assertEqual(len(self.callback.requests), 2)

    def test_database_rejects_a_replacement_encryption_key(self):
        with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
            subscription = self.subscribe()
        self.assertTrue(subscription["id"].startswith("sub_"))
        with self.store._db() as db:
            before = db.execute(
                "SELECT active, secret_enc FROM event_subscriptions WHERE id=?",
                (subscription["id"],),
            ).fetchone()
            key_check_before = db.execute(
                "SELECT key_check FROM event_key_metadata WHERE singleton=1"
            ).fetchone()[0]
        with self.assertRaisesRegex(RuntimeError, "encryption key does not match the database"):
            MCPEventsStore(self.db, post_json=self.callback.post, encryption_key=b"x" * 32)
        with self.store._db() as db:
            after = db.execute(
                "SELECT active, secret_enc FROM event_subscriptions WHERE id=?",
                (subscription["id"],),
            ).fetchone()
            key_check_after = db.execute(
                "SELECT key_check FROM event_key_metadata WHERE singleton=1"
            ).fetchone()[0]
        self.assertEqual(tuple(after), tuple(before))
        self.assertEqual(key_check_after, key_check_before)

    def test_legacy_database_checks_existing_secrets_before_recording_key(self):
        with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
            self.subscribe()
        with self.store._db() as db:
            db.execute("DROP TABLE event_key_metadata")

        with self.assertRaisesRegex(RuntimeError, "does not decrypt existing subscriptions"):
            MCPEventsStore(self.db, post_json=self.callback.post, encryption_key=b"x" * 32)

        restored = MCPEventsStore(self.db, post_json=self.callback.post, encryption_key=b"k" * 32)
        with restored._db() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM event_key_metadata").fetchone()[0], 1)

    def test_sqlite_backup_restores_subscriptions_and_callback_secrets_with_same_key(self):
        with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
            self.subscribe()
        self._insert_job_event_fixture(
            "tenant-a", "issuer:user-a", "job-backup", "Finished",
            event_id="evt_backup_restore",
        )

        backup_path = str(Path(self.tmp.name) / "restored" / "events.sqlite3")
        Path(backup_path).parent.mkdir(mode=0o700)
        source = sqlite3.connect(self.db)
        destination = sqlite3.connect(backup_path)
        try:
            source.backup(destination)
        finally:
            destination.close()
            source.close()
        os.chmod(backup_path, 0o600)

        restored_callback = FakeCallback()
        restored = MCPEventsStore(
            backup_path,
            post_json=restored_callback.post,
            encryption_key=b"k" * 32,
        )
        self.assertEqual(restored.deliver_pending(), 1)
        event_requests = [
            (body, headers)
            for _url, body, headers in restored_callback.requests
            if json.loads(body).get("type") != "verification"
        ]
        self.assertEqual(len(event_requests), 1)
        body, headers = event_requests[0]
        self.assertEqual(json.loads(body)["data"]["job_id"], "job-backup")
        self.assertTrue(headers["webhook-signature"].startswith("v1,"))

    def test_lost_key_recovery_discards_subscriptions_but_preserves_workitem_events(self):
        with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
            self.subscribe()
        self._insert_job_event_fixture(
            "tenant-a", "issuer:user-a", "job-key-loss", "Finished",
            event_id="evt_key_loss",
        )
        with self.store._db() as db:
            db.execute("DELETE FROM event_deliveries")
            db.execute("DELETE FROM event_subscriptions")
            db.execute("DELETE FROM callback_verifications")
            db.execute("DELETE FROM event_key_metadata")

        recovered = MCPEventsStore(self.db, post_json=self.callback.post, encryption_key=b"n" * 32)
        with recovered._db() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM event_subscriptions").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM event_deliveries").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM callback_verifications").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM event_key_metadata").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM event_outbox WHERE event_id='evt_key_loss'").fetchone()[0], 1)

    def test_health_snapshot_counts_events_without_matching_subscribers(self):
        self._insert_job_event_fixture(
            "tenant-a", "issuer:user-a", "job-no-subscribers", "Finished",
            event_id="evt_no_subscribers_private",
        )

        snapshot = self.store.health_snapshot()
        self.assertEqual(snapshot["outbox"]["events"], 1)
        self.assertEqual(snapshot["outbox"]["events_without_subscribers"], 1)
        serialized = json.dumps(snapshot, sort_keys=True)
        self.assertNotIn("evt_no_subscribers_private", serialized)
        self.assertNotIn("job-no-subscribers", serialized)

    def test_health_snapshot_reports_aggregate_delivery_metrics_without_identifiers(self):
        with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
            self.subscribe()
        self._insert_job_event_fixture(
            "tenant-a", "issuer:user-a", "job-health", "Finished",
            event_id="evt_health_private",
        )
        self.assertEqual(self.store.deliver_pending(), 1)

        snapshot = self.store.health_snapshot()
        self.assertEqual(snapshot["outbox"]["delivered"], 1)
        self.assertEqual(snapshot["outbox"]["pending"], 0)
        self.assertEqual(snapshot["subscriptions"]["active"], 1)
        self.assertEqual(snapshot["callbacks"]["callback_count"], 2)
        self.assertEqual(snapshot["callbacks"]["callback_status_2xx"], 2)
        self.assertGreaterEqual(snapshot["callbacks"]["callback_latency_ms_total"], 0)
        self.assertGreater(snapshot["storage"]["database_bytes"], 0)
        serialized = json.dumps(snapshot, sort_keys=True)
        self.assertNotIn("evt_health_private", serialized)
        self.assertNotIn("job-health", serialized)
        self.assertNotIn("callback_url", serialized)
        self.assertNotIn(self.delivery["url"], serialized)

    def test_health_snapshot_and_readonly_db_have_no_filesystem_security_side_effects(self):
        # The fixture has already initialized the DB. A health probe must only
        # open it read-only; path preparation and chmod belong to write paths.
        with (
            patch(
                "src.session_ops.events_store.schema_init.prepare_private_sqlite_path"
            ) as prepare_path,
            patch(
                "src.session_ops.events_store.schema_init.secure_sqlite_artifacts"
            ) as secure_artifacts,
            patch("os.chmod") as chmod,
        ):
            self.store.health_snapshot()
            with self.store._readonly_db() as db:
                self.assertEqual(db.execute("PRAGMA query_only").fetchone()[0], 1)

        prepare_path.assert_not_called()
        chmod.assert_not_called()
        secure_artifacts.assert_not_called()

    def test_readonly_db_does_not_create_a_missing_database(self):
        missing_db = os.path.join(self.tmp.name, "not-created-by-readonly.sqlite3")
        store = MCPEventsStore.__new__(MCPEventsStore)
        store.database = missing_db
        store._metrics_lock = threading.Lock()
        store._process_metrics = {"sqlite_busy_errors": 0}

        with self.assertRaises(sqlite3.OperationalError):
            with store._readonly_db():
                self.fail("a missing database must not be created by a read-only open")
        self.assertFalse(os.path.exists(missing_db))

    def test_events_list_cursor_is_identity_and_filter_bound(self):
        first = self._insert_job_event_fixture(
            "tenant-a", "issuer:user-a", "job-events-page-a", "A",
            event_id="evt_events_page_a",
        )
        second = self._insert_job_event_fixture(
            "tenant-a", "issuer:user-a", "job-events-page-b", "B",
            event_id="evt_events_page_b",
        )
        with self.store._db() as db:
            db.execute(
                "UPDATE event_outbox SET created_at=100 WHERE event_id=?",
                (first,),
            )
            db.execute(
                "UPDATE event_outbox SET created_at=200 WHERE event_id=?",
                (second,),
            )

        authorize = lambda **_event: True
        page_one = self.store.list_events(
            tenant_id="tenant-a",
            principal_id="issuer:user-a",
            page_size=1,
            authorize=authorize,
        )
        self.assertEqual([item["event_id"] for item in page_one["items"]], [first])
        self.assertTrue(page_one["has_more"])
        self.assertIsInstance(page_one["next_cursor"], str)

        page_two = self.store.list_events(
            tenant_id="tenant-a",
            principal_id="issuer:user-a",
            page_size=1,
            cursor=page_one["next_cursor"],
            authorize=authorize,
        )
        self.assertEqual([item["event_id"] for item in page_two["items"]], [second])
        self.assertFalse(page_two["has_more"])

        with self.assertRaisesRegex(ValueError, "caller or filters"):
            self.store.list_events(
                tenant_id="tenant-a",
                principal_id="issuer:user-a",
                page_size=1,
                cursor=page_one["next_cursor"],
                name="chatgpt.job.failed",
                authorize=authorize,
            )
        with self.assertRaisesRegex(ValueError, "caller or filters"):
            self.store.list_events(
                tenant_id="tenant-a",
                principal_id="issuer:user-b",
                page_size=1,
                cursor=page_one["next_cursor"],
                authorize=authorize,
            )

    def test_events_ack_is_idempotent_and_changes_only_delivery(self):
        with patch(
            "src.session_ops.mcp_events._resolve_validated_address",
            return_value="93.184.216.34",
        ):
            subscription = self.subscribe()
        event_id = self._insert_job_event_fixture(
            "tenant-a", "issuer:user-a", "job-events-ack", "ack target",
            event_id="evt_events_ack",
        )
        before_outbox = None
        with self.store._db() as db:
            before_outbox = tuple(db.execute(
                "SELECT event_id,event_key,name,data_json,created_at "
                "FROM event_outbox WHERE event_id=?",
                (event_id,),
            ).fetchone())

        key = str(uuid.uuid4())
        authorize = lambda **_event: True
        first = self.store.ack_event_deliveries(
            tenant_id="tenant-a",
            principal_id="issuer:user-a",
            event_id=event_id,
            subscription_id=subscription["id"],
            outcome="delivered",
            idempotency_key=key,
            authorize=authorize,
        )
        replay = self.store.ack_event_deliveries(
            tenant_id="tenant-a",
            principal_id="issuer:user-a",
            event_id=event_id,
            subscription_id=subscription["id"],
            outcome="delivered",
            idempotency_key=key,
            authorize=authorize,
        )
        self.assertFalse(first["idempotent_replay"])
        self.assertTrue(replay["idempotent_replay"])
        self.assertEqual(first["acknowledged_count"], 1)
        self.assertEqual(replay["acknowledged_count"], 1)

        with self.store._db() as db:
            delivery = db.execute(
                "SELECT status,ack_idempotency_key,ack_outcome "
                "FROM event_deliveries WHERE event_id=? AND subscription_id=?",
                (event_id, subscription["id"]),
            ).fetchone()
            after_outbox = tuple(db.execute(
                "SELECT event_id,event_key,name,data_json,created_at "
                "FROM event_outbox WHERE event_id=?",
                (event_id,),
            ).fetchone())
        self.assertEqual(delivery["status"], "delivered")
        self.assertEqual(delivery["ack_idempotency_key"], key)
        self.assertEqual(delivery["ack_outcome"], "delivered")
        self.assertEqual(after_outbox, before_outbox)

        with self.assertRaises(Exception) as caught:
            self.store.ack_event_deliveries(
                tenant_id="tenant-a",
                principal_id="issuer:user-a",
                event_id=event_id,
                subscription_id=subscription["id"],
                outcome="failed",
                idempotency_key=str(uuid.uuid4()),
                authorize=authorize,
            )
        self.assertEqual(getattr(caught.exception, "code", None), "CONFLICT")

    def test_ack_rejects_old_terminal_version_after_newer_delivery(self):
        with patch(
            "src.session_ops.mcp_events._resolve_validated_address",
            return_value="93.184.216.34",
        ):
            subscription = self.subscribe(job_id="job-terminal-order")

        newer = self._insert_job_event_fixture(
            "tenant-a", "issuer:user-a", "job-terminal-order", "newer",
            event_id="evt_terminal_v2",
        )
        older = self._insert_job_event_fixture(
            "tenant-a", "issuer:user-a", "job-terminal-order", "older",
            event_id="evt_terminal_v1",
        )
        with self.store._db() as db:
            db.execute(
                "UPDATE event_outbox SET data_json=json_set(data_json,'$.terminal_version',2) "
                "WHERE event_id=?",
                (newer,),
            )
            db.execute(
                "UPDATE event_outbox SET data_json=json_set(data_json,'$.terminal_version',1) "
                "WHERE event_id=?",
                (older,),
            )

        self.assertEqual(self.store.deliver_pending(limit=1), 1)
        with self.store._db() as db:
            newer_delivery = db.execute(
                "SELECT status FROM event_deliveries WHERE event_id=?",
                (newer,),
            ).fetchone()
        self.assertEqual(newer_delivery["status"], "delivered")

        with self.assertRaises(Exception) as caught:
            self.store.ack_event_deliveries(
                tenant_id="tenant-a",
                principal_id="issuer:user-a",
                event_id=older,
                subscription_id=subscription["id"],
                outcome="delivered",
                idempotency_key=str(uuid.uuid4()),
                authorize=lambda **_event: True,
            )
        self.assertEqual(
            getattr(caught.exception, "code", None),
            "TERMINAL_VERSION_REGRESSION",
        )
        with self.store._db() as db:
            old_delivery = db.execute(
                "SELECT status,ack_idempotency_key FROM event_deliveries WHERE event_id=?",
                (older,),
            ).fetchone()
        self.assertEqual(old_delivery["status"], "pending")
        self.assertIsNone(old_delivery["ack_idempotency_key"])

    def test_terminal_version_monotonic_assertion_rejects_regression_and_gap(self):
        from src.session_ops.mcp_events import (
            EventStoreError,
            assert_terminal_version_monotonic,
        )

        assert_terminal_version_monotonic(0, 1, job_id="job-monotonic")
        assert_terminal_version_monotonic(1, 2, job_id="job-monotonic")

        with self.assertRaises(EventStoreError) as regression:
            assert_terminal_version_monotonic(2, 1, job_id="job-monotonic")
        self.assertEqual(regression.exception.code, "TERMINAL_VERSION_REGRESSION")

        with self.assertRaises(EventStoreError) as gap:
            assert_terminal_version_monotonic(1, 3, job_id="job-monotonic")
        self.assertEqual(gap.exception.code, "TERMINAL_VERSION_GAP")

    def test_schema_v5_delivery_ack_columns_migrate_without_changing_events(self):
        with patch(
            "src.session_ops.mcp_events._resolve_validated_address",
            return_value="93.184.216.34",
        ):
            subscription = self.subscribe()
        event_id = self._insert_job_event_fixture(
            "tenant-a",
            "issuer:user-a",
            "job-schema-v5",
            "Finished",
            event_id="evt_schema_v5_preserved",
        )

        with self.store._db() as db:
            before_event = db.execute(
                "SELECT event_id,event_key,tenant_id,principal_id,name,data_json,created_at "
                "FROM event_outbox WHERE event_id=?",
                (event_id,),
            ).fetchone()
            before_delivery = db.execute(
                "SELECT event_id,subscription_id,status,attempts,next_attempt_at,"
                "last_status,lease_until,lease_token,generation "
                "FROM event_deliveries WHERE event_id=? AND subscription_id=?",
                (event_id, subscription["id"]),
            ).fetchone()

            # Reconstruct the v5 shape. The partial index references the
            # acknowledgement key, so remove it before dropping either column.
            db.execute("DROP INDEX IF EXISTS idx_event_deliveries_ack_key")
            db.execute("ALTER TABLE event_deliveries DROP COLUMN ack_outcome")
            db.execute("ALTER TABLE event_deliveries DROP COLUMN ack_idempotency_key")
            db.execute(
                "UPDATE event_schema_metadata SET version=5 WHERE singleton=1"
            )

        reopened = MCPEventsStore(
            self.db,
            post_json=self.callback.post,
            encryption_key=b"k" * 32,
        )

        with reopened._db() as db:
            columns = {
                row["name"]
                for row in db.execute("PRAGMA table_info(event_deliveries)")
            }
            schema_version = db.execute(
                "SELECT version FROM event_schema_metadata WHERE singleton=1"
            ).fetchone()["version"]
            after_event = db.execute(
                "SELECT event_id,event_key,tenant_id,principal_id,name,data_json,created_at "
                "FROM event_outbox WHERE event_id=?",
                (event_id,),
            ).fetchone()
            after_delivery = db.execute(
                "SELECT event_id,subscription_id,status,attempts,next_attempt_at,"
                "last_status,lease_until,lease_token,generation "
                "FROM event_deliveries WHERE event_id=? AND subscription_id=?",
                (event_id, subscription["id"]),
            ).fetchone()
            ack_index = db.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type='index' AND name='idx_event_deliveries_ack_key'"
            ).fetchone()

        self.assertEqual(schema_version, EVENT_SCHEMA_VERSION)
        self.assertIn("ack_idempotency_key", columns)
        self.assertIn("ack_outcome", columns)
        self.assertIsNotNone(ack_index)
        self.assertEqual(tuple(after_event), tuple(before_event))
        self.assertEqual(tuple(after_delivery), tuple(before_delivery))

    def test_terminal_trigger_increments_version_for_two_allowed_transitions(self):
        with self.store._db() as db:
            db.execute(
                """CREATE TABLE chatgpt_jobs (
                    job_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    principal_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    terminal_version INTEGER NOT NULL DEFAULT 0,
                    completed_at TEXT,
                    error_json TEXT,
                    outcome_unknown INTEGER NOT NULL DEFAULT 0
                )"""
            )
            db.execute("BEGIN IMMEDIATE")
            self.store.install_job_terminal_event_triggers_in_transaction(db)
            db.execute(
                """INSERT INTO chatgpt_jobs(
                       job_id,tenant_id,principal_id,status,terminal_version,
                       completed_at,error_json,outcome_unknown
                   ) VALUES(?,?,?,?,?,?,?,?)""",
                (
                    "job-terminal-increment",
                    "tenant-a",
                    "issuer:user-a",
                    "running",
                    0,
                    "2026-11-30T00:00:00Z",
                    '{"code":"FINALIZATION_PENDING"}',
                    0,
                ),
            )
            db.execute(
                "UPDATE chatgpt_jobs SET status='failed' WHERE job_id=?",
                ("job-terminal-increment",),
            )
            first = db.execute(
                "SELECT terminal_version FROM chatgpt_jobs WHERE job_id=?",
                ("job-terminal-increment",),
            ).fetchone()[0]
            db.execute(
                "UPDATE chatgpt_jobs SET status='succeeded' WHERE job_id=?",
                ("job-terminal-increment",),
            )
            second = db.execute(
                "SELECT terminal_version FROM chatgpt_jobs WHERE job_id=?",
                ("job-terminal-increment",),
            ).fetchone()[0]
            db.commit()
        self.assertEqual(first, 1)
        self.assertEqual(second, 2)

    def test_callback_challenge_mismatch_rejects_subscription(self):
        self.store.post_json = lambda url, body, headers: (200, b'{"challenge":"wrong"}')
        with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
            with self.assertRaises(CallbackEndpointError) as caught:
                self.subscribe()
        self.assertEqual(caught.exception.reason, "challenge_failed")
        self.assertEqual(
            self.store.health_snapshot()["callbacks"]["callback_verification_failures"],
            1,
        )

    def test_schema_v2_verification_cache_migrates_without_disabling_subscriptions(self):
        with patch(
            "src.session_ops.mcp_events._resolve_validated_address",
            return_value="93.184.216.34",
        ):
            subscription = self.subscribe()
        self.assertEqual(len(self.callback.requests), 1)

        with self.store._db() as db:
            db.execute(
                "UPDATE event_schema_metadata SET version=2 WHERE singleton=1"
            )
            db.execute(
                "ALTER TABLE callback_verifications "
                "DROP COLUMN verification_fingerprint"
            )

        reopened = MCPEventsStore(
            self.db,
            post_json=self.callback.post,
            encryption_key=b"k" * 32,
        )
        with reopened._db() as db:
            active = db.execute(
                "SELECT active FROM event_subscriptions WHERE id=?",
                (subscription["id"],),
            ).fetchone()["active"]
            columns = {
                row["name"]
                for row in db.execute("PRAGMA table_info(callback_verifications)")
            }
            schema_version = db.execute(
                "SELECT version FROM event_schema_metadata WHERE singleton=1"
            ).fetchone()["version"]

        self.assertEqual(active, 1)
        self.assertIn("verification_fingerprint", columns)
        self.assertEqual(schema_version, EVENT_SCHEMA_VERSION)

        with patch(
            "src.session_ops.mcp_events._resolve_validated_address",
            return_value="93.184.216.34",
        ):
            reopened.subscribe(
                self.auth,
                {
                    "name": "chatgpt.job.completed",
                    "arguments": {},
                    "delivery": self.delivery,
                },
            )
        self.assertEqual(len(self.callback.requests), 2)

    def test_schema_v3_secret_fingerprint_migrates_without_losing_subscriptions(self):
        with patch(
            "src.session_ops.mcp_events._resolve_validated_address",
            return_value="93.184.216.34",
        ):
            subscription = self.subscribe()
        self.assertEqual(len(self.callback.requests), 1)

        with self.store._db() as db:
            db.execute(
                "ALTER TABLE callback_verifications "
                "RENAME COLUMN verification_fingerprint TO secret_fingerprint"
            )
            db.execute(
                "UPDATE event_schema_metadata SET version=3 WHERE singleton=1"
            )
            legacy_fingerprint = db.execute(
                "SELECT secret_fingerprint FROM callback_verifications"
            ).fetchone()["secret_fingerprint"]
        self.assertTrue(legacy_fingerprint)

        reopened = MCPEventsStore(
            self.db,
            post_json=self.callback.post,
            encryption_key=b"k" * 32,
        )
        with reopened._db() as db:
            active = db.execute(
                "SELECT active FROM event_subscriptions WHERE id=?",
                (subscription["id"],),
            ).fetchone()["active"]
            columns = {
                row["name"]
                for row in db.execute("PRAGMA table_info(callback_verifications)")
            }
            row = db.execute(
                "SELECT secret_fingerprint,verification_fingerprint "
                "FROM callback_verifications"
            ).fetchone()
            schema_version = db.execute(
                "SELECT version FROM event_schema_metadata WHERE singleton=1"
            ).fetchone()["version"]

        self.assertEqual(active, 1)
        self.assertIn("secret_fingerprint", columns)
        self.assertIn("verification_fingerprint", columns)
        self.assertEqual(row["secret_fingerprint"], legacy_fingerprint)
        self.assertEqual(row["verification_fingerprint"], "")
        self.assertEqual(schema_version, EVENT_SCHEMA_VERSION)

        # A legacy secret-only cache must not bypass the subscription-bound
        # verification challenge after the schema upgrade.
        reopened._verify_callback(
            "tenant-a",
            "issuer:user-a",
            self.delivery["url"],
            self.delivery["secret"],
            subscription["id"],
        )
        self.assertEqual(len(self.callback.requests), 2)

    def test_schema_v3_verification_fingerprint_is_preserved(self):
        with patch(
            "src.session_ops.mcp_events._resolve_validated_address",
            return_value="93.184.216.34",
        ):
            subscription = self.subscribe()

        with self.store._db() as db:
            original = db.execute(
                "SELECT verification_fingerprint FROM callback_verifications"
            ).fetchone()["verification_fingerprint"]
            db.execute(
                "UPDATE event_schema_metadata SET version=3 WHERE singleton=1"
            )

        reopened = MCPEventsStore(
            self.db,
            post_json=self.callback.post,
            encryption_key=b"k" * 32,
        )
        with reopened._db() as db:
            active = db.execute(
                "SELECT active FROM event_subscriptions WHERE id=?",
                (subscription["id"],),
            ).fetchone()["active"]
            migrated = db.execute(
                "SELECT verification_fingerprint FROM callback_verifications"
            ).fetchone()["verification_fingerprint"]
            schema_version = db.execute(
                "SELECT version FROM event_schema_metadata WHERE singleton=1"
            ).fetchone()["version"]

        self.assertEqual(active, 1)
        self.assertEqual(migrated, original)
        self.assertEqual(schema_version, EVENT_SCHEMA_VERSION)

        reopened._verify_callback(
            "tenant-a",
            "issuer:user-a",
            self.delivery["url"],
            self.delivery["secret"],
            subscription["id"],
        )
        self.assertEqual(len(self.callback.requests), 1)

    def test_cleanup_expires_subscriptions_and_prunes_old_history(self):
        now = [1_800_000_000]
        tmp = tempfile.TemporaryDirectory(dir="/dev/shm")
        try:
            callback = FakeCallback()
            store = MCPEventsStore(
                str(Path(tmp.name) / "events.sqlite3"),
                post_json=callback.post,
                encryption_key=b"c" * 32,
                clock=lambda: now[0],
            )
            auth = SimpleNamespace(principal=SimpleNamespace(
                tenant_id="tenant-a", principal_id="issuer:user-a"
            ))
            delivery = {
                "mode": "webhook",
                "url": "https://events.example.test/cleanup",
                "secret": "whsec_" + base64.b64encode(b"z" * 32).decode(),
            }
            with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
                finite = store.subscribe(auth, {
                    "name": "chatgpt.job.completed",
                    "arguments": {"job_id": "job-cleanup"},
                    "delivery": delivery,
                    "ttlMs": 60_000,
                })
                permanent = store.subscribe(auth, {
                    "name": "chatgpt.job.completed",
                    "arguments": {},
                    "delivery": {
                        **delivery,
                        "url": "https://events.example.test/permanent",
                    },
                    "ttlMs": None,
                })
            event_id = "evt_cleanup_old"
            with store._db() as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    "INSERT INTO event_outbox(event_id,event_key,tenant_id,principal_id,name,data_json,created_at) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (event_id, "test-fixture:event:" + event_id, "tenant-a", "issuer:user-a",
                     "chatgpt.job.completed",
                     json.dumps({"job_id": "job-cleanup", "status": "succeeded", "summary": "Finished",
                                 "completed_at": "2027-01-01T00:00:00Z",
                                 "source_conversation_ids": ["12345678-1234-4234-8234-123456789abc"]}),
                     float(store.clock())),
                )
                for sub in db.execute("SELECT id,generation FROM event_subscriptions WHERE active=1"):
                    db.execute("INSERT INTO event_deliveries(event_id,subscription_id,status,generation) "
                               "VALUES(?,?,'pending',?)", (event_id, sub["id"], sub["generation"]))
            self.assertEqual(store.deliver_pending(), 2)
            now[0] += 31 * 24 * 60 * 60
            result = store.cleanup_expired()
            self.assertEqual(result["expired_subscriptions"], 1)
            with store._db() as db:
                self.assertIsNone(db.execute(
                    "SELECT id FROM event_subscriptions WHERE id=?", (finite["id"],)
                ).fetchone())
                self.assertIsNotNone(db.execute(
                    "SELECT id FROM event_subscriptions WHERE id=?", (permanent["id"],)
                ).fetchone())
                self.assertIsNone(db.execute(
                    "SELECT event_id FROM event_outbox WHERE event_id=?", (event_id,)
                ).fetchone())
                self.assertEqual(db.execute("SELECT count(*) FROM callback_verifications").fetchone()[0], 0)
        finally:
            tmp.cleanup()

    def test_delivery_is_blocked_when_job_access_has_been_revoked(self):
        with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
            self.subscribe(job_id="job-revoked")
        event_id = self._insert_job_event_fixture(
            "tenant-a", "issuer:user-a", "job-revoked", "Finished",
            event_id="evt_revoked_job",
        )
        checks = []
        def authorize(**kwargs):
            checks.append(kwargs)
            return False
        self.assertEqual(self.store.deliver_pending(authorize=authorize), 0)
        self.assertEqual(checks, [{
            "tenant_id": "tenant-a",
            "principal_id": "issuer:user-a",
            "event_name": "chatgpt.job.completed",
            "job_id": "job-revoked",
            "work_item_id": None,
            "event_data": {
                "job_id": "job-revoked", "status": "succeeded",
                "summary": "Finished", "completed_at": "2026-11-30T00:00:00Z",
            },
        }])
        self.assertEqual(len(self.callback.requests), 1)  # challenge only; event never sent
        with self.store._db() as db:
            row = db.execute(
                "SELECT status, last_status FROM event_deliveries WHERE event_id=?",
                (event_id,),
            ).fetchone()
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["last_status"], 403)

    def test_subscription_expiry_during_authorization_prevents_callback(self):
        now = [1_800_000_000]
        self.store.clock = lambda: now[0]
        with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
            subscription = self.store.subscribe(self.auth, {
                "name": "chatgpt.job.completed",
                "arguments": {"job_id": "job-expires-during-auth"},
                "delivery": self.delivery,
                "ttlMs": 60_000,
            })
        event_id = self._insert_job_event_fixture(
            "tenant-a", "issuer:user-a", "job-expires-during-auth", "Finished",
            event_id="evt_expiry_during_auth",
        )
        def authorize(**_kwargs):
            now[0] += 61
            return True
        self.assertEqual(self.store.deliver_pending(authorize=authorize), 0)
        self.assertEqual(len(self.callback.requests), 1)  # challenge only; no event POST
        with self.store._db() as db:
            row = db.execute(
                "SELECT status, last_status FROM event_deliveries WHERE event_id=? AND subscription_id=?",
                (event_id, subscription["id"]),
            ).fetchone()
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["last_status"], 410)

    def test_transient_authorization_check_failure_retries_without_delivery(self):
        with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
            self.subscribe(job_id="job-auth-transient")
        event_id = self._insert_job_event_fixture(
            "tenant-a", "issuer:user-a", "job-auth-transient", "Finished",
            event_id="evt_auth_transient",
        )
        def authorize(**_kwargs):
            raise RuntimeError("sender gateway unavailable")
        self.assertEqual(self.store.deliver_pending(authorize=authorize), 0)
        self.assertEqual(len(self.callback.requests), 1)
        with self.store._db() as db:
            row = db.execute(
                "SELECT status, attempts, last_status, next_attempt_at FROM event_deliveries WHERE event_id=?",
                (event_id,),
            ).fetchone()
        self.assertEqual(row["status"], "pending")
        self.assertEqual(row["attempts"], 1)
        self.assertEqual(row["last_status"], 599)
        self.assertGreater(row["next_attempt_at"], 0)

    def test_failed_terminal_event_is_delivered_with_error_metadata(self):
        with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
            self.subscribe(job_id="job-failed")
        event_id = self._insert_job_event_fixture(
            "tenant-a", "issuer:user-a", "job-failed", "Job failed with error code OUTCOME_UNKNOWN.",
            event_id="evt_failed_terminal", completed_at="2026-11-27T12:00:00Z",
            status="failed", error_code="OUTCOME_UNKNOWN", outcome_unknown=True,
        )
        self.assertEqual(self.store.deliver_pending(), 1)
        event = json.loads(self.callback.requests[-1][1])
        self.assertEqual(event["eventId"], event_id)
        self.assertEqual(event["data"]["status"], "failed")
        self.assertEqual(event["data"]["error_code"], "OUTCOME_UNKNOWN")
        self.assertTrue(event["data"]["outcome_unknown"])

    def test_subscribe_backfills_completion_that_arrived_before_subscription(self):
        # Simulate the fast-job race: Sender event has already reached the MCP
        # event store before ChatGPT's events/subscribe request is persisted.
        event_ids = []
        original_verify = self.store._verify_callback
        def complete_during_subscribe(*args):
            original_verify(*args)
            event_ids.append(self._insert_job_event_fixture(
                "tenant-a", "issuer:user-a", "task-fast", "Finished",
                event_id="evt_fast_job_before_subscribe",
            ))
        with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
            with patch.object(self.store, "_verify_callback", side_effect=complete_during_subscribe):
                self.subscribe(job_id="task-fast")
        event_id = event_ids[0]
        with self.store._db() as db:
            row = db.execute(
                "SELECT status FROM event_deliveries WHERE event_id=?",
                (event_id,),
            ).fetchone()
        self.assertEqual(row["status"], "pending")
        self.assertEqual(self.store.deliver_pending(), 1)

    def test_subscribe_backfill_is_owner_and_job_filter_scoped(self):
        event_ids = []
        original_verify = self.store._verify_callback
        def publish_racing_events(*args):
            original_verify(*args)
            event_ids.append(self._insert_job_event_fixture(
                "tenant-a", "issuer:user-a", "task-match", "Finished", event_id="evt_own_match"
            ))
            self._insert_job_event_fixture(
                "tenant-a", "issuer:user-a", "task-other", "Finished", event_id="evt_own_other"
            )
            self._insert_job_event_fixture(
                "tenant-b", "issuer:user-a", "task-match", "Finished", event_id="evt_other_tenant"
            )
            self._insert_job_event_fixture(
                "tenant-a", "issuer:other-user", "task-match", "Finished", event_id="evt_other_principal"
            )
        with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
            with patch.object(self.store, "_verify_callback", side_effect=publish_racing_events):
                self.subscribe(job_id="task-match")
        with self.store._db() as db:
            ids = [row[0] for row in db.execute("SELECT event_id FROM event_deliveries ORDER BY event_id")]
        self.assertEqual(ids, event_ids)

    def test_subscribe_backfill_does_not_replay_events_completed_before_request(self):
        now = int(self.store.clock())
        old_event = self._insert_job_event_fixture(
            "tenant-a", "issuer:user-a", "task-old", "Finished",
            event_id="evt_old_completion",
            completed_at="2026-11-25T00:00:00Z",
        )
        with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
            self.subscribe(job_id="task-old")
        with self.store._db() as db:
            count = db.execute(
                "SELECT count(*) FROM event_deliveries WHERE event_id=?", (old_event,)
            ).fetchone()[0]
        self.assertEqual(count, 0)

    def test_event_is_persisted_then_delivered_with_standard_webhook_signature(self):
        with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
            self.subscribe(job_id="task-1")
        event_id = self._insert_job_event_fixture("tenant-a", "issuer:user-a", "task-1", "Finished")
        self.assertEqual(self.store.deliver_pending(), 1)
        _, body, headers = self.callback.requests[-1]
        event = json.loads(body)
        self.assertEqual(event["eventId"], event_id)
        self.assertEqual(event["name"], "chatgpt.job.completed")
        self.assertEqual(event["data"]["job_id"], "task-1")
        self.assertEqual(headers["webhook-id"], event_id)
        self.assertEqual(headers["X-MCP-Subscription-Id"], self.subscribe_id())
        self.assertTrue(headers["webhook-signature"].startswith("v1,"))

    def subscribe_id(self):
        with self.store._db() as db:
            return db.execute("SELECT id FROM event_subscriptions").fetchone()[0]

    def test_retry_preserves_event_id_and_terminal_statuses_are_not_retried(self):
        with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
            self.subscribe()
        event_id = self._insert_job_event_fixture("tenant-a", "issuer:user-a", "task-2", "Finished")
        self.callback.fail_statuses = [503, 204]
        self.assertEqual(self.store.deliver_pending(), 0)
        with self.store._db() as db:
            db.execute("UPDATE event_deliveries SET next_attempt_at=0 WHERE event_id=?", (event_id,))
        self.assertEqual(self.store.deliver_pending(), 1)
        delivered_event_ids = [json.loads(item[1])["eventId"] for item in self.callback.requests if b'"eventId"' in item[1]]
        self.assertEqual(delivered_event_ids, [event_id, event_id])
    def test_operator_reconciliation_expedites_only_authorized_pending_retry(self):
        job_id = "cgj_123e4567-e89b-42d3-a456-426614174099"
        self.subscribe(job_id=job_id)
        event_id = self._insert_job_event_fixture(
            "tenant-a",
            "issuer:user-a",
            job_id,
            "retry reconciliation",
        )

        self.callback.fail_statuses = [503]
        self.assertEqual(self.store.deliver_pending(limit=1), 0)

        with self.store._db() as db:
            before = db.execute(
                "SELECT event_id,subscription_id,status,attempts,next_attempt_at,generation "
                "FROM event_deliveries WHERE event_id=?",
                (event_id,),
            ).fetchone()

        self.assertEqual(before["status"], "pending")
        self.assertEqual(before["attempts"], 1)
        self.assertGreater(before["next_attempt_at"], int(self.store.clock()))

        result = self.store.reconcile_job_deliveries(
            tenant_id="tenant-a",
            principal_id="issuer:user-a",
            job_id=job_id,
            retry_event_ids=[event_id],
            authorize=lambda **_kwargs: True,
        )

        self.assertEqual(result["requeued_event_ids"], [event_id])
        self.assertEqual(result["requeued_delivery_count"], 1)
        self.assertEqual(result["deliveries"][0]["event_id"], event_id)

        with self.store._db() as db:
            after = db.execute(
                "SELECT event_id,subscription_id,status,attempts,next_attempt_at,generation "
                "FROM event_deliveries WHERE event_id=?",
                (event_id,),
            ).fetchone()

        self.assertEqual(after["event_id"], before["event_id"])
        self.assertEqual(after["subscription_id"], before["subscription_id"])
        self.assertEqual(after["generation"], before["generation"])
        self.assertEqual(after["status"], "pending")
        self.assertEqual(after["attempts"], 1)
        self.assertEqual(after["next_attempt_at"], 0)

    def test_operator_reconciliation_requires_per_delivery_authorization(self):
        job_id = "cgj_123e4567-e89b-42d3-a456-426614174098"
        self.subscribe(job_id=job_id)
        self._insert_job_event_fixture(
            "tenant-a",
            "issuer:user-a",
            job_id,
            "authorization required",
        )

        with self.assertRaises(PermissionError):
            self.store.reconcile_job_deliveries(
                tenant_id="tenant-a",
                principal_id="issuer:user-a",
                job_id=job_id,
                authorize=lambda **_kwargs: False,
            )

    def test_permanent_failure_does_not_block_later_event_for_same_resource(self):
        with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
            self.subscribe()
        first_id = self._insert_job_event_fixture("tenant-a", "issuer:user-a", "job-permanent-order", "first")
        second_id = self._insert_job_event_fixture("tenant-a", "issuer:user-a", "job-permanent-order", "second")
        callback_event_ids = []

        def permanent_then_success(_url, body, _headers):
            if b'"eventId"' not in body:
                payload = json.loads(body)
                return 200, json.dumps({"challenge": payload["challenge"]}).encode()
            callback_event_ids.append(json.loads(body)["eventId"])
            return (403, b"permanent") if len(callback_event_ids) == 1 else (204, b"")

        self.store.post_json = permanent_then_success
        self.assertEqual(self.store.deliver_pending(), 0)
        with self.store._db() as db:
            self.assertEqual(db.execute("SELECT status FROM event_deliveries WHERE event_id=?", (first_id,)).fetchone()["status"], "failed")
            self.assertEqual(db.execute("SELECT status FROM event_deliveries WHERE event_id=?", (second_id,)).fetchone()["status"], "pending")
        self.assertEqual(self.store.deliver_pending(), 1)
        with self.store._db() as db:
            self.assertEqual(db.execute("SELECT status FROM event_deliveries WHERE event_id=?", (second_id,)).fetchone()["status"], "delivered")
        self.assertEqual(callback_event_ids, [first_id, second_id])

    def test_retryable_earlier_event_blocks_later_event_until_resolved(self):
        with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
            self.subscribe()
        first_id = self._insert_job_event_fixture("tenant-a", "issuer:user-a", "job-retry-order", "first")
        second_id = self._insert_job_event_fixture("tenant-a", "issuer:user-a", "job-retry-order", "second")
        callback_event_ids = []

        def retry_then_success(_url, body, _headers):
            if b'"eventId"' not in body:
                payload = json.loads(body)
                return 200, json.dumps({"challenge": payload["challenge"]}).encode()
            event_id = json.loads(body)["eventId"]
            callback_event_ids.append(event_id)
            if event_id == first_id and callback_event_ids.count(first_id) == 1:
                return 503, b"retry"
            return 204, b""

        self.store.post_json = retry_then_success
        self.assertEqual(self.store.deliver_pending(), 0)
        with self.store._db() as db:
            first = db.execute("SELECT status,next_attempt_at FROM event_deliveries WHERE event_id=?", (first_id,)).fetchone()
            second = db.execute("SELECT status FROM event_deliveries WHERE event_id=?", (second_id,)).fetchone()
        self.assertEqual(first["status"], "pending")
        self.assertGreater(first["next_attempt_at"], int(self.store.clock()))
        self.assertEqual(second["status"], "pending")
        self.assertEqual(callback_event_ids, [first_id])

        with self.store._db() as db:
            db.execute("UPDATE event_deliveries SET next_attempt_at=0 WHERE event_id=?", (first_id,))
        self.assertEqual(self.store.deliver_pending(), 1)
        self.assertEqual(callback_event_ids, [first_id, first_id])
        self.assertEqual(self.store.deliver_pending(), 1)
        self.assertEqual(callback_event_ids, [first_id, first_id, second_id])

    def test_secret_refresh_uses_dual_signature_during_rotation_window(self):
        with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
            first = self.subscribe(job_id="rotation-task")
            old_secret = self.delivery["secret"]
            new_secret = "whsec_" + base64.b64encode(b"n" * 32).decode()
            refreshed = self.store.subscribe(self.auth, {
                "name": "chatgpt.job.completed",
                "arguments": {"job_id": "rotation-task"},
                "delivery": {**self.delivery, "secret": new_secret},
            })
        self.assertEqual(first["id"], refreshed["id"])
        with self.store._db() as db:
            row = db.execute("SELECT secret_enc, secret_prev_enc, secret_prev_until FROM event_subscriptions").fetchone()
        self.assertEqual(self.store._decrypt_secret(refreshed["id"], row["secret_enc"]), new_secret)
        self.assertEqual(self.store._decrypt_secret(refreshed["id"], row["secret_prev_enc"]), old_secret)
        self.assertGreater(row["secret_prev_until"], int(self.store.clock()))
        self._insert_job_event_fixture("tenant-a", "issuer:user-a", "rotation-task", "Finished")
        self.assertEqual(self.store.deliver_pending(), 1)
        signatures = self.callback.requests[-1][2]["webhook-signature"].split()
        self.assertEqual(len(signatures), 2)
        self.assertTrue(all(item.startswith("v1,") for item in signatures))

    def test_callback_timeout_has_protocol_reason(self):
        self.store.post_json = lambda *_args: (_ for _ in ()).throw(TimeoutError("timeout"))
        with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
            with self.assertRaises(CallbackEndpointError) as caught:
                self.subscribe()
        self.assertEqual(caught.exception.reason, "timeout")

    def test_task_filter_only_delivers_matching_task(self):
        with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
            self.subscribe(job_id="only-this-task")
        self._insert_job_event_fixture("tenant-a", "issuer:user-a", "another-task", "Finished")
        self.assertEqual(self.store.deliver_pending(), 0)
        self._insert_job_event_fixture("tenant-a", "issuer:user-a", "only-this-task", "Finished")
        self.assertEqual(self.store.deliver_pending(), 1)

    def test_replayed_sender_event_is_idempotent_and_owner_bound(self):
        with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
            self.subscribe(job_id="job-replay")
        args = ("tenant-a", "issuer:user-a", "job-replay", "Finished")
        event_id = self._insert_job_event_fixture(
            *args, event_id="evt_sender-stable-1", completed_at="2026-11-27T12:00:00Z"
        )
        self.assertEqual(
            self._insert_job_event_fixture(
                *args, event_id="evt_sender-stable-1", completed_at="2026-11-27T12:00:00Z"
            ),
            event_id,
        )
        with self.store._db() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM event_outbox WHERE event_id=?", (event_id,)).fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM event_deliveries WHERE event_id=?", (event_id,)).fetchone()[0], 1)
        with self.assertRaisesRegex(ValueError, "different event"):
            self._insert_job_event_fixture(
                "tenant-b", "issuer:user-b", "job-replay", "Finished",
                event_id=event_id, completed_at="2026-11-27T12:00:00Z",
            )

    def test_committed_outbox_publish_notifies_dispatcher(self):
        wakeup = threading.Event()
        self.store.set_dispatcher_wakeup(wakeup.set)
        self._insert_job_event_fixture("tenant-a", "issuer:user-a", "job-wakeup-after-commit", "wake")
        self.assertTrue(wakeup.is_set())

    def test_same_job_events_preserve_outbox_order(self):
        with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
            self.subscribe()
        with self.store._db() as db:
            sub = db.execute("SELECT id,generation FROM event_subscriptions WHERE active=1").fetchone()
            for suffix in ("first", "second"):
                event_id = "evt-order-" + suffix
                db.execute(
                    "INSERT INTO event_outbox(event_id,event_key,tenant_id,principal_id,name,data_json,created_at) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (event_id, "test-order:" + suffix, "tenant-a", "issuer:user-a",
                     "chatgpt.job.completed", json.dumps({"job_id": "same-job", "status": "succeeded"}),
                     1_800_000_000 + (0 if suffix == "first" else 1)),
                )
                db.execute(
                    "INSERT INTO event_deliveries(event_id,subscription_id,status,generation) VALUES(?,?,'pending',?)",
                    (event_id, sub["id"], sub["generation"]),
                )
        calls = []
        self.store.post_json = lambda _url, body, _headers: (calls.append(json.loads(body)["eventId"]) or 204, b"")
        self.assertEqual(self.store.deliver_pending(limit=10), 1)
        self.assertEqual(calls, ["evt-order-first"])
        self.assertEqual(self.store.deliver_pending(limit=10), 1)
        self.assertEqual(calls, ["evt-order-first", "evt-order-second"])

    def test_slow_subscriber_does_not_block_another_subscriber(self):
        with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
            self.subscribe()
            other_delivery = dict(self.delivery)
            other_delivery["url"] = "https://events.example.test/callback/other"
            self.store.subscribe(self.auth, {
                "name": "chatgpt.job.completed", "arguments": {}, "delivery": other_delivery,
            })
        self._insert_job_event_fixture("tenant-a", "issuer:user-a", "job-slow-isolation", "isolate")
        first_entered = threading.Event()
        second_completed = threading.Event()
        release_first = threading.Event()
        calls_lock = threading.Lock()
        calls = []

        def callback(url, body, _headers):
            if b'"eventId"' not in body:
                payload = json.loads(body)
                return 200, json.dumps({"challenge": payload["challenge"]}).encode()
            with calls_lock:
                calls.append(url)
                first = len(calls) == 1
            if first:
                first_entered.set()
                release_first.wait(timeout=3)
            else:
                second_completed.set()
            return 204, b""

        self.store.post_json = callback
        first_result = []
        second_result = []
        first = threading.Thread(target=lambda: first_result.append(self.store.deliver_pending(limit=1)))
        second = threading.Thread(target=lambda: second_result.append(self.store.deliver_pending(limit=1)))
        first.start()
        self.assertTrue(first_entered.wait(1))
        second.start()
        try:
            self.assertTrue(second_completed.wait(1), "slow subscriber blocked an independent subscriber")
        finally:
            release_first.set()
        first.join(timeout=2)
        second.join(timeout=2)
        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(first_result, [1])
        self.assertEqual(second_result, [1])
        self.assertEqual(len(calls), 2)

    def test_per_subscriber_concurrency_is_two_and_backlog_is_observable(self):
        with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
            self.subscribe()
        for suffix in ("a", "b", "c"):
            self._insert_job_event_fixture("tenant-a", "issuer:user-a", f"job-parallel-{suffix}", suffix)
        entered = threading.Condition()
        release = threading.Event()
        active = [0]
        peak = [0]

        def callback(_url, body, _headers):
            if b'"eventId"' not in body:
                payload = json.loads(body)
                return 200, json.dumps({"challenge": payload["challenge"]}).encode()
            with entered:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
                entered.notify_all()
            release.wait(timeout=3)
            with entered:
                active[0] -= 1
                entered.notify_all()
            return 204, b""

        self.store.post_json = callback
        other_store = MCPEventsStore(
            self.db, post_json=callback, encryption_key=b"k" * 32,
            clock=self.store.clock,
        )
        self.assertIsNot(other_store, self.store)
        results = []
        worker_stores = (self.store, other_store, self.store)
        workers = [
            threading.Thread(target=lambda store=store: results.append(store.deliver_pending(limit=1)))
            for store in worker_stores
        ]
        workers[0].start()
        workers[1].start()
        with entered:
            self.assertTrue(entered.wait_for(lambda: active[0] == 2, timeout=1))
        workers[2].start()
        workers[2].join(timeout=1)
        self.assertFalse(workers[2].is_alive())
        self.assertLessEqual(peak[0], 2)
        self.assertEqual(results, [0])
        release.set()
        for worker in workers[:2]:
            worker.join(timeout=2)
            self.assertFalse(worker.is_alive())
        self.assertEqual(sorted(results), [0, 1, 1])
        metrics = self.store.delivery_metrics_snapshot()
        self.assertEqual(metrics["queue_depth"], 1)
        self.assertGreaterEqual(metrics["subscriber_count_with_backlog"], 1)
        self.assertEqual(metrics["max_subscriber_backlog"], 1)

    def test_delivery_metrics_report_retry_and_expired_lease_counts(self):
        with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
            self.subscribe()
        event_id = self._insert_job_event_fixture("tenant-a", "issuer:user-a", "job-metrics", "metrics")
        with self.store._db() as db:
            db.execute("UPDATE event_deliveries SET attempts=1, lease_until=0, status='sending' WHERE event_id=?", (event_id,))
        metrics = self.store.delivery_metrics_snapshot()
        self.assertEqual(metrics["expired_lease_count"], 1)
        self.assertEqual(metrics["queue_depth"], 0)
        self.assertEqual(metrics["outstanding"], 1)
        with self.store._db() as db:
            db.execute("UPDATE event_deliveries SET status='pending', attempts=1, next_attempt_at=0 WHERE event_id=?", (event_id,))
        metrics = self.store.delivery_metrics_snapshot()
        self.assertEqual(metrics["retry_count"], 1)
        self.assertEqual(metrics["queue_depth"], 1)
        self.assertEqual(metrics["outstanding"], 1)
        self.assertIn("oldest_event_age_seconds", metrics)

    def test_delivery_metrics_distinguish_pending_sending_retried_and_completed(self):
        with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
            self.subscribe()
        event_ids = [
            self._insert_job_event_fixture("tenant-a", "issuer:user-a", f"job-metric-state-{i}", "metrics")
            for i in range(4)
        ]
        with self.store._db() as db:
            db.execute("UPDATE event_deliveries SET status='sending',attempts=2,lease_until=? WHERE event_id=?", (int(self.store.clock()) + 30, event_ids[1]))
            db.execute("UPDATE event_deliveries SET status='pending',attempts=3 WHERE event_id=?", (event_ids[2],))
            db.execute("UPDATE event_deliveries SET status='delivered',attempts=1 WHERE event_id=?", (event_ids[3],))
        metrics = self.store.delivery_metrics_snapshot()
        self.assertEqual(metrics["queue_depth"], 2)  # pending-only: event 0 + event 2
        self.assertEqual(metrics["outstanding"], 3)  # pending + sending; delivered excluded
        self.assertEqual(metrics["retry_count"], 1)  # pending rows with attempts > 0
        self.assertEqual(metrics["outstanding_retry_count"], 3)  # (2-1) + (3-1), completed excluded

    def test_periodic_dispatch_scan_recovers_persisted_event_without_notification(self):
        with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
            self.subscribe(job_id="job-poll-recovery")
        first_scan = threading.Event()
        original_deliver = self.store.deliver_pending

        def observe_scan(**kwargs):
            result = original_deliver(**kwargs)
            first_scan.set()
            return result

        self.store.deliver_pending = observe_scan
        dispatcher = MCPEventDispatcher(
            self.store, poll_seconds=0.05, delivery_batch_size=1,
            cleanup_interval_seconds=3600,
        )
        dispatcher.start()
        try:
            self.assertTrue(first_scan.wait(1), "dispatcher did not complete its initial empty scan")
            event_id = self._insert_job_event_fixture(
                "tenant-a", "issuer:user-a", "job-poll-recovery", "persisted without wakeup",
            )
            # The fixture commits directly and deliberately does not call
            # notify_dispatcher; periodic polling must discover the row.
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                with self.store._db() as db:
                    state = db.execute(
                        "SELECT status FROM event_deliveries WHERE event_id=?", (event_id,),
                    ).fetchone()["status"]
                if state == "delivered":
                    break
                threading.Event().wait(0.01)
            self.assertEqual(state, "delivered")
        finally:
            dispatcher.stop()

    def test_concurrent_delivery_workers_claim_each_event_once(self):
        with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
            self.subscribe()
        self._insert_job_event_fixture("tenant-a", "issuer:user-a", "task-concurrent", "Finished")
        entered = threading.Event()
        release = threading.Event()
        calls = []

        def blocking_post(url, body, headers):
            if b'"eventId"' in body:
                calls.append((url, body, headers))
                entered.set()
                if not release.wait(timeout=5):
                    raise TimeoutError("test did not release the first delivery worker")
                return 204, b""
            payload = json.loads(body)
            return 200, json.dumps({"challenge": payload["challenge"]}).encode()

        self.store.post_json = blocking_post
        first_result = []
        second_result = []
        second_started = threading.Event()
        first = threading.Thread(target=lambda: first_result.append(self.store.deliver_pending()))

        def run_second_worker():
            second_started.set()
            second_result.append(self.store.deliver_pending())

        second = threading.Thread(target=run_second_worker)
        first.start()
        try:
            self.assertTrue(entered.wait(timeout=1))
            second.start()
            self.assertTrue(second_started.wait(timeout=1))
            # Claims are transactionally exclusive. A second worker may scan
            # concurrently but cannot claim the same already-leased event.
            time.sleep(0.05)
            self.assertEqual(calls and len(calls), 1)
            self.assertEqual(second_result, [0])
        finally:
            release.set()
        first.join(timeout=2)
        second.join(timeout=2)
        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(first_result, [1])
        self.assertEqual(second_result, [0])
        self.assertEqual(len(calls), 1)

    def test_lease_reclaim_between_validation_and_renewal_prevents_callback(self):
        with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
            self.subscribe(job_id="job-lease-race")
        self._insert_job_event_fixture("tenant-a", "issuer:user-a", "job-lease-race", "Finished")
        self.callback.requests.clear()
        original_db = self.store._db

        class InterleavingConnection:
            def __init__(self, connection):
                self.connection = connection

            def execute(self, sql, params=()):
                if sql.lstrip().startswith("UPDATE event_deliveries SET lease_until=?"):
                    # Simulate another worker reclaiming the lease after this
                    # worker's old SELECT snapshot but before its renewal.
                    with original_db() as competing:
                        competing.execute(
                            "UPDATE event_deliveries SET lease_token='reclaimed' WHERE event_id=?",
                            (params[1],),
                        )
                return self.connection.execute(sql, params)

            def __getattr__(self, name):
                return getattr(self.connection, name)

        @contextmanager
        def interleaving_db():
            with original_db() as connection:
                yield InterleavingConnection(connection)

        self.store._db = interleaving_db
        self.assertEqual(self.store.deliver_pending(limit=1), 0)
        self.assertEqual(self.callback.requests, [])
        with original_db() as db:
            row = db.execute("SELECT status, lease_token FROM event_deliveries").fetchone()
        self.assertEqual(row["status"], "sending")
        self.assertEqual(row["lease_token"], "reclaimed")

    def test_null_ttl_means_no_expiration(self):
        with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
            result = self.store.subscribe(self.auth, {"name": "chatgpt.job.completed", "arguments": {}, "delivery": self.delivery, "ttlMs": None})
        self.assertIsNone(result["refreshBefore"])

    def test_new_database_parent_is_created_private(self):
        state_dir = Path(self.tmp.name) / "private-events-state"
        store = MCPEventsStore(
            str(state_dir / "events.sqlite3"),
            encryption_key=b"p" * 32,
            post_json=self.callback.post,
        )
        self.assertEqual(state_dir.stat().st_mode & 0o077, 0)

    def test_existing_insecure_database_parent_is_rejected(self):
        state_dir = Path(self.tmp.name) / "insecure-events-state"
        state_dir.mkdir(mode=0o755)
        state_dir.chmod(0o755)
        with self.assertRaises(PermissionError):
            MCPEventsStore(
                str(state_dir / "events.sqlite3"),
                encryption_key=b"p" * 32,
                post_json=self.callback.post,
            )

    def test_secret_length_is_enforced(self):
        with self.assertRaises(ValueError):
            _secret_key("whsec_" + base64.b64encode(b"short").decode())

    def test_unsubscribe_marks_pending_deliveries_terminal(self):
        with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
            self.subscribe(job_id="job-unsubscribe-pending")
        event_id = self._insert_job_event_fixture(
            "tenant-a", "issuer:user-a", "job-unsubscribe-pending", "Finished"
        )
        self.store.unsubscribe(self.auth, {
            "name": "chatgpt.job.completed",
            "arguments": {"job_id": "job-unsubscribe-pending"},
            "delivery": {"url": self.delivery["url"]},
        })
        self.assertEqual(self.store.deliver_pending(), 0)
        with self.store._db() as db:
            row = db.execute(
                "SELECT status, last_status FROM event_deliveries WHERE event_id=?",
                (event_id,),
            ).fetchone()
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["last_status"], 410)
        self.assertEqual(len(self.callback.requests), 1)  # challenge only; no event callback

    def test_gone_callback_deactivates_subscription(self):
        with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
            self.subscribe()
        first_event = self._insert_job_event_fixture("tenant-a", "issuer:user-a", "job-gone", "Finished")
        self.callback.fail_statuses = [410]
        self.assertEqual(self.store.deliver_pending(), 0)
        with self.store._db() as db:
            row = db.execute("SELECT active FROM event_subscriptions").fetchone()
            delivery = db.execute(
                "SELECT status, last_status FROM event_deliveries WHERE event_id=?",
                (first_event,),
            ).fetchone()
        self.assertEqual(row["active"], 0)
        self.assertEqual(delivery["status"], "failed")
        self.assertEqual(delivery["last_status"], 410)
        self._insert_job_event_fixture("tenant-a", "issuer:user-a", "job-gone-2", "Finished")
        with self.store._db() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM event_deliveries").fetchone()[0], 1)

    def test_unsubscribe_is_owner_scoped_and_idempotent(self):
        with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
            self.subscribe()
        self.store.unsubscribe(self.auth, {"name": "chatgpt.job.completed", "arguments": {}, "delivery": {"url": self.delivery["url"]}})
        self.store.unsubscribe(self.auth, {"name": "chatgpt.job.completed", "arguments": {}, "delivery": {"url": self.delivery["url"]}})
        with self.store._db() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM event_subscriptions WHERE active=1").fetchone()[0], 0)


    def test_unsubscribe_then_resubscribe_does_not_revive_old_generation(self):
        with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
            first = self.subscribe(job_id="job-generation")
        old_event = self._insert_job_event_fixture(
            "tenant-a", "issuer:user-a", "job-generation", "old",
            event_id="evt_old_generation",
        )
        self.store.unsubscribe(self.auth, {
            "name": "chatgpt.job.completed",
            "arguments": {"job_id": "job-generation"},
            "delivery": {"url": self.delivery["url"]},
        })
        with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
            second = self.subscribe(job_id="job-generation")
        self.assertEqual(first["id"], second["id"])
        new_event = self._insert_job_event_fixture(
            "tenant-a", "issuer:user-a", "job-generation", "new",
            event_id="evt_new_generation",
        )
        self.assertEqual(self.store.deliver_pending(limit=10), 1)
        with self.store._db() as db:
            old = db.execute("SELECT status, generation FROM event_deliveries WHERE event_id=?", (old_event,)).fetchone()
            new = db.execute("SELECT status, generation FROM event_deliveries WHERE event_id=?", (new_event,)).fetchone()
            sub = db.execute("SELECT generation FROM event_subscriptions WHERE id=?", (second["id"],)).fetchone()
        self.assertEqual(old["status"], "failed")
        self.assertEqual(new["status"], "delivered")
        self.assertEqual(old["generation"] + 1, new["generation"])
        self.assertEqual(new["generation"], sub["generation"])

    def test_unsubscribe_waits_for_inflight_callback_across_store_instances(self):
        with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
            self.subscribe()
        self._insert_job_event_fixture("tenant-a", "issuer:user-a", "job-unsubscribe-race", "done")
        entered = threading.Event()
        release = threading.Event()
        callback_calls = []

        def blocked_callback(_url, body, _headers):
            if b'"eventId"' in body:
                callback_calls.append(json.loads(body)["eventId"])
                entered.set()
                release.wait(timeout=2)
                return 204, b""
            payload = json.loads(body)
            return 200, json.dumps({"challenge": payload["challenge"]}).encode()

        self.store.post_json = blocked_callback
        second_store = MCPEventsStore(
            self.db,
            post_json=lambda _url, _body, _headers: (204, b""),
            encryption_key=b"k" * 32,
        )
        delivery_thread = threading.Thread(target=self.store.deliver_pending)
        delivery_thread.start()
        self.assertTrue(entered.wait(timeout=1))
        unsubscribe_done = threading.Event()
        unsubscribe_thread = threading.Thread(target=lambda: (
            second_store.unsubscribe(self.auth, {
                "name": "chatgpt.job.completed",
                "arguments": {},
                "delivery": {"url": self.delivery["url"]},
            }),
            unsubscribe_done.set(),
        ))
        unsubscribe_thread.start()
        self.assertFalse(unsubscribe_done.wait(timeout=0.1))
        release.set()
        delivery_thread.join(timeout=2)
        unsubscribe_thread.join(timeout=2)
        self.assertFalse(delivery_thread.is_alive())
        self.assertFalse(unsubscribe_thread.is_alive())
        self.assertTrue(unsubscribe_done.is_set())
        self.assertEqual(len(callback_calls), 1)
        self.assertEqual(self.store.deliver_pending(limit=10), 0)

    def test_stale_410_response_cannot_cancel_other_deliveries(self):
        now = [1_800_000_000]
        self.store.clock = lambda: now[0]
        with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
            self.subscribe()
        first_event = self._insert_job_event_fixture("tenant-a", "issuer:user-a", "job-stale-410-a", "A")
        second_event = self._insert_job_event_fixture("tenant-a", "issuer:user-a", "job-stale-410-b", "B")
        entered = threading.Event()
        release = threading.Event()
        calls = []
        def callback(_url, body, _headers):
            if b'"eventId"' in body:
                calls.append(json.loads(body)["eventId"])
                if len(calls) == 1:
                    entered.set()
                    release.wait(timeout=2)
                    return 410, b""
                return 204, b""
            payload = json.loads(body)
            return 200, json.dumps({"challenge": payload["challenge"]}).encode()
        self.store.post_json = callback
        first_result = []
        worker = threading.Thread(target=lambda: first_result.append(self.store.deliver_pending(limit=1)))
        worker.start()
        self.assertTrue(entered.wait(timeout=1))
        now[0] += 31
        context = multiprocessing.get_context("spawn")
        result_queue = context.Queue()
        process = context.Process(
            target=_deliver_in_separate_process,
            args=(self.db, b"k" * 32, now[0], result_queue),
        )
        process.start()
        process.join(timeout=3)
        self.assertFalse(process.is_alive())
        self.assertEqual(process.exitcode, 0)
        result_kind, result_value = result_queue.get(timeout=1)
        self.assertEqual(result_kind, "ok", result_value)
        self.assertEqual(result_value, 1)
        release.set()
        worker.join(timeout=2)
        self.assertFalse(worker.is_alive())
        with self.store._db() as db:
            sub = db.execute("SELECT active FROM event_subscriptions").fetchone()
            stale = db.execute("SELECT status FROM event_deliveries WHERE event_id=?", (first_event,)).fetchone()
            untouched = db.execute("SELECT status FROM event_deliveries WHERE event_id=?", (second_event,)).fetchone()
        self.assertEqual(sub["active"], 1)
        self.assertEqual(stale["status"], "delivered")
        self.assertEqual(untouched["status"], "pending")

    def test_retry_backoff_starts_at_callback_failure_time(self):
        now = [1_800_000_000]
        self.store.clock = lambda: now[0]
        with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
            self.subscribe(job_id="job-backoff-time")
        event_id = self._insert_job_event_fixture("tenant-a", "issuer:user-a", "job-backoff-time", "Finished")
        def slow_failure(_url, _body, _headers):
            now[0] += 10
            return 503, b""
        self.store.post_json = slow_failure
        self.assertEqual(self.store.deliver_pending(), 0)
        with self.store._db() as db:
            row = db.execute("SELECT next_attempt_at, attempts FROM event_deliveries WHERE event_id=?", (event_id,)).fetchone()
        self.assertEqual(row["attempts"], 1)
        self.assertEqual(row["next_attempt_at"], now[0] + 2)

    def test_expired_crash_lease_at_attempt_ceiling_is_terminal(self):
        with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
            self.subscribe(job_id="job-crash-ceiling")
        event_id = self._insert_job_event_fixture("tenant-a", "issuer:user-a", "job-crash-ceiling", "Finished")
        now = int(self.store.clock())
        with self.store._db() as db:
            db.execute(
                """UPDATE event_deliveries SET status='sending', attempts=5,
                   lease_until=?, lease_token='abandoned' WHERE event_id=?""",
                (now - 1, event_id),
            )
        self.assertEqual(self.store.deliver_pending(), 0)
        with self.store._db() as db:
            row = db.execute("SELECT status, attempts, last_status FROM event_deliveries WHERE event_id=?", (event_id,)).fetchone()
        self.assertEqual((row["status"], row["attempts"], row["last_status"]), ("failed", 5, 599))

    def test_recent_event_completed_before_subscribe_request_is_not_backfilled(self):
        now = [1_800_000_000.5]
        self.store.clock = lambda: now[0]
        old_event = self._insert_job_event_fixture(
            "tenant-a", "issuer:user-a", "job-before-request", "Finished",
            event_id="evt_before_request",
            completed_at="2027-01-15T07:59:30Z",
        )
        # The event was ingested at 08:00:00.5; subscribe begins 30 seconds
        # later. Backfill is based on ingestion time, never completed_at.
        now[0] = float(__import__("datetime").datetime.fromisoformat("2027-01-15T08:00:00+00:00").timestamp()) + 30.5
        with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
            self.subscribe(job_id="job-before-request")
        with self.store._db() as db:
            count = db.execute("SELECT count(*) FROM event_deliveries WHERE event_id=?", (old_event,)).fetchone()[0]
        self.assertEqual(count, 0)



if __name__ == "__main__":
    unittest.main()


class TestDefaultPinnedTransportLifecycle(unittest.TestCase):
    """Verification and delivery both use the guarded, pinned HTTPS transport."""

    def test_callback_verification_and_event_delivery_use_pinned_transport(self):
        tmp = tempfile.TemporaryDirectory(dir="/dev/shm")
        self.addCleanup(tmp.cleanup)
        database = str(Path(tmp.name) / "events.sqlite3")
        auth = SimpleNamespace(
            principal=SimpleNamespace(tenant_id="tenant-a", principal_id="issuer:user-a")
        )
        delivery = {
            "mode": "webhook",
            "url": "https://events.example.test/callback/abc",
            "secret": "whsec_" + base64.b64encode(b"s" * 32).decode(),
        }
        resolved = []
        pinned = []
        requests = []

        class Response:
            status = 204

            def __init__(self, url, body):
                self.url = url
                self.body = body

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def geturl(self):
                return self.url

            def read(self, limit):
                return self.body[:limit]

        class Opener:
            def open(self, request, timeout):
                requests.append(request)
                payload = json.loads(request.data.decode("utf-8"))
                if payload.get("type") == "verification":
                    body = json.dumps({"challenge": payload["challenge"]}).encode("utf-8")
                else:
                    body = b""
                return Response(request.full_url, body)

        class PinnedHandler:
            def __init__(self, pinned_ip, *, deadline=None, total_timeout=None):
                pinned.append((pinned_ip, deadline))

            def cancel_deadlines(self):
                pass

        store = MCPEventsStore(database, encryption_key=b"k" * 32)
        with (
            patch(
                "src.session_ops.mcp_events._resolve_validated_address",
                side_effect=lambda url, description, deadline=None: (
                    resolved.append((url, description, deadline)) or "93.184.216.34"
                ),
            ),
            patch("src.session_ops.mcp_events._PinnedHTTPSHandler", PinnedHandler),
            patch(
                "src.session_ops.mcp_events.urllib.request.build_opener",
                return_value=Opener(),
            ),
        ):
            store.subscribe(auth, {
                "name": "chatgpt.job.completed",
                "arguments": {},
                "delivery": delivery,
            })
            with store._db() as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    "INSERT INTO event_outbox(event_id,event_key,tenant_id,principal_id,name,data_json,created_at) "
                    "VALUES(?,?,?,?,?,?,?)",
                    ("evt_pinned_transport", "test-fixture:event:evt_pinned_transport",
                     "tenant-a", "issuer:user-a", "chatgpt.job.completed",
                     json.dumps({"job_id": "job-pinned-transport", "status": "succeeded",
                                 "summary": "Finished", "completed_at": "2026-11-30T00:00:00Z"}),
                     float(store.clock())),
                )
                subscription = db.execute(
                    "SELECT id,generation FROM event_subscriptions WHERE name='chatgpt.job.completed'"
                ).fetchone()
                db.execute(
                    "INSERT INTO event_deliveries(event_id,subscription_id,status,generation) "
                    "VALUES(?,?,'pending',?)",
                    ("evt_pinned_transport", subscription["id"], subscription["generation"]),
                )
            self.assertEqual(store.deliver_pending(limit=1), 1)

        self.assertEqual(len(requests), 2, "one verification POST and one event POST expected")
        self.assertEqual(len(resolved), 2, "both POST paths must resolve and validate")
        self.assertEqual(len(pinned), 2, "both POST paths must install a pinned HTTPS handler")
        self.assertTrue(all(ip == "93.184.216.34" for ip, _ in pinned))
        self.assertEqual(
            [json.loads(request.data.decode("utf-8")).get("type") for request in requests],
            ["verification", None],
        )


class TestCallbackRedirectRejected(unittest.TestCase):
    def test_callback_post_does_not_follow_redirect(self):
        url = "https://callback.example.test/events"
        redirected = "https://attacker.example.test/collect"
        requests = []
        captured = {}

        class PinnedHandler:
            def __init__(self, pinned_ip, *, deadline=None, total_timeout=None):
                captured["pinned_ip"] = pinned_ip

            def cancel_deadlines(self):
                pass

        class Opener:
            def open(self, request, timeout):
                requests.append(request)
                raise urllib.error.HTTPError(
                    request.full_url,
                    302,
                    "Found",
                    {"Location": redirected},
                    io.BytesIO(b"redirect"),
                )

        def build_opener(*handlers):
            captured["handlers"] = handlers
            return Opener()

        with (
            patch(
                "src.session_ops.mcp_events._resolve_validated_address",
                return_value="93.184.216.34",
            ),
            patch("src.session_ops.mcp_events._PinnedHTTPSHandler", PinnedHandler),
            patch(
                "src.session_ops.mcp_events.urllib.request.build_opener",
                side_effect=build_opener,
            ),
        ):
            status, body = _post_public_https(
                url, b'{"type":"verification"}', {"Content-Type": "application/json"}
            )

        self.assertEqual(status, 302)
        self.assertEqual(body, b"redirect")
        self.assertEqual(len(requests), 1, "the redirect target must never be requested")
        self.assertEqual(captured["pinned_ip"], "93.184.216.34")
        redirect_handler = next(
            handler for handler in captured["handlers"]
            if isinstance(handler, urllib.request.HTTPRedirectHandler)
        )
        self.assertIsNone(
            redirect_handler.redirect_request(
                requests[0], None, 302, "Found",
                {"Location": redirected}, redirected,
            )
        )
