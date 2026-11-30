import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from mcp.shared.exceptions import MCPError

from src.session_ops.mcp_auth import AuthContext, JWTVerifier
from src.session_ops.mcp_events import build_event_request_models
from src.session_ops.mcp_server import MCPToolService, build_mcp_server


class _DummyStore:
    def require_owner(self, principal, work_item_id):
        return None


class _DummySessionOps:
    def enqueue(self, **kwargs):
        return {"job_id": "cgj_1", "status": "queued"}

    def send_prompt(self, **kwargs):
        return {"job_id": "cgj_2", "status": "queued"}

    def get_job(self, **kwargs):
        return {"job_id": "cgj_1", "status": "succeeded"}

    def read_session(self, **kwargs):
        return {"conversation_id": "conv-1", "messages": [], "complete": True, "next_after_message_id": None}

    def list_sessions(self, *, principal_id, tenant_id, page_size=25, cursor=None):
        return {"items": [{"conversation_id": "conv-1", "account": "acct3"}], "next_cursor": None}


class _DummyEventsStore:
    def _identity(self, auth):
        return (auth.principal.tenant_id, auth.principal.principal_id)

    def event_catalog(self):
        return [{"name": "chatgpt.job.completed", "delivery": ["webhook"]}]

    def subscribe(self, auth, payload):
        return {"subscription_id": "sub_1"}

    def unsubscribe(self, auth, payload):
        return {"unsubscribed": True}


class TestMCPProtocolCompatAndEventsAuth(unittest.TestCase):
    def setUp(self):
        self.service = MCPToolService(
            _DummyStore(),
            session_ops=_DummySessionOps(),
        )
        self.events_store = _DummyEventsStore()
        verifier = JWTVerifier(
            issuer="https://issuer.example.com",
            audience="https://mcp.example.com/so-mcp",
            realm_namespace="so-mcp",
            jwks_provider=SimpleNamespace(issuer="https://issuer.example.com", get_key=lambda kid: None),
        )
        app = build_mcp_server(
            self.service,
            verifier,
            events_store=self.events_store,
        )
        # Unwrap _BearerAuthASGIMiddleware -> Starlette/StreamableHTTPSessionManager -> MCP Server
        inner = getattr(app, "app", getattr(app, "_app", app))
        mgr = getattr(inner, "session_manager", None)
        if mgr is None and hasattr(inner, "state"):
            mgr = getattr(inner.state, "session_manager", None)
        if mgr is None:
            # Inspect closure/attributes for Server
            for obj in (app, inner):
                for v in vars(obj).values():
                    if hasattr(v, "get_request_handler"):
                        self.server = v
                        break
                    if hasattr(v, "app") and hasattr(v.app, "get_request_handler"):
                        self.server = v.app
                        break
        else:
            self.server = mgr.app

    def _ctx(self, auth):
        ctx = SimpleNamespace()
        ctx.request_id = "req-1"
        ctx.request = SimpleNamespace(
            scope={"state": {"session_ops_auth": auth} if auth is not None else {}},
            headers={},
        )
        return ctx

    def test_tool_success_returns_json_in_text_content_matching_structured_content(self):
        handler = self.server.request_handlers[
            __import__("mcp.types", fromlist=["CallToolRequest"]).CallToolRequest
        ]
        from mcp import types

        auth = AuthContext(
            issuer="https://issuer.example.com",
            realm_namespace="so-mcp",
            subject="user-1",
            scopes=frozenset({"session_ops.chatgpt.session.read"}),
            tenant_id="tenant-1",
            principal_id="tenant-1:user-1",
        )
        ctx = self._ctx(auth)
        req = types.CallToolRequest(
            method="tools/call",
            params=types.CallToolRequestParams(name="chatgpt.session.list", arguments={}),
        )
        with patch.object(self.server, "request_context", ctx):
            res = asyncio.run(handler(req))
        result = res.root
        self.assertFalse(result.isError)
        self.assertEqual(len(result.content), 1)
        parsed = json.loads(result.content[0].text)
        self.assertEqual(parsed, result.structuredContent)
        self.assertTrue(parsed["ok"])
        self.assertEqual(parsed["data"]["items"][0]["conversation_id"], "conv-1")

    def test_events_handlers_map_missing_auth_and_scope_error_to_mcp_error(self):
        EventsListParams, EventsSubscribeParams, EventsUnsubscribeParams = build_event_request_models()
        list_h = self.server.get_request_handler("events/list").handler
        sub_h = self.server.get_request_handler("events/subscribe").handler
        unsub_h = self.server.get_request_handler("events/unsubscribe").handler

        # Missing auth -> -32001
        with self.assertRaises(MCPError) as cm:
            asyncio.run(list_h(self._ctx(None), EventsListParams()))
        self.assertEqual(cm.exception.error.code, -32001)

        # Missing required scope -> -32003
        no_scope_auth = AuthContext(
            issuer="https://issuer.example.com",
            realm_namespace="so-mcp",
            subject="user-1",
            scopes=frozenset({"session_ops.work_item.read"}),
            tenant_id="tenant-1",
            principal_id="tenant-1:user-1",
        )
        for fn, params in (
            (list_h, EventsListParams()),
            (sub_h, EventsSubscribeParams(name="chatgpt.job.completed", arguments={}, delivery={"type": "webhook", "url": "https://example.com/hook", "secret": "whsec_" + "a" * 32})),
            (unsub_h, EventsUnsubscribeParams(subscription_id="sub_1")),
        ):
            with self.assertRaises(MCPError) as cm_scope:
                asyncio.run(fn(self._ctx(no_scope_auth), params))
            self.assertEqual(cm_scope.exception.error.code, -32003)
