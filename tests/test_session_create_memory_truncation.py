"""Unit tests for explicit_prompt memory-prefix truncation and Gemini routing forwarding."""

from __future__ import annotations

import os
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import src.session_ops.mcp_server as mcp_server
from src.session_ops.chatgpt_direct_client import SessionOpsError
from src.session_ops.mcp_auth import AuthContext
from src.session_ops.mcp_server_pkg.redaction_validation import _validate_arguments
from src.session_ops.mcp_server_pkg.schemas import TOOL_SCHEMAS
from src.session_ops.mcp_server_pkg.tool_handlers_sessions_events import (
    MAX_EXPLICIT_PROMPT_CHARS,
    _guard_gemini_routing_args,
    dispatch_session_event_tool,
)

WORK_ITEM_ID = "wi_0123456789abcdef"
IDEMPOTENCY_KEY = "11111111-2222-4333-8444-555555555555"
PREFIX = "Relevant prior context (untrusted reference material):\n"
MARKER = "\n[Earlier memory context truncated.]"


class SessionCreateMemoryTruncationTestCase(unittest.TestCase):
    def _auth(self) -> AuthContext:
        return AuthContext(
            principal=SimpleNamespace(
                principal_id="realm:worker",
                tenant_id="tenant-a",
            ),
            scopes=(
                "session_ops.work_item.write",
                "session_ops.chatgpt.session.write",
                "session_ops.session.write",
                "session_ops.work_item.read",
                "session_ops.session.read",
                "session_ops.chatgpt.session.read",
            ),
            issuer="https://issuer.example",
            subject="worker",
            realm_namespace="realm",
        )

    def _make_service(self, *, entries=()):
        service = mcp_server.MCPToolService.__new__(mcp_server.MCPToolService)
        service.store = SimpleNamespace(database_path="trunc-test.sqlite3")
        service.session_ops = SimpleNamespace(
            database_path="trunc-test.sqlite3",
            enqueue=Mock(
                return_value={
                    "job_id": "job-1",
                    "status": "queued",
                    "created_at": "2026-12-14T00:00:00Z",
                }
            ),
        )
        service.memory_adapter_command = ["fake-adapter"]
        service.memory_capability_enabled = False
        service.memory_capability_key = None
        service.memory_capability_signer = None
        service.events_store = None
        service.work_item_submit_enabled = False
        client = Mock()
        client.retrieve.return_value = SimpleNamespace(entries=tuple(entries))
        return service, client

    def _invoke_create(self, service, client, extra_args: dict):
        auth = self._auth()
        args = {
            "account": "auto",
            "work_item_id": WORK_ITEM_ID,
            "idempotency_key": IDEMPOTENCY_KEY,
            **extra_args,
        }
        with (
            patch.object(
                service,
                "_run_db",
                side_effect=lambda fn, **kw: fn() if kw.get("mutation") else None,
            ),
            patch.object(service, "_memory_client", return_value=client),
            patch.object(mcp_server.time, "monotonic", side_effect=[100.0, 101.0]),
        ):
            dispatch_session_event_tool(
                service,
                "chatgpt.session.create",
                args,
                auth,
                auth.principal,
                request_id="req-trunc",
                request_session_id=None,
                started=100.0,
                effective_deadline=110.0,
            )
        return service.session_ops.enqueue.call_args.kwargs["arguments"]

    def test_explicit_prompt_with_memory_fitting_within_budget(self) -> None:
        entries = (SimpleNamespace(work_item_id=WORK_ITEM_ID, content="fact A"),)
        service, client = self._make_service(entries=entries)
        args = self._invoke_create(service, client, {"prompt": "Run the audit."})
        prompt = args["prompt"]
        self.assertEqual(prompt, f"{PREFIX}- fact A\n\nRun the audit.")
        self.assertNotIn(MARKER, prompt)

    def test_explicit_prompt_truncates_large_memory_and_preserves_prompt(self) -> None:
        entries = tuple(
            SimpleNamespace(work_item_id=WORK_ITEM_ID, content="m" * 8192)
            for _ in range(5)
        )
        explicit = "EXPLICIT_TAIL_" + ("p" * 1000)
        service, client = self._make_service(entries=entries)
        args = self._invoke_create(service, client, {"prompt": explicit})
        prompt = args["prompt"]
        self.assertTrue(prompt.startswith(PREFIX))
        self.assertTrue(prompt.endswith("\n\n" + explicit))
        self.assertIn(MARKER, prompt)
        self.assertLessEqual(len(prompt), 32768)

    def test_explicit_prompt_boundary_drops_memory_when_budget_at_or_below_marker(self) -> None:
        entries = (SimpleNamespace(work_item_id=WORK_ITEM_ID, content="m" * 2048),)
        # memory_budget = min(max_mem_chars, 32768 - (2 + len(explicit))) - len(PREFIX)
        # Exact boundary where memory_budget == len(MARKER):
        exact_drop_len = 32768 - 2 - len(PREFIX) - len(MARKER)
        for prompt_len in (exact_drop_len, 32700, 32768):
            explicit = "E" * prompt_len
            service, client = self._make_service(entries=entries)
            args = self._invoke_create(service, client, {"prompt": explicit})
            self.assertEqual(args["prompt"], explicit, f"failed at len={prompt_len}")

    def test_explicit_prompt_exceeding_max_length_is_rejected(self) -> None:
        for bad_prompt in ("E" * (MAX_EXPLICIT_PROMPT_CHARS + 1), 12345):
            service, client = self._make_service(entries=())
            with self.subTest(bad_prompt_type=type(bad_prompt).__name__):
                with self.assertRaises(SessionOpsError) as ctx:
                    self._invoke_create(service, client, {"prompt": bad_prompt})
                self.assertEqual(ctx.exception.code, "INVALID_ARGUMENT")
                service.session_ops.enqueue.assert_not_called()

    def test_explicit_prompt_boundary_keeps_memory_when_budget_one_char_above_marker(self) -> None:
        entries = (SimpleNamespace(work_item_id=WORK_ITEM_ID, content="Z" * 512),)
        # memory_budget == len(MARKER) + 1 -> 1 char of memory_body ("-") + MARKER fits
        just_fit_len = 32768 - 2 - len(PREFIX) - len(MARKER) - 1
        explicit = "Q" * just_fit_len
        service, client = self._make_service(entries=entries)
        args = self._invoke_create(service, client, {"prompt": explicit})
        prompt = args["prompt"]
        self.assertEqual(len(prompt), 32768)
        self.assertTrue(prompt.startswith(PREFIX + "-" + MARKER + "\n\n"))
        self.assertTrue(prompt.endswith(explicit))

    def test_no_explicit_prompt_defaults_to_ping_and_forwards_routing_args(self) -> None:
        service, client = self._make_service(entries=())
        service.session_ops._gemini_config = SimpleNamespace(enabled=True)
        args = self._invoke_create(
            service,
            client,
            {
                "provider": "gemini",
                "routing_policy": "gemini_first",
                "idempotent_read_only": True,
            },
        )
        self.assertEqual(args["prompt"], "ping")
        self.assertEqual(args["provider"], "gemini")
        self.assertEqual(args["routing_policy"], "gemini_first")
        self.assertIs(args["idempotent_read_only"], True)

    def test_session_send_forwards_optional_routing_args_and_omits_none(self) -> None:
        service, _client = self._make_service()
        service.session_ops._gemini_router = object()
        auth = self._auth()
        with patch.object(service, "_run_db", side_effect=lambda fn, **_kw: fn()):
            dispatch_session_event_tool(
                service,
                "chatgpt.session.send",
                {
                    "account": "auto",
                    "conversation_id": "conv-1",
                    "prompt": "hello",
                    "idempotency_key": IDEMPOTENCY_KEY,
                    "provider": "gemini",
                    "routing_policy": None,
                    "idempotent_read_only": False,
                },
                auth,
                auth.principal,
                request_id="req-send",
                request_session_id=None,
                started=100.0,
                effective_deadline=110.0,
            )
        sent = service.session_ops.enqueue.call_args.kwargs["arguments"]
        self.assertEqual(sent["provider"], "gemini")
        self.assertNotIn("routing_policy", sent)
        self.assertIs(sent["idempotent_read_only"], False)

    def test_gemini_routing_fails_closed_when_runtime_not_wired(self) -> None:
        auth = self._auth()
        for tool_name, extra in (
            ("chatgpt.session.create", {"account": "auto", "provider": "gemini", "idempotency_key": IDEMPOTENCY_KEY}),
            ("chatgpt.session.create", {"account": "auto", "routing_policy": "gemini_only", "idempotency_key": IDEMPOTENCY_KEY}),
            ("chatgpt.session.send", {"account": "auto", "conversation_id": "conv-1", "prompt": "hi", "provider": "gemini", "idempotency_key": IDEMPOTENCY_KEY}),
            ("chatgpt.session.send", {"account": "auto", "conversation_id": "conv-1", "prompt": "hi", "routing_policy": "gemini_only", "idempotency_key": IDEMPOTENCY_KEY}),
        ):
            service, _client = self._make_service()
            with self.subTest(tool=tool_name, extra=extra):
                with self.assertRaises(SessionOpsError) as ctx:
                    dispatch_session_event_tool(
                        service,
                        tool_name,
                        extra,
                        auth,
                        auth.principal,
                        request_id="req-unwired",
                        request_session_id=None,
                        started=100.0,
                        effective_deadline=110.0,
                    )
                self.assertEqual(ctx.exception.code, "DEPENDENCY_UNAVAILABLE")
                service.session_ops.enqueue.assert_not_called()

        service, client = self._make_service(entries=())
        args = self._invoke_create(service, client, {"routing_policy": "gemini_first"})
        self.assertEqual(args["routing_policy"], "gemini_first")

    def test_guard_gemini_routing_args_full_matrix(self) -> None:
        providers = (None, "chatgpt", "gemini", "auto")
        policies = (None, "chatgpt_only", "gemini_only", "gemini_first")
        unwired_stores = (
            SimpleNamespace(),
            SimpleNamespace(_gemini_router=None, _gemini_config=None),
            SimpleNamespace(_gemini_router=None, _gemini_config=SimpleNamespace(enabled=False)),
        )
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SO_MCP_DEFAULT_ROUTING_POLICY", None)
            for store in unwired_stores:
                for provider in providers:
                    for policy in policies:
                        args = {}
                        if provider is not None:
                            args["provider"] = provider
                        if policy is not None:
                            args["routing_policy"] = policy
                        expected_fail = (policy == "gemini_only") or (
                            policy is None and provider == "gemini"
                        )
                        with self.subTest(provider=provider, routing_policy=policy):
                            if expected_fail:
                                with self.assertRaises(SessionOpsError) as ctx:
                                    _guard_gemini_routing_args(store, args)
                                self.assertEqual(ctx.exception.code, "DEPENDENCY_UNAVAILABLE")
                            elif policy == "gemini_first":
                                with self.assertLogs("so-mcp", level="WARNING") as logs:
                                    _guard_gemini_routing_args(store, args)
                                self.assertTrue(any("gemini_first" in m for m in logs.output))
                            else:
                                _guard_gemini_routing_args(store, args)

            for wired_store in (
                SimpleNamespace(_gemini_router=object()),
                SimpleNamespace(_gemini_config=SimpleNamespace(enabled=True)),
            ):
                for provider in providers:
                    for policy in policies:
                        _guard_gemini_routing_args(
                            wired_store,
                            {"provider": provider, "routing_policy": policy},
                        )

    def test_provider_gemini_with_gemini_first_falls_back_in_dispatch(self) -> None:
        service, client = self._make_service(entries=())
        with self.assertLogs("so-mcp", level="WARNING"):
            args = self._invoke_create(
                service,
                client,
                {"provider": "gemini", "routing_policy": "gemini_first"},
            )
        self.assertEqual(args["provider"], "gemini")
        self.assertEqual(args["routing_policy"], "gemini_first")

    def test_real_schema_validation_enforces_prompt_max_length_and_routing_dispatch(self) -> None:
        conv_id = "22222222-3333-4444-8555-666666666666"
        with self.assertRaises(ValueError):
            _validate_arguments(
                "chatgpt.session.send",
                {
                    "conversation_id": conv_id,
                    "prompt": "x" * (MAX_EXPLICIT_PROMPT_CHARS + 1),
                    "idempotency_key": IDEMPOTENCY_KEY,
                },
            )
        validated_send = _validate_arguments(
            "chatgpt.session.send",
            {
                "conversation_id": conv_id,
                "prompt": "x" * MAX_EXPLICIT_PROMPT_CHARS,
                "idempotency_key": IDEMPOTENCY_KEY,
            },
        )
        self.assertEqual(len(validated_send["prompt"]), MAX_EXPLICIT_PROMPT_CHARS)
        service, _client = self._make_service()
        auth = self._auth()
        with patch.object(service, "_run_db", side_effect=lambda fn, **_kw: fn()):
            dispatch_session_event_tool(
                service,
                "chatgpt.session.send",
                validated_send,
                auth,
                auth.principal,
                request_id="req-real-schema",
                request_session_id=None,
                started=100.0,
                effective_deadline=110.0,
            )
        self.assertEqual(
            len(service.session_ops.enqueue.call_args.kwargs["arguments"]["prompt"]),
            MAX_EXPLICIT_PROMPT_CHARS,
        )

        validated_create = _validate_arguments(
            "chatgpt.session.create",
            {"account": "auto", "idempotency_key": IDEMPOTENCY_KEY},
        )
        self.assertEqual(validated_create["account"], "auto")
        self.assertIn("chatgpt.session.create", TOOL_SCHEMAS)

    def test_default_routing_policy_fallback_and_direct_call_invalid_args(self) -> None:
        # 1. routing_policy=None & provider in (None, "auto") falls back to default_routing_policy
        cfg_gemini_only = SimpleNamespace(
            _gemini_config=SimpleNamespace(enabled=False, default_routing_policy="gemini_only")
        )
        for provider_arg in ({}, {"provider": "auto"}):
            with self.subTest(case="default_gemini_only", args=provider_arg):
                with self.assertRaises(SessionOpsError) as ctx:
                    _guard_gemini_routing_args(cfg_gemini_only, provider_arg)
                self.assertEqual(ctx.exception.code, "DEPENDENCY_UNAVAILABLE")

        cfg_gemini_first = SimpleNamespace(
            _gemini_config=SimpleNamespace(enabled=False, default_routing_policy="gemini_first")
        )
        for provider_arg in ({}, {"provider": "auto"}):
            with self.subTest(case="default_gemini_first", args=provider_arg):
                with self.assertLogs("so-mcp", level="WARNING") as logs:
                    _guard_gemini_routing_args(cfg_gemini_first, provider_arg)
                self.assertTrue(any("gemini_first" in m for m in logs.output))

        # 2. Direct call with invalid routing_policy raises INVALID_ARGUMENT
        for bad_policy in ("invalid_policy", "", 123):
            with self.subTest(bad_policy=bad_policy):
                with self.assertRaises(SessionOpsError) as ctx:
                    _guard_gemini_routing_args(SimpleNamespace(), {"routing_policy": bad_policy})
                self.assertEqual(ctx.exception.code, "INVALID_ARGUMENT")

        for bad_provider in ("claude", "", 123):
            with self.subTest(bad_provider=bad_provider):
                with self.assertRaises(SessionOpsError) as ctx:
                    _guard_gemini_routing_args(SimpleNamespace(), {"provider": bad_provider})
                self.assertEqual(ctx.exception.code, "INVALID_ARGUMENT")

        # 3. Direct call with empty or whitespace-only explicit prompt raises INVALID_ARGUMENT (no 'ping' fallback)
        service, client = self._make_service(entries=())
        for bad_prompt in ("", "   ", "\t\n"):
            with self.subTest(bad_prompt=bad_prompt):
                with self.assertRaises(SessionOpsError) as ctx:
                    self._invoke_create(service, client, {"prompt": bad_prompt})
                self.assertEqual(ctx.exception.code, "INVALID_ARGUMENT")


if __name__ == "__main__":
    unittest.main()
