"""Integration tests against the real MCP SDK.

These tests deliberately use the installed SDK rather than mocked handlers.
The SDK is optional for the core package, so this entire test class is skipped
only when importing the top-level ``mcp`` package raises ImportError.
"""

import asyncio
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

try:
    import mcp  # noqa: F401
except ImportError:
    mcp = None

from src.session_ops.mcp_server import (
    MCPToolService,
    TOOL_SCHEMAS,
    build_mcp_server,
    build_mcp_server_instructions,
)
from src.session_ops.mcp_auth import JWTVerifier
from src.session_ops.scopes import EVENTS_READ_SCOPE, EVENTS_WRITE_SCOPE


@unittest.skipIf(mcp is None, "MCP SDK is not installed")
class MCPSDKIntegrationTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        from starlette.applications import Starlette
        from mcp import types
        from mcp.server import Server
        from mcp.server.context import ServerRequestContext

        cls.Starlette = Starlette
        cls.types = types
        cls.Server = Server
        cls.ServerRequestContext = ServerRequestContext

        cls.verifier = JWTVerifier(
            issuer="https://issuer.example.test/realm",
            audience="https://session-ops.example.test/mcp",
            realm_namespace="session_ops",
        )
        # build_mcp_server validates the service type and non-None store.
        # The unauthenticated handler path under test never dispatches to it.
        cls.service = MCPToolService(object())
        cls.app = build_mcp_server(cls.service, cls.verifier)

    def _inner_app(self):
        inner = getattr(self.app, "inner", None)
        self.assertIsNotNone(
            inner,
            "build_mcp_server did not return the expected auth wrapper",
        )
        self.assertIsInstance(inner, self.Starlette)
        return inner

    def _route_paths(self):
        inner = self._inner_app()
        return [
            getattr(route, "path", None)
            for route in inner.routes
        ]

    def test_builds_real_starlette_app_at_verifier_audience_path(self):
        expected_path = urlsplit(self.verifier.audience).path or "/mcp"
        route_paths = self._route_paths()

        self.assertIn(
            expected_path,
            route_paths,
            "The real Starlette app does not expose the verifier audience path",
        )

    @classmethod
    def _find_server(cls):
        inner = getattr(cls.app, "inner", None)
        routes = getattr(inner, "routes", ())
        attempts = []

        for index, route in enumerate(routes):
            endpoint = getattr(route, "endpoint", None)
            route_app = getattr(route, "app", None)

            candidates = (
                ("endpoint.session_manager.app", endpoint, "session_manager", "app"),
                ("endpoint.session_manager._app", endpoint, "session_manager", "_app"),
                ("route.app.session_manager.app", route_app, "session_manager", "app"),
                ("route.app.session_manager._app", route_app, "session_manager", "_app"),
            )

            for description, root, first, second in candidates:
                try:
                    manager = getattr(root, first)
                    candidate = getattr(manager, second)
                except (AttributeError, TypeError):
                    attempts.append(
                        "route[%d].%s: unavailable" % (index, description)
                    )
                    continue

                if isinstance(candidate, cls.Server):
                    return candidate

                attempts.append(
                    "route[%d].%s: found %s"
                    % (index, description, type(candidate).__name__)
                )

        route_details = [
            {
                "path": getattr(route, "path", None),
                "endpoint_type": type(
                    getattr(route, "endpoint", None)
                ).__name__,
                "app_type": type(getattr(route, "app", None)).__name__,
            }
            for route in routes
        ]
        raise AssertionError(
            "Could not locate mcp.server.Server in the real SDK app. "
            "Tried: %r. Routes: %r"
            % (attempts, route_details)
        )

    def _handler(self, server, method):
        entry = server.get_request_handler(method)
        self.assertIsNotNone(
            entry,
            "SDK did not register request handler %r" % method,
        )
        handler = getattr(entry, "handler", None)
        self.assertTrue(
            callable(handler),
            "SDK handler entry for %r has no callable handler: %r"
            % (method, entry),
        )
        return handler

    def _request_context(self, method):
        return self.ServerRequestContext(
            session=None,
            lifespan_context=None,
            protocol_version="2025-11-25",
            method=method,
            request_id="probe-1",
        )

    def test_real_sdk_registers_list_and_call_handlers(self):
        server = self._find_server()

        list_handler = self._handler(server, "tools/list")
        call_handler = self._handler(server, "tools/call")

        self.assertTrue(callable(list_handler))
        self.assertTrue(callable(call_handler))

    def test_real_tools_list_returns_the_frozen_tool_surface(self):
        server = self._find_server()
        handler = self._handler(server, "tools/list")
        context = self._request_context("tools/list")

        result = asyncio.run(handler(context, None))

        self.assertIsInstance(result, self.types.ListToolsResult)
        actual_names = {tool.name for tool in result.tools}
        expected_names = (
            set(TOOL_SCHEMAS)
            - {"work_item.submit", "work_item.pr.bind",
               "chatgpt.events.list", "chatgpt.events.ack"}
        )
        self.assertEqual(actual_names, expected_names)
        self.assertNotIn("chatgpt.events.list", actual_names)
        self.assertNotIn("chatgpt.events.ack", actual_names)

    def test_real_tools_list_exposes_submit_only_after_explicit_enable(self):
        server = self._find_server()
        handler = self._handler(server, "tools/list")
        context = self._request_context("tools/list")
        self.service.work_item_submit_enabled = True
        try:
            result = asyncio.run(handler(context, None))
            actual_names = {tool.name for tool in result.tools}
            self.assertIn("work_item.submit", actual_names)
        finally:
            self.service.work_item_submit_enabled = False

    def test_events_handlers_register_and_advertise_capability(self):
        import base64
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace
        from src.session_ops.authority import Principal
        from src.session_ops.mcp_auth import AuthContext
        from src.session_ops.mcp_events import MCPEventsStore, build_event_request_models

        with tempfile.TemporaryDirectory(dir="/dev/shm") as tmp:
            store = MCPEventsStore(
                str(Path(tmp) / "events.sqlite3"),
                post_json=lambda _url, body, _headers: (
                    200,
                    __import__("json").dumps({"challenge": __import__("json").loads(body)["challenge"]}).encode(),
                ),
                encryption_key=b"e" * 32,
            )
            from src.session_ops.authority import NotAuthorized

            class WorkItemAuthority:
                def require_owner(self, principal, work_item_id):
                    if principal.principal_id != "session_ops:user-a":
                        raise NotAuthorized()
                    if work_item_id != "wi_12345678-1234-4234-8234-123456789abc":
                        raise NotAuthorized()

            service = MCPToolService(WorkItemAuthority())
            app = build_mcp_server(service, self.verifier, events_store=store)
            previous_app = type(self).app
            try:
                type(self).app = app
                server = self._find_server()
            finally:
                type(self).app = previous_app

            handlers = [server.get_request_handler(method) for method in (
                "events/list", "events/subscribe", "events/unsubscribe"
            )]
            self.assertTrue(all(handler is not None for handler in handlers))

            middleware = next(
                item for item in server.middleware
                if getattr(item, "__name__", "") == "advertise_events_capability"
            )

            async def next_initialize(_ctx):
                return {"capabilities": {"tools": {}}, "protocolVersion": "2025-03-26"}

            advertised = asyncio.run(middleware(self._request_context("initialize"), next_initialize))
            self.assertEqual(advertised["capabilities"]["events"], {})

            async def next_discover(_ctx):
                return {"capabilities": {"tools": {}}, "supportedVersions": ["2026-07-28"], "resultType": "complete"}

            discovered = asyncio.run(middleware(self._request_context("server/discover"), next_discover))
            self.assertEqual(discovered["capabilities"]["events"], {})

            auth = AuthContext(
                Principal(tenant_id="tenant-a", principal_id="session_ops:user-a"),
                [EVENTS_READ_SCOPE, EVENTS_WRITE_SCOPE],
                "https://issuer.example.test/realm",
                "user-a",
                "session_ops",
            )
            context = self._request_context("events/list")
            context.request = SimpleNamespace(scope={"state": {"session_ops_auth": auth}})
            EventsListParams, EventsSubscribeParams, EventsUnsubscribeParams = build_event_request_models()
            listed = asyncio.run(handlers[0].handler(context, EventsListParams()))
            self.assertEqual(listed["events"][0]["name"], "chatgpt.job.completed")

            with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
                subscribed = asyncio.run(handlers[1].handler(
                    context,
                    EventsSubscribeParams.model_validate({
                        "name": "chatgpt.job.completed",
                        "arguments": {},
                        "delivery": {
                            "mode": "webhook",
                            "url": "https://events.example.test/callback",
                            "secret": "whsec_" + base64.b64encode(b"s" * 32).decode(),
                        },
                    }),
                ))
            self.assertTrue(subscribed["id"].startswith("sub_"))

            # Filtered subscriptions must be owned by the authenticated principal.
            filtered_params = EventsSubscribeParams.model_validate({
                "name": "chatgpt.job.completed",
                "arguments": {
                    "job_id": "wi_12345678-1234-4234-8234-123456789abc",
                },
                "delivery": {
                    "mode": "webhook",
                    "url": "https://events.example.test/filtered-owner",
                    "secret": "whsec_" + base64.b64encode(b"f" * 32).decode(),
                },
            })
            with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
                filtered = asyncio.run(handlers[1].handler(context, filtered_params))
            self.assertTrue(filtered["id"].startswith("sub_"))

            delegate_auth = AuthContext(
                Principal(tenant_id="tenant-a", principal_id="session_ops:delegate"),
                [EVENTS_READ_SCOPE, EVENTS_WRITE_SCOPE],
                "https://issuer.example.test/realm",
                "delegate",
                "session_ops",
            )
            delegate_context = self._request_context("events/subscribe")
            delegate_context.request = SimpleNamespace(scope={"state": {"session_ops_auth": delegate_auth}})
            from mcp.shared.exceptions import MCPError
            with self.assertRaises(MCPError) as ownership_error:
                asyncio.run(handlers[1].handler(delegate_context, filtered_params))
            self.assertEqual(ownership_error.exception.data, {"reason": "job_not_owned"})

            store.post_json = lambda _url, _body, _headers: (200, b'{"challenge":"wrong"}')
            with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
                with self.assertRaises(MCPError) as callback_error:
                    asyncio.run(handlers[1].handler(
                        context,
                        EventsSubscribeParams.model_validate({
                            "name": "chatgpt.job.completed",
                            "arguments": {},
                            "delivery": {
                                "mode": "webhook",
                                "url": "https://events.example.test/second-callback",
                                "secret": "whsec_" + base64.b64encode(b"z" * 32).decode(),
                            },
                        }),
                    ))
            self.assertEqual(callback_error.exception.code, -32015)
            self.assertEqual(callback_error.exception.data, {"reason": "challenge_failed"})

    def test_streamable_http_events_handshake_and_lifecycle(self):
        import base64
        import json
        import tempfile
        from pathlib import Path
        from src.session_ops.authority import Principal
        from src.session_ops.mcp_auth import AuthContext
        from src.session_ops.mcp_events import MCPEventsStore

        class TokenProvider:
            audience = "https://resource.example.test/mcp"

            def verify(self, token):
                self_token = token
                if self_token != "probe-token":
                    raise AssertionError("unexpected token")
                return AuthContext(
                    Principal("tenant-a", "session_ops:user-a"),
                    [EVENTS_READ_SCOPE, EVENTS_WRITE_SCOPE],
                    "https://issuer.example.test/realm",
                    "user-a",
                    "session_ops",
                )

        async def run_protocol(app, store):
            async def send_rpc(payload, session_id=None):
                body = __import__("json").dumps(payload).encode()
                headers = [
                    (b"authorization", b"Bearer probe-token"),
                    (b"accept", b"application/json, text/event-stream"),
                    (b"content-type", b"application/json"),
                    (b"host", b"resource.example.test"),
                ]
                if session_id:
                    headers.append((b"mcp-session-id", session_id.encode()))
                messages = []
                first = True
                disconnected = asyncio.Event()
                response_complete = asyncio.Event()

                async def receive():
                    nonlocal first
                    if first:
                        first = False
                        return {"type": "http.request", "body": body, "more_body": False}
                    await disconnected.wait()
                    return {"type": "http.disconnect"}

                async def send(message):
                    messages.append(message)
                    if (
                        message["type"] == "http.response.body"
                        and not message.get("more_body", False)
                    ):
                        response_complete.set()

                scope = {
                    "type": "http",
                    "asgi": {"version": "3.0"},
                    "http_version": "1.1",
                    "method": "POST",
                    "scheme": "https",
                    "path": "/mcp",
                    "raw_path": b"/mcp",
                    "query_string": b"",
                    "root_path": "",
                    "headers": headers,
                    "client": ("127.0.0.1", 12345),
                    "server": ("resource.example.test", 443),
                }

                async def disconnect_later():
                    # Keep the client connected until the complete JSON/SSE
                    # response is sent. A fixed 50ms disconnect raced the
                    # SDK's thread-pool callback verification on loaded CI
                    # runners and converted a valid response into an empty
                    # body/StopIteration. Retain a finite guard for hangs.
                    try:
                        await asyncio.wait_for(response_complete.wait(), timeout=2.0)
                    except asyncio.TimeoutError:
                        pass
                    disconnected.set()

                stopper = asyncio.create_task(disconnect_later())
                await app(scope, receive, send)
                await stopper
                start = next(item for item in messages if item["type"] == "http.response.start")
                response_headers = {key.decode().lower(): value.decode() for key, value in start["headers"]}
                response_body = b"".join(
                    item.get("body", b"") for item in messages if item["type"] == "http.response.body"
                ).decode()
                data_lines = [
                    line[6:] for line in response_body.splitlines()
                    if line.startswith("data: ")
                ]
                self.assertTrue(
                    data_lines,
                    "MCP response contained no SSE data line: "
                    f"status={start['status']} headers={response_headers!r} "
                    f"body={response_body!r} messages={messages!r}",
                )
                return start["status"], response_headers, json.loads(data_lines[0])

            inner = app.inner
            async with inner.router.lifespan_context(inner):
                status, headers, initialized = await send_rpc({
                    "jsonrpc": "2.0", "id": 1, "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "events-poc", "version": "1"},
                    },
                })
                self.assertEqual(status, 200)
                self.assertEqual(initialized["result"]["capabilities"]["events"], {})
                session_id = headers["mcp-session-id"]

                status, _headers, listed = await send_rpc(
                    {"jsonrpc": "2.0", "id": 2, "method": "events/list", "params": {}},
                    session_id,
                )
                self.assertEqual(status, 200)
                self.assertEqual(listed["result"]["events"][0]["name"], "chatgpt.job.completed")

                secret = "whsec_" + base64.b64encode(b"w" * 32).decode()
                with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
                    status, _headers, subscribed = await send_rpc({
                        "jsonrpc": "2.0", "id": 3, "method": "events/subscribe",
                        "params": {
                            "name": "chatgpt.job.completed",
                            "arguments": {},
                            "delivery": {"mode": "webhook", "url": "https://events.example.test/callback", "secret": secret},
                            "ttlMs": None,
                        },
                    }, session_id)
                self.assertEqual(status, 200)
                self.assertTrue(subscribed["result"]["id"].startswith("sub_"))
                self.assertIsNone(subscribed["result"]["refreshBefore"])

                status, _headers, unsubscribed = await send_rpc({
                    "jsonrpc": "2.0", "id": 4, "method": "events/unsubscribe",
                    "params": {
                        "name": "chatgpt.job.completed",
                        "arguments": {},
                        "delivery": {"mode": "webhook", "url": "https://events.example.test/callback"},
                    },
                }, session_id)
                self.assertEqual(status, 200)
                self.assertEqual(unsubscribed["result"], {})

        with tempfile.TemporaryDirectory(dir="/dev/shm") as tmp:
            callback_thread_ids = []

            def post_json(_url, body, _headers):
                callback_thread_ids.append(threading.get_ident())
                return (
                    200,
                    json.dumps({"challenge": json.loads(body)["challenge"]}).encode(),
                )

            store = MCPEventsStore(
                str(Path(tmp) / "events.sqlite3"),
                encryption_key=b"h" * 32,
                post_json=post_json,
            )
            app = build_mcp_server(
                self.service,
                TokenProvider(),
                events_store=store,
            )
            asyncio.run(run_protocol(app, store))
            loop_thread_id = threading.get_ident()
            self.assertTrue(callback_thread_ids)
            self.assertNotEqual(callback_thread_ids[0], loop_thread_id)

    def test_real_tools_call_rejects_missing_request_authentication(self):
        server = self._find_server()
        handler = self._handler(server, "tools/call")
        context = self._request_context("tools/call")
        params = self.types.CallToolRequestParams(
            name="work_item.get",
            arguments={},
        )

        result = asyncio.run(handler(context, params))

        self.assertIsInstance(result, self.types.CallToolResult)
        self.assertIs(result.is_error, True)
        self.assertIsInstance(result.structured_content, dict)
        self.assertEqual(
            result.structured_content["error"]["code"],
            "UNAUTHENTICATED",
        )

    def test_stateless_http_mode_handles_initialize_and_tools_list_without_session_header(self):
        import json
        from src.session_ops.authority import Principal
        from src.session_ops.mcp_auth import AuthContext

        auth_context = AuthContext(
            Principal("tenant-stateless", "session_ops:user-stateless"),
            ["session_ops.work_item.read"],
            "https://issuer.example.test/realm",
            "user-stateless",
            "session_ops",
        )

        class TokenProvider:
            audience = "https://mcp.example.test/mcp"

            def verify(self, _token):
                return auth_context

        app = build_mcp_server(
            self.service,
            TokenProvider(),
            stateless_http=True,
        )

        async def run_stateless():
            inner = app.inner

            async def send_rpc(payload):
                body = json.dumps(payload).encode()
                sent = []
                delivered = False
                disconnected = asyncio.Event()
                response_complete = asyncio.Event()

                async def receive():
                    nonlocal delivered
                    if not delivered:
                        delivered = True
                        return {"type": "http.request", "body": body, "more_body": False}
                    await disconnected.wait()
                    return {"type": "http.disconnect"}

                async def send(message):
                    sent.append(message)
                    if (
                        message["type"] == "http.response.body"
                        and not message.get("more_body", False)
                    ):
                        response_complete.set()

                scope = {
                    "type": "http",
                    "asgi": {"version": "3.0"},
                    "http_version": "1.1",
                    "method": "POST",
                    "scheme": "https",
                    "path": "/mcp",
                    "raw_path": b"/mcp",
                    "query_string": b"",
                    "root_path": "",
                    "headers": [
                        (b"host", b"mcp.example.test"),
                        (b"authorization", b"Bearer stateless-token"),
                        (b"content-type", b"application/json"),
                        (b"accept", b"application/json, text/event-stream"),
                    ],
                    "client": ("127.0.0.1", 12345),
                    "server": ("mcp.example.test", 443),
                }

                async def disconnect_later():
                    try:
                        await asyncio.wait_for(response_complete.wait(), timeout=2.0)
                    except asyncio.TimeoutError:
                        pass
                    disconnected.set()

                stopper = asyncio.create_task(disconnect_later())
                await app(scope, receive, send)
                await stopper
                start = next(m for m in sent if m["type"] == "http.response.start")
                headers = {k.decode().lower(): v.decode() for k, v in start["headers"]}
                raw_body = b"".join(
                    m.get("body", b"") for m in sent if m["type"] == "http.response.body"
                ).decode()
                if raw_body.lstrip().startswith("event:"):
                    data_lines = [
                        line[len("data:"):].strip()
                        for line in raw_body.splitlines()
                        if line.startswith("data:")
                    ]
                    parsed = json.loads(data_lines[-1])
                else:
                    parsed = json.loads(raw_body)
                return start["status"], headers, parsed

            async with inner.router.lifespan_context(inner):
                status, headers, initialized = await send_rpc({
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-11-25",
                        "capabilities": {},
                        "clientInfo": {"name": "stateless-test", "version": "1"},
                    },
                })
                self.assertEqual(status, 200)
                self.assertNotIn("mcp-session-id", headers)
                self.assertIn("result", initialized)
                from src.session_ops.mcp_server import TOOL_DESCRIPTIONS

                instructions = initialized["result"].get("instructions")
                self.assertIsInstance(instructions, str)
                for semantic in (
                    "GitHub",
                    "Server MCP (Rmc)",
                    "so-mcp",
                    "UUIDv4",
                    "chatgpt.job.wait",
                    "wait_cursor",
                    "chatgpt.session.read",
                    "62 KiB (63,488 bytes)",
                    "content_offset",
                    "message_id",
                    "total_chars",
                    "work_item.spec.create",
                    "work_item.accept",
                    "No push wakeup",
                    "timed_out=true",
                    "Reconnect and auth reload recovery",
                    "work_item.activity.list",
                ):
                    self.assertIn(semantic, instructions)
                self.assertNotIn("work_item.pr.bind", instructions)
                self.assertNotIn("chatgpt.events.", instructions)

                # Subsequent request succeeds with no mcp-session-id header.
                status, headers, listed = await send_rpc({
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/list",
                    "params": {},
                })
                self.assertEqual(status, 200)
                self.assertNotIn("mcp-session-id", headers)
                self.assertIn("tools", listed["result"])
                listed_tools = listed["result"]["tools"]
                expected_names = {
                    "work_item.create",
                    "work_item.get",
                    "work_item.list",
                    "work_item.activity.list",
                    "work_item.update",
                    "work_item.finish",
                    "work_item.spec.create",
                    "work_item.spec.get",
                    "work_item.accept",
                    "work_item.grant",
                    "work_item.revoke",
                    "session.link",
                    "session.unlink",
                    "session.list",
                    "session.context",
                    "session.deliverability",
                    "session.rotation.get",
                    "chatgpt.session.create",
                    "chatgpt.session.list",
                    "chatgpt.session.send",
                    "chatgpt.job.get",
                    "chatgpt.job.wait",
                    "chatgpt.session.read",
                }
                self.assertEqual(
                    {tool["name"] for tool in listed_tools},
                    expected_names,
                )
                descriptions = {
                    tool["name"]: tool.get("description")
                    for tool in listed_tools
                }
                self.assertEqual(
                    descriptions,
                    {name: TOOL_DESCRIPTIONS[name] for name in expected_names},
                )

        asyncio.run(run_stateless())

    def test_stateful_http_initialize_uses_dynamic_instructions(self):
        import json
        from starlette.testclient import TestClient
        from src.session_ops.authority import Principal
        from src.session_ops.mcp_auth import AuthContext

        auth_context = AuthContext(
            Principal("tenant-stateful", "session_ops:user-stateful"),
            ["session_ops.work_item.read"],
            "https://issuer.example.test/realm",
            "user-stateful",
            "session_ops",
        )

        class TokenProvider:
            audience = "https://mcp.example.test/mcp"

            def verify(self, _token):
                return auth_context

        app = build_mcp_server(self.service, TokenProvider())
        with TestClient(app, base_url="https://mcp.example.test") as client:
            response = client.post(
                "/mcp",
                headers={
                    "Authorization": "Bearer stateful-token",
                    "Accept": "application/json, text/event-stream",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-11-25",
                        "capabilities": {},
                        "clientInfo": {"name": "stateful-test", "version": "1"},
                    },
                },
            )
        self.assertEqual(response.status_code, 200, response.text)
        if "text/event-stream" in response.headers.get("content-type", ""):
            data = next(
                line[5:].strip()
                for line in response.text.splitlines()
                if line.startswith("data:")
            )
            initialized = json.loads(data)
        else:
            initialized = response.json()
        self.assertTrue(response.headers.get("mcp-session-id"))
        instructions = initialized["result"]["instructions"]
        self.assertIsInstance(instructions, str)
        self.assertIn("chatgpt.session.read", instructions)
        self.assertIn("content_offset > 0 requires limit=1", instructions)
        self.assertIn("total_chars", instructions)
        self.assertNotIn("work_item.pr.bind", instructions)
        self.assertNotIn("chatgpt.events.", instructions)


if __name__ == "__main__":
    unittest.main()
