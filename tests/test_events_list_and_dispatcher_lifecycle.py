"""Regression coverage for chatgpt.events.list and dispatcher lifecycle."""
import asyncio
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

# The production entrypoint imports uvicorn at module load; the test exercises
# its ASGI lifecycle without starting a network server.
sys.modules.setdefault("uvicorn", types.ModuleType("uvicorn"))

from src.session_ops.authority import Principal
from src.session_ops.mcp_auth import AuthContext
from src.session_ops.mcp_server import MCPToolService, _validate_arguments
from src.session_ops.scopes import (
    EVENTS_READ_SCOPE,
    EVENTS_WRITE_SCOPE,
    MCP_BEARER_CHALLENGE_SCOPE,
    SUPPORTED_SCOPES,
)
from scripts.run_mcp_server import create_application


class EventsStore:
    def __init__(self):
        self.calls = []

    def list_events(self, **kwargs):
        self.calls.append(kwargs)
        return {
            "items": [{"event_id": "evt-1"}],
            "next_cursor": "next-page" if kwargs["page_size"] == 1 else None,
        }


class EventsListTests(unittest.TestCase):
    def setUp(self):
        self.store = EventsStore()
        self.service = MCPToolService(object(), events_store=self.store)
        self.auth = AuthContext(
            principal=Principal(tenant_id="tenant-1", principal_id="tenant-1:user-1"),
            scopes=(EVENTS_READ_SCOPE, EVENTS_WRITE_SCOPE),
            issuer="https://issuer.example.test",
            subject="user-1",
            realm_namespace="test",
        )

    def test_no_argument_call_returns_stable_mcp_envelope(self):
        result = self.service.dispatch("chatgpt.events.list", None, self.auth)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["data"]["items"], [{"event_id": "evt-1"}])
        self.assertEqual(result["meta"]["contract_version"], "0.1")
        self.assertEqual(self.store.calls[0]["page_size"], 25)
        self.assertIsNone(self.store.calls[0]["cursor"])

    def test_filters_and_numeric_timestamp_are_forwarded(self):
        result = self.service.dispatch(
            "chatgpt.events.list",
            {
                "name": "chatgpt.job.completed",
                "job_id": "job-1",
                "work_item_id": "wi-1",
                "status": "pending",
                "after_created_at": 123.5,
            },
            self.auth,
        )
        self.assertTrue(result["ok"], result)
        call = self.store.calls[0]
        self.assertEqual(call["name"], "chatgpt.job.completed")
        self.assertEqual(call["job_id"], "job-1")
        self.assertEqual(call["work_item_id"], "wi-1")
        self.assertEqual(call["status"], "pending")
        self.assertEqual(call["after_created_at"], 123.5)

    def test_pagination_forwards_page_size_and_cursor(self):
        first = self.service.dispatch(
            "chatgpt.events.list", {"page_size": 1}, self.auth
        )
        second = self.service.dispatch(
            "chatgpt.events.list",
            {"page_size": 1, "cursor": first["data"]["next_cursor"]},
            self.auth,
        )
        self.assertTrue(first["ok"], first)
        self.assertTrue(second["ok"], second)
        self.assertEqual(self.store.calls[1]["page_size"], 1)
        self.assertEqual(self.store.calls[1]["cursor"], "next-page")

    def test_missing_read_or_write_scope_is_permission_denied_not_empty(self):
        for tool, required in (
            ("chatgpt.events.list", EVENTS_READ_SCOPE),
            ("chatgpt.events.ack", EVENTS_WRITE_SCOPE),
        ):
            auth = AuthContext(
                principal=self.auth.principal,
                scopes=(),
                issuer=self.auth.issuer,
                subject=self.auth.subject,
                realm_namespace=self.auth.realm_namespace,
            )
            result = self.service.dispatch(tool, {}, auth)
            self.assertFalse(result["ok"], result)
            self.assertEqual(result["error"]["code"], "PERMISSION_DENIED")
            self.assertIn(required, result["error"]["details"]["required_scopes"])
        self.assertEqual(self.store.calls, [])

    def test_number_schema_accepts_int_and_float_rejects_bool_and_nonfinite(self):
        self.assertEqual(
            _validate_arguments("chatgpt.events.list", {"after_created_at": 1})[
                "after_created_at"
            ],
            1,
        )
        self.assertEqual(
            _validate_arguments("chatgpt.events.list", {"after_created_at": 1.25})[
                "after_created_at"
            ],
            1.25,
        )
        for invalid in (True, float("nan"), float("inf"), -1):
            with self.subTest(value=invalid):
                with self.assertRaises(ValueError):
                    _validate_arguments(
                        "chatgpt.events.list", {"after_created_at": invalid}
                    )

    def test_event_scopes_are_in_supported_and_bearer_challenge_contract(self):
        self.assertEqual(EVENTS_READ_SCOPE, "session_ops.chatgpt.session.read")
        self.assertEqual(EVENTS_WRITE_SCOPE, "session_ops.chatgpt.session.write")
        self.assertIn(EVENTS_READ_SCOPE, SUPPORTED_SCOPES)
        self.assertIn(EVENTS_WRITE_SCOPE, SUPPORTED_SCOPES)
        self.assertEqual(MCP_BEARER_CHALLENGE_SCOPE, " ".join(SUPPORTED_SCOPES))


class DispatcherLifecycleTests(unittest.TestCase):
    def test_production_entrypoint_starts_once_stops_once_and_exposes_running(self):
        config = {
            "database_path": "/tmp/session-ops-dispatcher-lifecycle-test.sqlite3",
            "issuer": "https://issuer.example.test/realm",
            "audience": "https://resource.example.test/mcp",
            "realm_namespace": "realm",
            "tenant_claim": "tenant_id",
            "discovery_url": None,
            "memory_adapter_command": None,
        }
        events_store = mock.Mock()
        events_store.health_snapshot.return_value = {"outbox": {"pending": 0}}
        dispatcher = mock.Mock()
        running = {"value": False}

        def start():
            self.assertFalse(running["value"])
            running["value"] = True

        def stop():
            self.assertTrue(running["value"])
            running["value"] = False

        dispatcher.start.side_effect = start
        dispatcher.stop.side_effect = stop
        dispatcher.health_snapshot.side_effect = lambda: {
            "running": running["value"],
            "start_count": 1 if running["value"] else 1,
        }
        sweeper = mock.Mock()
        sweeper.health_snapshot.return_value = {}

        class Inner:
            async def __call__(self, scope, receive, send):
                while True:
                    message = await receive()
                    if message["type"] == "lifespan.startup":
                        await send({"type": "lifespan.startup.complete"})
                    elif message["type"] == "lifespan.shutdown":
                        await send({"type": "lifespan.shutdown.complete"})
                        return

        with tempfile.TemporaryDirectory() as tmp:
            key_path = Path(tmp) / "events.key"
            key_path.write_bytes(b"e" * 32)
            key_path.chmod(0o400)
            with (
                mock.patch.dict(os.environ, {
                    "SO_MCP_EVENTS_KEY_FILE": str(key_path),
                    "SO_MCP_EVENTS_DB": config["database_path"],
                }),
                mock.patch("scripts.run_mcp_server.SecureWorkItemStore") as store_type,
                mock.patch("scripts.run_mcp_server.JWTVerifier"),
                mock.patch(
                    "scripts.run_mcp_server.MCPEventsStore",
                    return_value=events_store,
                ),
                mock.patch(
                    "scripts.run_mcp_server.MCPEventDispatcher",
                    return_value=dispatcher,
                ) as dispatcher_type,
                mock.patch(
                    "scripts.run_mcp_server.ExecutionReconcileSweeper",
                    return_value=sweeper,
                ),
                mock.patch(
                    "scripts.run_mcp_server.build_mcp_server",
                    return_value=Inner(),
                ),
            ):
                store_type.return_value.connection_factory.return_value = object()
                app = create_application(config, session_ops=mock.Mock())

        dispatcher_type.assert_called_once()
        self.assertIn(dispatcher, app.background_tasks)
        messages = iter((
            {"type": "lifespan.startup"},
            {"type": "lifespan.shutdown"},
        ))
        sent = []

        async def receive():
            return next(messages)

        async def send(message):
            sent.append(message)

        asyncio.run(app({"type": "lifespan"}, receive, send))
        dispatcher.start.assert_called_once_with()
        dispatcher.stop.assert_called_once_with()
        self.assertFalse(running["value"])
        self.assertEqual(
            [item["type"] for item in sent],
            ["lifespan.startup.complete", "lifespan.shutdown.complete"],
        )
        snapshot = app.readiness_snapshot()
        self.assertIs(snapshot["dispatcher"]["running"], False)


if __name__ == "__main__":
    unittest.main()
