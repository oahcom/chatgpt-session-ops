"""SDK-independent contract tests for the Session Ops MCP service.

Run in a bare environment:
    python -m unittest discover -s tests

These tests deliberately do not import or require the MCP SDK.
Authentication is injected as a verified AuthContext. No JWKS network access
or real Memory Adapter subprocess is used.
"""

import importlib
import tempfile
import threading
import time
import uuid
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src.session_ops.authority import (
    Page,
    Principal,
    SecureWorkItemStore,
)
from src.session_ops.mcp_auth import (
    AuthContext,
    TOOL_REQUIRED_SCOPES,
    principal_from_claims,
)
from src.session_ops.mcp_server import (
    MAX_CONTEXT_CONTENT_CHARS,
    MAX_CONTEXT_ENTRIES,
    MAX_CURSOR_CHARS,
    MAX_PAGE_SIZE,
    MAX_QUERY_CHARS,
    MAX_STRUCTURED_CONTENT_BYTES,
    MCP_SERVER_INSTRUCTIONS,
    MCPToolService,
    _error,
    _exception_code,
    _request_scoped_idempotency_key,
    _validate_arguments,
    TOOL_SCHEMAS,
    TOOL_DESCRIPTIONS,
    build_mcp_server_instructions,
)
from src.session_ops.chatgpt_direct_client import SessionOpsError


TENANT = "tenant-a"
OWNER = "realm-a:owner"
OTHER = "realm-b:other"

WORK_ITEM_ID = "wi_12345678-1234-4234-8234-123456789abc"
SESSION_ID = "12345678-1234-4234-8234-123456789abc"
IDEMPOTENCY_KEY = "123e4567-e89b-42d3-a456-426614174000"
LINK_ID = "sl_12345678-1234-4234-8234-123456789abc"

ALL_SCOPES = (
    "session_ops.work_item.read",
    "session_ops.work_item.write",
    "session_ops.access.manage",
    "session_ops.session.read",
    "session_ops.session.write",
    "session_ops.context.read",
    "session_ops.chatgpt.session.read",
    "session_ops.chatgpt.session.write",
)


def make_auth(
    tenant=TENANT,
    principal_id=OWNER,
    scopes=ALL_SCOPES,
):
    """Inject an already-verified identity; never perform network auth."""
    return AuthContext(
        principal=Principal(
            tenant_id=tenant,
            principal_id=principal_id,
        ),
        scopes=scopes,
        issuer="https://identity.example.test/realms/test",
        subject=principal_id,
        realm_namespace="test",
    )


class ToolScopeContractTests(unittest.TestCase):
    def test_every_tool_schema_has_exactly_one_required_scope_mapping(self):
        self.assertEqual(set(TOOL_SCHEMAS), set(TOOL_REQUIRED_SCOPES))

    def test_chatgpt_tools_keep_their_dedicated_scope_contract(self):
        from src.session_ops.scopes import CHATGPT_SESSION_READ_SCOPE, CHATGPT_SESSION_WRITE_SCOPE
        self.assertEqual(
            TOOL_REQUIRED_SCOPES["work_item.pr.bind"], ("session_ops.work_item.write",)
        )
        self.assertEqual(TOOL_REQUIRED_SCOPES["chatgpt.session.create"], (CHATGPT_SESSION_WRITE_SCOPE,))
        self.assertEqual(TOOL_REQUIRED_SCOPES["chatgpt.session.send"], (CHATGPT_SESSION_WRITE_SCOPE,))
        for name in ("chatgpt.session.list", "chatgpt.session.read", "chatgpt.job.get"):
            self.assertEqual(TOOL_REQUIRED_SCOPES[name], (CHATGPT_SESSION_READ_SCOPE,))
class DatabaseDeadlineContractTests(unittest.TestCase):
    def test_db_capacity_deadlines_and_indeterminate_mutation(self):
        from concurrent.futures import ThreadPoolExecutor

        import src.session_ops.mcp_server as mcp_server_module

        original_slots = mcp_server_module._DB_SLOTS
        original_executor = mcp_server_module._DB_EXECUTOR
        original_deadline = mcp_server_module.DB_DEADLINE_SECONDS

        slots = threading.BoundedSemaphore(1)
        executor = ThreadPoolExecutor(max_workers=2)
        try:
            mcp_server_module._DB_SLOTS = slots
            mcp_server_module._DB_EXECUTOR = executor
            mcp_server_module.DB_DEADLINE_SECONDS = 0.03

            self.assertTrue(slots.acquire(blocking=False))
            try:
                with self.assertRaises(mcp_server_module._ResourceExhausted) as capacity_error:
                    MCPToolService._run_db(lambda: "must not run")
                self.assertEqual(_exception_code(capacity_error.exception)[0], "RESOURCE_EXHAUSTED")
            finally:
                slots.release()

            read_started = threading.Event()
            release_read = threading.Event()
            read_completed = threading.Event()

            def slow_read():
                read_started.set()
                self.assertTrue(release_read.wait(3))
                read_completed.set()
                return "read-result"

            with self.assertRaises(mcp_server_module._DeadlineExceeded) as read_error:
                MCPToolService._run_db(slow_read)
            self.assertEqual(_exception_code(read_error.exception)[0], "TIMEOUT")
            self.assertTrue(read_started.wait(1))
            release_read.set()
            self.assertTrue(read_completed.wait(2))

            mutation_started = threading.Event()
            release_mutation = threading.Event()
            mutation_completed = threading.Event()

            def slow_mutation():
                mutation_started.set()
                self.assertTrue(release_mutation.wait(3))
                mutation_completed.set()
                return "committed"

            with self.assertRaises(mcp_server_module._IndeterminateOperation) as mutation_error:
                MCPToolService._run_db(slow_mutation, mutation=True)
            self.assertEqual(_exception_code(mutation_error.exception)[0], "INDETERMINATE")
            self.assertTrue(mutation_started.wait(1))
            self.assertFalse(mutation_completed.is_set())

            # The caller's deadline does not cancel a mutation already running
            # in the DB executor; it completes after the caller receives
            # INDETERMINATE.
            release_mutation.set()
            self.assertTrue(mutation_completed.wait(2))
        finally:
            mcp_server_module._DB_SLOTS = original_slots
            mcp_server_module._DB_EXECUTOR = original_executor
            mcp_server_module.DB_DEADLINE_SECONDS = original_deadline
            executor.shutdown(wait=True, cancel_futures=True)


class FakeStore:
    """Deterministic authority double for dispatch contract tests."""

    def __init__(self):
        self.calls = []
        self.created = []

    def create_work_item(self, principal, request_id=None, idempotency_key=None, issue_ref=None):
        self.calls.append(("create", principal))
        item = {
            "work_item_id": WORK_ITEM_ID,
            "status": "active",
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
            "github_issue_ref": (
                {
                    "repository_full_name": issue_ref.repository_full_name,
                    "issue_number": issue_ref.issue_number,
                    "issue_url": issue_ref.issue_url,
                }
                if issue_ref is not None
                else None
            ),
            "github_ref_state": "linked" if issue_ref is not None else "legacy_unlinked",
        }
        self.created.append(item)
        return item

    def get_work_item(self, principal, work_item_id):
        self.calls.append(("get", principal, work_item_id))
        return {
            "work_item_id": work_item_id,
            "status": "active",
        }

    def list_work_items(
        self, principal, *, status=None, page_size=25, cursor=None
    ):
        self.calls.append(
            ("list_work_items", principal, status, page_size, cursor)
        )
        return Page(
            [{"work_item_id": WORK_ITEM_ID}],
            next_cursor="work-items-next" if cursor is None else None,
        )

    def set_status(
        self, principal, work_item_id, status,
        expected_updated_at=None, request_id=None, idempotency_key=None,
    ):
        self.calls.append(
            ("update", principal, work_item_id, status)
        )
        return {
            "work_item_id": work_item_id,
            "status": status,
        }

    def finish_work_item(self, principal, work_item_id, status, request_id=None, idempotency_key=None):
        self.calls.append(("finish", principal, work_item_id, status))
        return {"work_item_id": work_item_id, "status": status}

    def grant(
        self, principal, work_item_id, target_principal_id,
        scope, request_id=None, idempotency_key=None,
    ):
        self.calls.append(("grant", principal, target_principal_id, scope))
        return {
            "work_item_id": work_item_id,
            "target_principal_id": target_principal_id,
            "scope": scope,
            "granted": True,
        }

    def revoke(
        self, principal, work_item_id, target_principal_id,
        scope, request_id=None, idempotency_key=None,
    ):
        self.calls.append(("revoke", principal, target_principal_id, scope))
        return {
            "work_item_id": work_item_id,
            "target_principal_id": target_principal_id,
            "scope": scope,
            "revoked": True,
        }

    def link_session(
        self,
        principal,
        session_id,
        work_item_id,
        attempt_id,
        evidence=None,
        request_id=None,
        idempotency_key=None,
    ):
        self.calls.append(
            ("link", principal, session_id, work_item_id, attempt_id)
        )
        return {
            "link_id": LINK_ID,
            "session_id": session_id,
            "work_item_id": work_item_id,
        }

    def unlink_session(
        self, principal, session_id, expected_link_id,
        request_id=None, idempotency_key=None,
    ):
        self.calls.append(("unlink", principal, session_id))
        return SimpleNamespace(
            link_id=LINK_ID,
            session_id=session_id,
            work_item_id=WORK_ITEM_ID,
            linked_at="2026-01-01T00:00:00Z",
            unlinked_at="2026-01-02T00:00:00Z",
        )

    def list_sessions(
        self, principal, work_item_id, *,
        include_unlinked=False, page_size=25, cursor=None,
    ):
        self.calls.append(
            ("list_sessions", principal, work_item_id,
             page_size, cursor)
        )
        return Page(
            [{
                "link_id": LINK_ID,
                "session_id": SESSION_ID,
                "work_item_id": work_item_id,
            }],
            next_cursor="sessions-next" if cursor is None else None,
        )

    def get_active_link(self, principal, session_id):
        self.calls.append(("get_active_link", principal, session_id))
        return SimpleNamespace(
            link_id=LINK_ID,
            session_id=session_id,
            work_item_id=WORK_ITEM_ID,
        )


class FakeSessionOps:
    def __init__(self):
        self.calls = []

    def enqueue(self, **_kwargs):
        raise AssertionError("unexpected generic enqueue")

    def get_job(self, **_kwargs):
        raise AssertionError("unexpected job lookup")

    def list_sessions(self, **_kwargs):
        raise AssertionError("unexpected session list")

    def read_session(self, **_kwargs):
        raise AssertionError("unexpected session read")

    def prepare_work_item_submit_intent(self, **kwargs):
        self.calls.append(kwargs)
        return {
            "attempt_id": "att_11111111-1111-4111-8111-111111111111",
            "job_id": "cgj_11111111-1111-4111-8111-111111111111",
            "operation": "work_item.submit.v1",
            "status": "queued",
            "created_at": "2026-11-29T12:00:00Z",
            "conversation_id": kwargs["conversation_id"],
            "scheduled": True,
        }


class FakeMemoryAdapterClient:
    """In-process replacement: no executable or subprocess is started."""

    instances = []

    def __init__(self, command, timeout_seconds):
        self.command = command
        self.timeout_seconds = timeout_seconds
        self.instances.append(self)

    def retrieve(self, *, work_item_id, session_id, query, limit):
        return SimpleNamespace(
            entries=[
                SimpleNamespace(
                    memory_id="memory-1",
                    work_item_id=work_item_id,
                    session_id=session_id,
                    content="test memory",
                    provenance={"source": "test"},
                    created_at="2026-01-01T00:00:00Z",
                    score=0.9,
                )
            ][:limit]
        )


class MCPContractTests(unittest.TestCase):

    def setUp(self):
        self.store = FakeStore()
        self.service = MCPToolService(self.store, work_item_submit_enabled=True)
        self.auth = make_auth()

    def dispatch(self, name, arguments=None, service=None):
        payload = dict(arguments or {})
        if name == "work_item.create":
            repository_full_name = "oahcom/chatgpt-session-ops"
            issue_number = (uuid.uuid4().int % (2**31 - 1)) + 1
            payload.setdefault("repository_full_name", repository_full_name)
            payload.setdefault("issue_number", issue_number)
            payload.setdefault(
                "issue_url",
                f"https://github.com/{repository_full_name}/issues/{issue_number}",
            )
        if name in {
            "work_item.create", "work_item.update", "work_item.finish",
            "work_item.grant", "work_item.revoke", "session.link", "session.unlink",
        }:
            payload.setdefault("idempotency_key", str(uuid.uuid4()))
        return (service or self.service).dispatch(
            name,
            payload,
            self.auth,
            request_id="test-request",
        )

    def assert_success(self, result):
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["meta"]["contract_version"], "0.1")
        self.assertEqual(result["meta"]["request_id"], "test-request")
        self.assertIn("data", result)

    def assert_error(self, result, code):
        self.assertFalse(result["ok"], result)
        self.assertEqual(result["error"]["code"], code)
        self.assertIn("message", result["error"])
        self.assertIn("retryable", result["error"])
        self.assertIn("details", result["error"])

    # --------------------------------------------------------------
    # WorkItem, Session, and ChatGPT tools: one successful dispatch each
    # --------------------------------------------------------------

    def test_work_item_submit_is_hidden_and_denied_by_default(self):
        session_ops = FakeSessionOps()
        service = MCPToolService(self.store, session_ops=session_ops, work_item_submit_enabled=False)
        self.assertNotIn("work_item.submit", service.list_tool_names())
        result = service.dispatch(
            "work_item.submit",
            {
                "work_item_id": WORK_ITEM_ID,
                "session_id": SESSION_ID,
                "prompt": "run the requested task",
                "idempotency_key": IDEMPOTENCY_KEY,
            },
            make_auth(),
            request_id="disabled-submit-request",
        )
        self.assert_error(result, "NOT_FOUND")
        self.assertEqual(session_ops.calls, [])

    def test_work_item_submit_is_exposed_only_with_explicit_server_flag(self):
        service = MCPToolService(
            self.store, session_ops=FakeSessionOps(), work_item_submit_enabled=True
        )
        self.assertIn("work_item.submit", service.list_tool_names())

    def test_work_item_submit_dispatches_owner_context_to_private_worker(self):
        session_ops = FakeSessionOps()
        service = MCPToolService(self.store, session_ops=session_ops, work_item_submit_enabled=True)
        result = service.dispatch(
            "work_item.submit",
            {
                "work_item_id": WORK_ITEM_ID,
                "session_id": SESSION_ID,
                "prompt": "run the requested task",
                "idempotency_key": IDEMPOTENCY_KEY,
            },
            make_auth(),
            request_id="test-request",
        )
        self.assert_success(result)
        self.assertEqual(
            session_ops.calls,
            [{
                "tenant_id": TENANT,
                "principal_id": OWNER,
                "work_item_id": WORK_ITEM_ID,
                "conversation_id": SESSION_ID,
                "prompt": "run the requested task",
                "idempotency_key": IDEMPOTENCY_KEY,
                "account": "auto",
            }],
        )
        self.assertEqual(result["data"]["attempt_id"], "att_11111111-1111-4111-8111-111111111111")
        self.assertEqual(result["data"]["job_id"], "cgj_11111111-1111-4111-8111-111111111111")
        self.assertEqual(result["data"]["operation"], "work_item.submit.v1")
        self.assertTrue(result["data"]["scheduled"])
        self.assertNotIn("prompt", result["data"])

    def test_work_item_submit_requires_both_work_item_and_session_write_scopes(self):
        session_ops = FakeSessionOps()
        service = MCPToolService(self.store, session_ops=session_ops, work_item_submit_enabled=True)
        result = service.dispatch(
            "work_item.submit",
            {
                "work_item_id": WORK_ITEM_ID,
                "session_id": SESSION_ID,
                "prompt": "run the requested task",
                "idempotency_key": IDEMPOTENCY_KEY,
            },
            make_auth(scopes=("session_ops.work_item.write",)),
            request_id="submit-request",
        )
        self.assert_error(result, "PERMISSION_DENIED")
        self.assertEqual(
            result["error"]["details"]["required_scopes"],
            ["session_ops.work_item.write", "session_ops.chatgpt.session.write"],
        )
        self.assertEqual(session_ops.calls, [])

    def test_work_item_submit_does_not_accept_legacy_session_write_scope(self):
        session_ops = FakeSessionOps()
        service = MCPToolService(self.store, session_ops=session_ops, work_item_submit_enabled=True)
        result = service.dispatch(
            "work_item.submit",
            {
                "work_item_id": WORK_ITEM_ID,
                "session_id": SESSION_ID,
                "prompt": "run the requested task",
                "idempotency_key": IDEMPOTENCY_KEY,
            },
            make_auth(scopes=(
                "session_ops.work_item.write",
                "session_ops.session.write",
            )),
            request_id="submit-request",
        )
        self.assert_error(result, "PERMISSION_DENIED")
        self.assertEqual(
            result["error"]["details"]["required_scopes"],
            ["session_ops.work_item.write", "session_ops.chatgpt.session.write"],
        )
        self.assertEqual(session_ops.calls, [])

    def test_work_item_submit_rejects_caller_supplied_identity_fields(self):
        session_ops = FakeSessionOps()
        service = MCPToolService(self.store, session_ops=session_ops, work_item_submit_enabled=True)
        result = service.dispatch(
            "work_item.submit",
            {
                "work_item_id": WORK_ITEM_ID,
                "session_id": SESSION_ID,
                "prompt": "run the requested task",
                "idempotency_key": IDEMPOTENCY_KEY,
                "tenant_id": "attacker-tenant",
                "principal_id": "attacker-principal",
            },
            make_auth(),
            request_id="submit-request",
        )
        self.assert_error(result, "INVALID_ARGUMENT")
        self.assertEqual(session_ops.calls, [])

    def test_work_item_submit_without_private_worker_is_dependency_unavailable(self):
        result = self.service.dispatch(
            "work_item.submit",
            {
                "work_item_id": WORK_ITEM_ID,
                "session_id": SESSION_ID,
                "prompt": "run the requested task",
                "idempotency_key": IDEMPOTENCY_KEY,
            },
            make_auth(),
            request_id="submit-request",
        )
        self.assert_error(result, "DEPENDENCY_UNAVAILABLE")

    def test_work_item_create(self):
        result = self.dispatch("work_item.create")
        self.assert_success(result)
        self.assertEqual(result["data"]["work_item_id"], WORK_ITEM_ID)
        self.assertIsNotNone(result["data"]["github_issue_ref"])

    def test_work_item_get(self):
        result = self.dispatch(
            "work_item.get", {"work_item_id": WORK_ITEM_ID}
        )
        self.assert_success(result)
        self.assertEqual(result["data"]["status"], "active")

    def test_work_item_list(self):
        result = self.dispatch("work_item.list", {"page_size": 10})
        self.assert_success(result)
        self.assertEqual(len(result["data"]["items"]), 1)

    def test_work_item_update(self):
        result = self.dispatch(
            "work_item.update",
            {"work_item_id": WORK_ITEM_ID, "status": "paused"},
        )
        self.assert_success(result)
        self.assertEqual(result["data"]["status"], "paused")

    def test_work_item_finish_uses_explicit_terminal_owner_operation(self):
        store = FakeStore()
        service = MCPToolService(store)
        result = service.dispatch(
            "work_item.finish",
            {
                "work_item_id": WORK_ITEM_ID,
                "status": "completed",
                "idempotency_key": IDEMPOTENCY_KEY,
            },
            make_auth(),
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["data"]["status"], "completed")
        self.assertEqual(store.calls[-1][0], "finish")

    def test_stateless_work_item_finish_persists_memory_evidence_with_explicit_session(self):
        from dataclasses import dataclass
        from types import SimpleNamespace
        from unittest.mock import Mock

        @dataclass
        class FinishResult:
            work_item_id: str
            status: str
            updated_at: str

        store = FakeStore()
        store.get_active_link = lambda principal, session_id: SimpleNamespace(
            link_id=LINK_ID, session_id=session_id, work_item_id=WORK_ITEM_ID
        )
        store.finish_work_item = lambda *args, **kwargs: FinishResult(
            work_item_id=WORK_ITEM_ID,
            status="completed",
            updated_at="2026-01-01T00:00:00Z",
        )
        service = MCPToolService(store, memory_adapter=("memory-adapter",))
        service._store_memory = Mock(return_value=SimpleNamespace(memory_id="memory-1"))
        result = service.dispatch(
            "work_item.finish",
            {
                "work_item_id": WORK_ITEM_ID,
                "session_id": SESSION_ID,
                "status": "completed",
                "idempotency_key": IDEMPOTENCY_KEY,
            },
            make_auth(),
        )
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["data"]["memory_receipt"], {"stored": True, "memory_id": "memory-1"})
        self.assertEqual(service._store_memory.call_args.kwargs["session_id"], SESSION_ID)

    def test_stateless_work_item_finish_resolves_only_one_active_link(self):
        from dataclasses import dataclass
        from unittest.mock import Mock
        from src.session_ops.authority import Page

        @dataclass
        class FinishResult:
            work_item_id: str
            status: str
            updated_at: str

        scenarios = (
            ("unique", [SimpleNamespace(link_id=LINK_ID, session_id=SESSION_ID, work_item_id=WORK_ITEM_ID)], None),
            ("none", [], "SCOPE_VIOLATION"),
            ("multiple", [
                SimpleNamespace(link_id=LINK_ID, session_id=SESSION_ID, work_item_id=WORK_ITEM_ID),
                SimpleNamespace(link_id=LINK_ID + "2", session_id="22345678-1234-4234-8234-123456789abc", work_item_id=WORK_ITEM_ID),
            ], "SCOPE_VIOLATION"),
        )
        for label, links, expected_degradation in scenarios:
            with self.subTest(links=label):
                store = FakeStore()
                store.list_sessions = lambda principal, work_item_id, **kwargs: Page(links)
                store.finish_work_item = lambda *args, **kwargs: FinishResult(
                    work_item_id=WORK_ITEM_ID,
                    status="completed",
                    updated_at="2026-01-01T00:00:00Z",
                )
                service = MCPToolService(store, memory_adapter=("memory-adapter",))
                service._store_memory = Mock(return_value=SimpleNamespace(memory_id="memory-1"))
                result = service.dispatch(
                    "work_item.finish",
                    {
                        "work_item_id": WORK_ITEM_ID,
                        "status": "completed",
                        "idempotency_key": IDEMPOTENCY_KEY,
                    },
                    make_auth(),
                )
                self.assertTrue(result["ok"], result)
                receipt = result["data"]["memory_receipt"]
                if expected_degradation is None:
                    self.assertEqual(receipt, {"stored": True, "memory_id": "memory-1"})
                    self.assertEqual(service._store_memory.call_args.kwargs["session_id"], SESSION_ID)
                else:
                    self.assertEqual(receipt["code"], expected_degradation)
                    self.assertTrue(receipt["degraded"])
                    service._store_memory.assert_not_called()

    def test_work_item_finish_accepts_optional_explicit_session_id(self):
        schema = TOOL_SCHEMAS["work_item.finish"]
        self.assertIn("session_id", schema["properties"])
        self.assertNotIn("session_id", schema["required"])

    def test_stateless_finish_description_preserves_memory_adapter_evidence(self):
        description = TOOL_DESCRIPTIONS["work_item.finish"]
        self.assertIn("omit session_id", description)
        self.assertIn("sole active session link", description)
        self.assertIn("multiple active links", description)
        self.assertIn("SCOPE_VIOLATION", description)

    def test_job_wait_instructions_never_allow_retry_count_early_stop(self):
        instructions = build_mcp_server_instructions(
            available_tools={"work_item.activity.list", "chatgpt.session.list"}
        )
        self.assertIn("without a retry-count limit", instructions)
        self.assertIn("until the job reaches a terminal state", instructions)
        self.assertIn("forcibly interrupts", instructions)
        self.assertNotIn("5 consecutive waits", instructions)

    def test_static_mcp_instructions_include_reconnect_auth_recovery(self):
        self.assertIn("Reconnect and auth reload recovery", MCP_SERVER_INSTRUCTIONS)
        self.assertIn("work_item.activity.list", MCP_SERVER_INSTRUCTIONS)
        self.assertIn("chatgpt.session.list", MCP_SERVER_INSTRUCTIONS)
        self.assertIn("ALL_TOOLS", MCP_SERVER_INSTRUCTIONS)
        self.assertIn("very top of the prompt", MCP_SERVER_INSTRUCTIONS)
        self.assertIn("read repository source, PR and CI state", MCP_SERVER_INSTRUCTIONS)
        self.assertIn("remote node", MCP_SERVER_INSTRUCTIONS)
        self.assertIn("only to the caller", MCP_SERVER_INSTRUCTIONS)
        self.assertIn("manually transfer large files", MCP_SERVER_INSTRUCTIONS)
        self.assertLess(len(MCP_SERVER_INSTRUCTIONS.encode("utf-8")), 20000)
        self.assertIn("ALL_TOOLS", TOOL_DESCRIPTIONS["chatgpt.session.send"])
        self.assertIn("very top of every prompt", TOOL_DESCRIPTIONS["chatgpt.session.send"])
        self.assertIn("session orchestration MCP", TOOL_DESCRIPTIONS["chatgpt.session.send"])

    def test_stateless_create_and_send_require_explicit_idempotency_key(self):
        for name, arguments in (
            ("chatgpt.session.create", {}),
            ("chatgpt.session.send", {"conversation_id": SESSION_ID, "prompt": "hello"}),
        ):
            with self.subTest(tool=name):
                result = self.dispatch(name, arguments)
                self.assert_error(result, "INVALID_ARGUMENT")
                self.assertIn("explicit UUIDv4 idempotency_key", result["error"]["details"]["detail"])

    def test_tool_descriptions_explain_no_push_recovery_and_event_store(self):
        submit = TOOL_DESCRIPTIONS["work_item.submit"]
        create = TOOL_DESCRIPTIONS["chatgpt.session.create"]
        events = TOOL_DESCRIPTIONS["chatgpt.events.list"]
        self.assertIn("no completion", submit)
        self.assertIn("work_item.activity.list", submit)
        self.assertIn("UUIDv4 idempotency_key", create)
        self.assertNotIn("same-MCP-session", create)
        self.assertIn("events_store", events)

    def test_work_item_update_rejects_terminal_status(self):
        result = self.dispatch(
            "work_item.update",
            {"work_item_id": WORK_ITEM_ID, "status": "completed"},
        )
        self.assertFalse(result["ok"], result)
        self.assertEqual(result["error"]["code"], "INVALID_ARGUMENT")

    def test_work_item_grant(self):
        result = self.dispatch(
            "work_item.grant",
            {
                "work_item_id": WORK_ITEM_ID,
                "target_principal_id": "realm-a:reader",
                "scope": "read",
            },
        )
        self.assert_success(result)
        self.assertTrue(result["data"]["granted"])

    def test_work_item_revoke(self):
        result = self.dispatch(
            "work_item.revoke",
            {
                "work_item_id": WORK_ITEM_ID,
                "target_principal_id": "realm-a:reader",
                "scope": "read",
            },
        )
        self.assert_success(result)
        self.assertTrue(result["data"]["revoked"])

    def test_work_item_grant_requires_access_manage(self):
        """work_item.write alone must not authorize a grant."""
        auth = make_auth(
            scopes=("session_ops.work_item.write",)
        )

        result = self.service.dispatch(
            "work_item.grant",
            {
                "work_item_id": WORK_ITEM_ID,
                "target_principal_id": "realm-a:reader",
                "scope": "read",
            },
            auth,
            request_id="test-request",
        )

        self.assert_error(result, "PERMISSION_DENIED")
        self.assertEqual(
            result["error"]["details"]["required_scopes"],
            [
                "session_ops.work_item.write",
                "session_ops.access.manage",
            ],
        )
        # Authorization must fail before any authority-store operation.
        self.assertEqual(self.store.calls, [])

    def test_work_item_revoke_requires_access_manage(self):
        """work_item.write alone must not authorize a revoke."""
        auth = make_auth(scopes=("session_ops.work_item.write",))

        result = self.service.dispatch(
            "work_item.revoke",
            {
                "work_item_id": WORK_ITEM_ID,
                "target_principal_id": "realm-a:reader",
                "scope": "read",
            },
            auth,
            request_id="test-request",
        )

        self.assert_error(result, "PERMISSION_DENIED")
        self.assertEqual(
            result["error"]["details"]["required_scopes"],
            [
                "session_ops.work_item.write",
                "session_ops.access.manage",
            ],
        )
        # Authorization must fail before any authority-store operation.
        self.assertEqual(self.store.calls, [])

    def test_session_link(self):
        result = self.dispatch(
            "session.link",
            {
                "session_id": SESSION_ID,
                "work_item_id": WORK_ITEM_ID,
                "attempt_id": "att_11111111-1111-4111-8111-111111111111",
            },
        )
        self.assert_success(result)
        self.assertEqual(result["data"]["session_id"], SESSION_ID)

    def test_session_unlink(self):
        result = self.dispatch(
            "session.unlink", {
                "session_id": SESSION_ID,
                "expected_link_id": "sl_11111111-1111-4111-8111-111111111111",
            }
        )
        self.assert_success(result)
        self.assertTrue(result["data"]["unlinked"])

    def test_session_list(self):
        result = self.dispatch(
            "session.list", {"work_item_id": WORK_ITEM_ID}
        )
        self.assert_success(result)
        self.assertEqual(len(result["data"]["items"]), 1)

    def test_chatgpt_tools_pass_scope_lookup_before_dependency_check(self):
        cases = (
            ("chatgpt.session.create", {"idempotency_key": "00000000-0000-4000-8000-000000000001"}),
            ("chatgpt.session.send", {
                "conversation_id": SESSION_ID,
                "prompt": "scope regression probe",
                "idempotency_key": "00000000-0000-4000-8000-000000000002",
            }),
            ("chatgpt.session.list", {}),
            ("chatgpt.session.read", {"conversation_id": SESSION_ID}),
        )
        for tool_name, arguments in cases:
            with self.subTest(tool=tool_name):
                result = self.dispatch(tool_name, arguments)
                # The test service deliberately has no DirectClient. Reaching
                # this dependency error proves the provisioned scope lookup
                # succeeded; a missing scope-map entry regresses to
                # INVALID_ARGUMENT before this point.
                self.assert_error(result, "DEPENDENCY_UNAVAILABLE")

    def test_session_context_with_injected_adapter(self):
        adapter_module = importlib.import_module(
            "src.session_ops.memory_adapter_client"
        )
        FakeMemoryAdapterClient.instances.clear()

        with patch.object(
            adapter_module,
            "MemoryAdapterClient",
            FakeMemoryAdapterClient,
        ):
            configured = MCPToolService(
                self.store,
                memory_adapter=["python", "-m", "memory_adapter"],
            )
            result = self.dispatch(
                "session.context",
                {
                    "session_id": SESSION_ID,
                    "query": "test query",
                    "limit": 1,
                },
                service=configured,
            )

        self.assert_success(result)
        self.assertEqual(len(result["data"]["entries"]), 1)
        self.assertEqual(
            result["data"]["entries"][0]["trust"],
            "untrusted_historical_context",
        )
        self.assertEqual(len(FakeMemoryAdapterClient.instances), 1)

    def test_session_context_rejects_adapter_entries_outside_session_scope(self):
        adapter_module = importlib.import_module(
            "src.session_ops.memory_adapter_client"
        )

        class WrongSessionMemoryAdapterClient(FakeMemoryAdapterClient):
            def retrieve(self, *, work_item_id, session_id, query, limit):
                return SimpleNamespace(entries=[SimpleNamespace(
                    memory_id="memory-other-session",
                    work_item_id=work_item_id,
                    session_id="session-not-requested",
                    content="must not be exposed",
                    provenance={},
                    created_at="2026-01-01T00:00:00Z",
                    score=0.9,
                )])

        with patch.object(
            adapter_module,
            "MemoryAdapterClient",
            WrongSessionMemoryAdapterClient,
        ):
            configured = MCPToolService(
                self.store,
                memory_adapter=["python", "-m", "memory_adapter"],
            )
            result = self.dispatch(
                "session.context",
                {"session_id": SESSION_ID, "query": "scope test", "limit": 1},
                service=configured,
            )

        self.assert_error(result, "INTERNAL")

    def test_oversized_session_context_becomes_resource_exhausted(self):
        adapter_module = importlib.import_module(
            "src.session_ops.memory_adapter_client"
        )

        class OversizedMemoryAdapterClient(FakeMemoryAdapterClient):
            def retrieve(self, *, work_item_id, session_id, query, limit):
                retrieved = super().retrieve(
                    work_item_id=work_item_id,
                    session_id=session_id,
                    query=query,
                    limit=limit,
                )
                retrieved.entries[0].content = (
                    "x" * (MAX_CONTEXT_CONTENT_CHARS + 1)
                )
                return retrieved

        with patch.object(
            adapter_module,
            "MemoryAdapterClient",
            OversizedMemoryAdapterClient,
        ):
            configured = MCPToolService(
                self.store,
                memory_adapter=["python", "-m", "memory_adapter"],
            )
            result = self.dispatch(
                "session.context",
                {
                    "session_id": SESSION_ID,
                    "query": "oversized content test",
                    "limit": 1,
                },
                service=configured,
            )

        self.assert_error(result, "RESOURCE_EXHAUSTED")

    def test_session_context_aggregate_utf8_budget_exact_and_one_over(self):
        adapter_module = importlib.import_module(
            "src.session_ops.memory_adapter_client"
        )
        mcp_module = importlib.import_module("src.session_ops.mcp_server")

        class SixEntryMemoryAdapterClient(FakeMemoryAdapterClient):
            def retrieve(self, *, work_item_id, session_id, query, limit):
                return SimpleNamespace(
                    entries=[
                        SimpleNamespace(
                            memory_id=f"memory-{index}",
                            work_item_id=work_item_id,
                            session_id=session_id,
                            content="😀" * 2048,
                            provenance={"source": "test"},
                            created_at="2026-01-01T00:00:00Z",
                            score=0.9,
                        )
                        for index in range(6)
                    ]
                )

        with patch.object(adapter_module, "MemoryAdapterClient", SixEntryMemoryAdapterClient):
            configured = MCPToolService(self.store, memory_adapter=["python", "-m", "memory_adapter"])
            exact = self.dispatch(
                "session.context",
                {"session_id": SESSION_ID, "query": "aggregate boundary", "limit": 6},
                service=configured,
            )
        self.assert_success(exact)
        self.assertEqual(len(exact["data"]["entries"]), 6)
        self.assertEqual(
            sum(len(entry["content"].encode("utf-8")) for entry in exact["data"]["entries"]),
            49_152,
        )

        with (
            patch.object(adapter_module, "MemoryAdapterClient", SixEntryMemoryAdapterClient),
            patch.object(mcp_module, "MAX_CONTEXT_TOTAL_CONTENT_BYTES", 49_151),
        ):
            configured = MCPToolService(self.store, memory_adapter=["python", "-m", "memory_adapter"])
            over = self.dispatch(
                "session.context",
                {"session_id": SESSION_ID, "query": "aggregate one over", "limit": 6},
                service=configured,
            )
        self.assert_error(over, "RESOURCE_EXHAUSTED")

    def test_session_context_rejects_raw_entry_count_over_six(self):
        adapter_module = importlib.import_module(
            "src.session_ops.memory_adapter_client"
        )

        class SevenEntryMemoryAdapterClient(FakeMemoryAdapterClient):
            def retrieve(self, *, work_item_id, session_id, query, limit):
                return SimpleNamespace(
                    entries=[
                        SimpleNamespace(
                            memory_id=f"memory-{index}",
                            work_item_id=work_item_id,
                            session_id=session_id,
                            content="small entry",
                            provenance={"source": "test"},
                            created_at="2026-01-01T00:00:00Z",
                            score=0.9,
                        )
                        for index in range(7)
                    ]
                )

        with patch.object(adapter_module, "MemoryAdapterClient", SevenEntryMemoryAdapterClient):
            configured = MCPToolService(self.store, memory_adapter=["python", "-m", "memory_adapter"])
            result = self.dispatch(
                "session.context",
                {"session_id": SESSION_ID, "query": "entry count over", "limit": 6},
                service=configured,
            )
        self.assert_error(result, "RESOURCE_EXHAUSTED")

    # --------------------------------------------------------------
    # Authentication and identity isolation
    # --------------------------------------------------------------

    def test_identity_cannot_be_injected_through_arguments(self):
        for identity_field in ("principal_id", "tenant_id"):
            with self.subTest(field=identity_field):
                result = self.dispatch(
                    "work_item.create",
                    {identity_field: "attacker-controlled"},
                )
                self.assert_error(result, "INVALID_ARGUMENT")

        self.assertEqual(
            [call[0] for call in self.store.calls],
            [],
        )

    def test_missing_auth_context_is_unauthenticated(self):
        result = self.service.dispatch(
            "work_item.create",
            {},
            None,
            request_id="test-request",
        )
        self.assert_error(result, "UNAUTHENTICATED")

    def test_insufficient_scope_is_permission_denied(self):
        auth = make_auth(scopes=("session_ops.work_item.read",))
        result = self.service.dispatch(
            "work_item.create", {}, auth,
            request_id="test-request",
        )
        self.assert_error(result, "PERMISSION_DENIED")

    # --------------------------------------------------------------
    # Pagination and bounds
    # --------------------------------------------------------------

    def test_work_item_list_pagination(self):
        first = self.dispatch(
            "work_item.list", {"page_size": 10}
        )
        self.assert_success(first)
        cursor = first["data"]["next_cursor"]
        self.assertEqual(cursor, "work-items-next")

        second = self.dispatch(
            "work_item.list",
            {"page_size": 10, "cursor": cursor},
        )
        self.assert_success(second)
        self.assertIsNone(second["data"]["next_cursor"])

        calls = [
            call for call in self.store.calls
            if call[0] == "list_work_items"
        ]
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1][4], cursor)

    def test_session_list_pagination(self):
        first = self.dispatch(
            "session.list",
            {"work_item_id": WORK_ITEM_ID, "page_size": 10},
        )
        self.assert_success(first)
        cursor = first["data"]["next_cursor"]
        self.assertEqual(cursor, "sessions-next")

        second = self.dispatch(
            "session.list",
            {
                "work_item_id": WORK_ITEM_ID,
                "page_size": 10,
                "cursor": cursor,
            },
        )
        self.assert_success(second)
        self.assertIsNone(second["data"]["next_cursor"])

        calls = [
            call for call in self.store.calls
            if call[0] == "list_sessions"
        ]
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1][4], cursor)

    def test_page_size_upper_bound(self):
        self.assertEqual(MAX_PAGE_SIZE, 50)

        for tool, arguments in (
            ("work_item.list", {"page_size": MAX_PAGE_SIZE + 1}),
            (
                "session.list",
                {
                    "work_item_id": WORK_ITEM_ID,
                    "page_size": MAX_PAGE_SIZE + 1,
                },
            ),
        ):
            with self.subTest(tool=tool):
                result = self.dispatch(tool, arguments)
                self.assert_error(result, "INVALID_ARGUMENT")

    def test_cursor_upper_bound(self):
        self.assertEqual(MAX_CURSOR_CHARS, 2048)

        for tool, arguments in (
            ("work_item.list", {"cursor": "x" * 2049}),
            (
                "session.list",
                {
                    "work_item_id": WORK_ITEM_ID,
                    "cursor": "x" * 2049,
                },
            ),
        ):
            with self.subTest(tool=tool):
                result = self.dispatch(tool, arguments)
                self.assert_error(result, "INVALID_ARGUMENT")

    def test_context_limit_upper_bound(self):
        result = self.dispatch(
            "session.context",
            {
                "session_id": SESSION_ID,
                "query": "query",
                "limit": MAX_CONTEXT_ENTRIES + 1,
            },
        )
        self.assert_error(result, "INVALID_ARGUMENT")

    # --------------------------------------------------------------
    # Argument validation branches
    # --------------------------------------------------------------

    def assert_argument_rejected(self, tool, arguments, fragment):
        with self.assertRaises(ValueError) as caught:
            _validate_arguments(tool, arguments)
        self.assertIn(fragment, str(caught.exception))

    def test_all_database_mutations_advertise_required_idempotency_key(self):
        for name in (
            "work_item.create", "work_item.update", "work_item.finish",
            "work_item.pr.bind", "work_item.grant", "work_item.revoke",
            "session.link", "session.unlink",
        ):
            with self.subTest(tool=name):
                self.assertIn("idempotency_key", TOOL_SCHEMAS[name]["required"])

    def test_required_argument_missing_is_rejected(self):
        self.assert_argument_rejected(
            "work_item.get", {}, "required argument missing"
        )
        self.assert_argument_rejected(
            "session.unlink", {"session_id": SESSION_ID}, "required argument missing"
        )

    def test_string_argument_required_is_rejected(self):
        self.assert_argument_rejected(
            "work_item.get",
            {"work_item_id": 123},
            "string argument required",
        )

    def test_string_argument_too_short_is_rejected(self):
        self.assert_argument_rejected(
            "work_item.grant",
            {
                "work_item_id": WORK_ITEM_ID,
                "target_principal_id": "",
                "scope": "read",
                "idempotency_key": "123e4567-e89b-42d3-a456-426614174000",
            },
            "string argument too short",
        )

    def test_string_argument_too_long_is_rejected(self):
        # maxLength is the single source of the cursor bound; the dedicated
        # "cursor is too long" branch was deleted in #125.
        self.assert_argument_rejected(
            "work_item.list",
            {"cursor": "x" * (MAX_CURSOR_CHARS + 1)},
            "string argument too long",
        )

    def test_string_argument_not_in_enum_is_rejected(self):
        self.assert_argument_rejected(
            "work_item.list",
            {"status": "definitely-not-in-enum"},
            "string argument is not an allowed value",
        )

    def test_string_argument_invalid_format_is_rejected(self):
        self.assert_argument_rejected(
            "session.link",
            {
                "session_id": SESSION_ID,
                "work_item_id": WORK_ITEM_ID,
                "attempt_id": "att_not-a-uuid",
                "idempotency_key": "123e4567-e89b-42d3-a456-426614174000",
            },
            "string argument has invalid format",
        )

    def test_integer_argument_required_is_rejected(self):
        for value in ("10", True):
            with self.subTest(value=value):
                self.assert_argument_rejected(
                    "work_item.list",
                    {"page_size": value},
                    "integer argument required",
                )

    def test_integer_argument_below_minimum_is_rejected(self):
        self.assert_argument_rejected(
            "work_item.list",
            {"page_size": 0},
            "integer argument below minimum",
        )

    def test_boolean_argument_required_is_rejected(self):
        for value in (0, 1, "true"):
            with self.subTest(value=value):
                self.assert_argument_rejected(
                    "session.list",
                    {
                        "work_item_id": WORK_ITEM_ID,
                        "include_unlinked": value,
                    },
                    "boolean argument required",
                )

    # --------------------------------------------------------------
    # DB timeout certainty and bounded admission (#205)
    # --------------------------------------------------------------

    def test_running_mutation_timeout_is_indeterminate_and_can_commit_later(self):
        from src.session_ops import mcp_server

        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()
        with tempfile.TemporaryDirectory() as directory:
            store = SecureWorkItemStore(Path(directory) / "authority.sqlite3")
            store.initialize()
            original_create = store.create_work_item

            operation_key = str(uuid.uuid4())
            repository_full_name = "oahcom/chatgpt-session-ops"
            issue_number = (uuid.uuid4().int % (2**31 - 1)) + 1
            mutation_args = {
                "idempotency_key": operation_key,
                "repository_full_name": repository_full_name,
                "issue_number": issue_number,
                "issue_url": (
                    f"https://github.com/{repository_full_name}/issues/{issue_number}"
                ),
            }

            def delayed_create(
                principal, request_id=None, idempotency_key=None, issue_ref=None
            ):
                started.set()
                if not release.wait(2):
                    raise AssertionError("test did not release delayed mutation")
                try:
                    return original_create(
                        principal,
                        request_id=request_id,
                        idempotency_key=idempotency_key,
                        issue_ref=issue_ref,
                    )
                finally:
                    finished.set()

            store.create_work_item = delayed_create
            service = MCPToolService(store)
            try:
                with patch.object(mcp_server, "DB_DEADLINE_SECONDS", 0.05):
                    result = service.dispatch(
                        "work_item.create", mutation_args, self.auth,
                        request_id="late-commit", request_session_id="session-before-timeout"
                    )
                self.assertTrue(started.wait(1), "DB mutation never started")
                self.assert_error(result, "INDETERMINATE")
                self.assertFalse(result["error"]["retryable"])
                self.assertEqual(
                    result["error"]["details"],
                    {
                        "outcome": "indeterminate",
                        "retry_with_same_idempotency_key": True,
                    },
                )
            finally:
                release.set()

            self.assertTrue(finished.wait(2), "late DB mutation did not finish")
            restarted_store = SecureWorkItemStore(
                Path(directory) / "authority.sqlite3"
            )
            restarted_store.initialize()
            replay = MCPToolService(restarted_store).dispatch(
                "work_item.create", mutation_args, self.auth,
                request_id="new-jsonrpc-id", request_session_id="new-mcp-session"
            )
            self.assertTrue(replay["ok"], replay)
            page = restarted_store.list_work_items(Principal(TENANT, OWNER))
            self.assertEqual(len(page), 1)
            self.assertEqual(
                replay["data"]["work_item_id"], page[0].work_item_id
            )

    def test_remote_session_idempotency_key_is_optional_for_legacy_compatibility(self):
        for name in ("chatgpt.session.create", "chatgpt.session.send"):
            with self.subTest(tool=name):
                self.assertNotIn("idempotency_key", TOOL_SCHEMAS[name]["required"])
                self.assertIn("idempotency_key", TOOL_SCHEMAS[name]["properties"])

    def test_legacy_chatgpt_key_is_stable_for_exact_session_request_replay(self):
        principal = Principal(TENANT, OWNER)
        create_key = _request_scoped_idempotency_key(
            "chatgpt.session.create", principal, "jsonrpc-7", "mcp-session-a"
        )
        replay_key = _request_scoped_idempotency_key(
            "chatgpt.session.create", principal, "jsonrpc-7", "mcp-session-a"
        )
        reconnect_key = _request_scoped_idempotency_key(
            "chatgpt.session.create", principal, "jsonrpc-7", "mcp-session-b"
        )
        next_request_key = _request_scoped_idempotency_key(
            "chatgpt.session.create", principal, "jsonrpc-8", "mcp-session-a"
        )
        send_key = _request_scoped_idempotency_key(
            "chatgpt.session.send", principal, "jsonrpc-7", "mcp-session-a"
        )
        self.assertEqual(create_key, replay_key)
        self.assertNotEqual(create_key, reconnect_key)
        self.assertNotEqual(create_key, next_request_key)
        self.assertNotEqual(create_key, send_key)

    def test_db_mutation_rejects_missing_caller_idempotency_key(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SecureWorkItemStore(Path(directory) / "authority.sqlite3")
            store.initialize()
            service = MCPToolService(store)
            result = service.dispatch(
                "work_item.create", {}, self.auth, request_id="reusable-jsonrpc-id"
            )
            self.assert_error(result, "INVALID_ARGUMENT")
            self.assertEqual(
                len(store.list_work_items(Principal(TENANT, OWNER))), 0
            )

    def test_explicit_idempotency_key_replays_across_mcp_sessions(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SecureWorkItemStore(Path(directory) / "authority.sqlite3")
            store.initialize()
            service = MCPToolService(store)
            key = str(uuid.uuid4())
            repository_full_name = "oahcom/chatgpt-session-ops"
            issue_number = (uuid.uuid4().int % (2**31 - 1)) + 1
            issue_arguments = {
                "repository_full_name": repository_full_name,
                "issue_number": issue_number,
                "issue_url": (
                    f"https://github.com/{repository_full_name}/issues/{issue_number}"
                ),
            }
            first = service.dispatch(
                "work_item.create",
                {"idempotency_key": key, **issue_arguments},
                self.auth,
                request_id="rpc-first", request_session_id="mcp-session-first",
            )
            replay = service.dispatch(
                "work_item.create",
                {"idempotency_key": key, **issue_arguments},
                self.auth,
                request_id="rpc-after-reconnect",
                request_session_id="mcp-session-after-reconnect",
            )
            self.assertTrue(first["ok"], first)
            self.assertEqual(replay["data"], first["data"])
            self.assertEqual(
                len(store.list_work_items(Principal(TENANT, OWNER))), 1
            )

    def test_explicit_idempotency_key_rejects_changed_arguments_across_sessions(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SecureWorkItemStore(Path(directory) / "authority.sqlite3")
            store.initialize()
            service = MCPToolService(store)
            key = str(uuid.uuid4())
            repository_full_name = "oahcom/chatgpt-session-ops"
            issue_number = (uuid.uuid4().int % (2**31 - 1)) + 1
            issue_arguments = {
                "repository_full_name": repository_full_name,
                "issue_number": issue_number,
                "issue_url": (
                    f"https://github.com/{repository_full_name}/issues/{issue_number}"
                ),
            }
            created = service.dispatch(
                "work_item.create",
                {"idempotency_key": key, **issue_arguments},
                self.auth,
                request_id="create-rpc", request_session_id="session-a",
            )
            work_item_id = created["data"]["work_item_id"]
            key = str(uuid.uuid4())
            first = service.dispatch(
                "work_item.update",
                {"work_item_id": work_item_id, "status": "paused", "idempotency_key": key},
                self.auth, request_id="update-rpc-a", request_session_id="session-a",
            )
            self.assertTrue(first["ok"], first)
            changed = service.dispatch(
                "work_item.update",
                {"work_item_id": work_item_id, "status": "active", "idempotency_key": key},
                self.auth, request_id="update-rpc-b", request_session_id="session-b",
            )
            self.assert_error(changed, "CONFLICT")
            self.assertEqual(
                store.get_work_item(Principal(TENANT, OWNER), work_item_id).status,
                "paused",
            )

    def test_queued_mutation_timeout_is_cancelled_before_execution(self):
        from concurrent.futures import Future
        from src.session_ops import mcp_server

        pending = Future()

        class PendingExecutor:
            def submit(self, function):
                return pending

        with patch.object(mcp_server, "_DB_EXECUTOR", PendingExecutor()):
            with patch.object(mcp_server, "DB_DEADLINE_SECONDS", 0.01):
                with self.assertRaises(mcp_server._DeadlineExceeded):
                    MCPToolService._run_db(lambda: None, mutation=True)
        self.assertTrue(pending.cancelled())

    def test_db_executor_rejects_work_when_all_admission_slots_are_occupied(self):
        from src.session_ops import mcp_server

        with patch.object(mcp_server, "_DB_SLOTS", threading.BoundedSemaphore(0)):
            result = self.dispatch("work_item.create")
        self.assert_error(result, "RESOURCE_EXHAUSTED")
        self.assertEqual(self.store.created, [])

    # --------------------------------------------------------------
    # Non-disclosure and trusted evidence
    # --------------------------------------------------------------

    def test_cross_tenant_and_missing_resource_are_indistinguishable(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SecureWorkItemStore(
                Path(directory) / "authority.sqlite3"
            )
            store.initialize()

            owner = Principal(TENANT, OWNER)
            foreign = Principal("tenant-b", "realm-b:other")
            created = store.create_work_item(owner)

            service = MCPToolService(store)
            auth = make_auth(
                tenant=foreign.tenant_id,
                principal_id=foreign.principal_id,
            )

            cross_tenant = service.dispatch(
                "work_item.get",
                {"work_item_id": created.work_item_id},
                auth,
                request_id="same-request",
            )

            nonexistent = service.dispatch(
                "work_item.get",
                {"work_item_id": WORK_ITEM_ID},
                auth,
                request_id="same-request",
            )

            self.assert_error(cross_tenant, "NOT_FOUND")
            self.assert_error(nonexistent, "NOT_FOUND")
            self.assertEqual(
                cross_tenant["error"],
                nonexistent["error"],
            )

    def test_unconfirmed_f13_evidence_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SecureWorkItemStore(
                Path(directory) / "authority.sqlite3"
            )
            store.initialize()
            principal = Principal(TENANT, OWNER)
            item = store.create_work_item(principal)

            service = MCPToolService(store)
            result = service.dispatch(
                "session.link",
                {
                    "session_id": SESSION_ID,
                    "work_item_id": item.work_item_id,
                    "attempt_id": "att_" + str(uuid.uuid4()),
                    "idempotency_key": str(uuid.uuid4()),
                },
                self.auth,
                request_id="test-request",
            )
            self.assert_error(result, "QUARANTINED_SESSION")

    def test_caller_supplied_evidence_is_rejected_by_authority(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SecureWorkItemStore(
                Path(directory) / "authority.sqlite3"
            )
            store.initialize()
            principal = Principal(TENANT, OWNER)
            item = store.create_work_item(principal)

            with self.assertRaises(Exception) as caught:
                store.link_session(
                    principal,
                    SESSION_ID,
                    item.work_item_id,
                    "att_" + str(uuid.uuid4()),
                    evidence={
                        "confirmed": True,
                        "evidence_complete": True,
                    },
                )

            self.assertEqual(
                caught.exception.__class__.__name__,
                "QuarantineNotCleared",
            )

    # --------------------------------------------------------------
    # Dependency and response limits
    # --------------------------------------------------------------

    def test_context_without_adapter_is_dependency_unavailable(self):
        service = MCPToolService(self.store)
        result = service.dispatch(
            "session.context",
            {
                "session_id": SESSION_ID,
                "query": "test",
            },
            self.auth,
            request_id="test-request",
        )
        self.assert_error(result, "DEPENDENCY_UNAVAILABLE")
        self.assertEqual(self.store.calls, [])

    # --------------------------------------------------------------
    # MemoryAdapterError code -> MCP error code mapping (#130)
    # --------------------------------------------------------------

    def dispatch_with_adapter_error(self, adapter_code):
        """Send a MemoryAdapterError(code) through the real MCP boundary."""
        from src.session_ops.memory_adapter_client import MemoryAdapterError

        adapter_module = importlib.import_module(
            "src.session_ops.memory_adapter_client"
        )

        class RaisingMemoryAdapterClient(FakeMemoryAdapterClient):
            def retrieve(self, *, work_item_id, session_id, query, limit):
                raise MemoryAdapterError(
                    adapter_code,
                    "adapter-request",
                    f"adapter error: {adapter_code}",
                )

        with patch.object(
            adapter_module,
            "MemoryAdapterClient",
            RaisingMemoryAdapterClient,
        ):
            configured = MCPToolService(
                self.store,
                memory_adapter=["python", "-m", "memory_adapter"],
            )
            return self.dispatch(
                "session.context",
                {
                    "session_id": SESSION_ID,
                    "query": "mapping test",
                    "limit": 1,
                },
                service=configured,
            )

    def test_adapter_error_codes_map_to_exact_mcp_codes(self):
        for adapter_code, expected_code in (
            ("ADAPTER_TIMEOUT", "TIMEOUT"),
            ("ADAPTER_UNAVAILABLE", "DEPENDENCY_UNAVAILABLE"),
            ("ADAPTER_CRASHED", "DEPENDENCY_UNAVAILABLE"),
            ("SCOPE_VIOLATION", "INTERNAL"),
        ):
            with self.subTest(adapter_code=adapter_code):
                result = self.dispatch_with_adapter_error(adapter_code)
                self.assert_error(result, expected_code)

    def test_unknown_adapter_error_code_falls_through_to_internal(self):
        result = self.dispatch_with_adapter_error("ADAPTER_CODE_UNSPECIFIED")
        self.assert_error(result, "INTERNAL")

    def test_unknown_remote_side_effect_is_never_retryable(self):
        code, details = _exception_code(
            SessionOpsError("OUTCOME_UNKNOWN", "remote send may have been accepted")
        )
        self.assertEqual(code, "OUTCOME_UNKNOWN")
        self.assertIn("detail", details)
        envelope = _error(code, "test-request", details)
        self.assertFalse(envelope["error"]["retryable"])

    def test_oversized_response_becomes_resource_exhausted(self):
        class OversizedStore(FakeStore):
            def create_work_item(self, principal, request_id=None, idempotency_key=None, issue_ref=None):
                return {"content": "x" * MAX_STRUCTURED_CONTENT_BYTES}

        service = MCPToolService(OversizedStore())
        result = service.dispatch(
            "work_item.create",
            {
                "idempotency_key": IDEMPOTENCY_KEY,
                "repository_full_name": "oahcom/chatgpt-session-ops",
                "issue_number": 1234,
                "issue_url": "https://github.com/oahcom/chatgpt-session-ops/issues/1234",
            },
            self.auth,
            request_id="test-request",
        )
        self.assert_error(result, "RESOURCE_EXHAUSTED")

    # --------------------------------------------------------------
    # Pure mcp_auth claim-to-principal mapping
    # --------------------------------------------------------------

    def test_verified_claims_map_to_namespaced_principal(self):
        claims = {
            "iss": "https://identity.example.test/realms/test",
            "aud": "https://mcp.example.test/mcp",
            "sub": "subject-123",
            "tenant_id": TENANT,
            "scope": "session_ops.work_item.read session_ops.session.read",
        }

        auth = principal_from_claims(
            claims,
            expected_issuer=claims["iss"],
            expected_audience=claims["aud"],
            realm_namespace="realm-a",
        )

        self.assertEqual(auth.principal.tenant_id, TENANT)
        self.assertEqual(
            auth.principal.principal_id,
            "realm-a:subject-123",
        )
        self.assertIn("session_ops.work_item.read", auth.scopes)
        self.assertNotIn("session_ops.work_item.write", auth.scopes)

    def test_claim_mapping_rejects_wrong_audience(self):
        claims = {
            "iss": "https://identity.example.test/realms/test",
            "aud": "https://wrong.example.test/mcp",
            "sub": "subject-123",
            "tenant_id": TENANT,
            "scope": "session_ops.work_item.read",
        }

        from src.session_ops.mcp_auth import AuthenticationError

        with self.assertRaises(AuthenticationError):
            principal_from_claims(
                claims,
                expected_issuer=claims["iss"],
                expected_audience="https://mcp.example.test/mcp",
                realm_namespace="realm-a",
            )


class ArgumentValidationTests(unittest.TestCase):
    """One case per rejection branch in _validate_arguments (#76).

    Every branch raises ValueError, and _error_code_for maps all of them to
    the same INVALID_ARGUMENT with empty details, so the caller cannot tell
    them apart. That is deliberate non-disclosure, and it is also why a
    dispatch-level test cannot watch these branches: deleting one leaves
    another raising, and the response looks identical. The message is the
    only observable, so these cases assert it directly.
    """

    def assert_rejected(self, tool, arguments, message):
        with self.assertRaises(ValueError) as ctx:
            _validate_arguments(tool, arguments)
        self.assertEqual(str(ctx.exception), message)

    def test_unknown_tool(self):
        self.assert_rejected("no.such.tool", {}, "unknown tool")

    def test_arguments_must_be_an_object(self):
        # None is coerced to {} before the type check, so it never reaches
        # this branch; only a non-None non-Mapping does.
        for value in ([], "x", 5):
            with self.subTest(value=value):
                self.assert_rejected(
                    "work_item.get", value, "arguments must be an object"
                )

    def test_required_argument_missing(self):
        self.assert_rejected("work_item.get", {}, "required argument missing")

    def test_string_argument_required(self):
        self.assert_rejected(
            "work_item.get", {"work_item_id": 5}, "string argument required"
        )

    def test_string_argument_too_short(self):
        self.assert_rejected(
            "session.context",
            {"session_id": SESSION_ID, "query": ""},
            "string argument too short",
        )

    def test_string_argument_too_long(self):
        self.assert_rejected(
            "session.context",
            {"session_id": SESSION_ID, "query": "a" * 2049},
            "string argument too long",
        )

    def test_query_must_not_be_blank(self):
        # Whitespace passes minLength and maxLength, so this is the only
        # branch that rejects it.
        self.assert_rejected(
            "session.context",
            {"session_id": SESSION_ID, "query": "   "},
            "query must not be blank",
        )

    def test_string_argument_is_not_an_allowed_value(self):
        self.assert_rejected(
            "work_item.list",
            {"status": "definitely-not-in-enum"},
            "string argument is not an allowed value",
        )

    def test_string_argument_has_invalid_format(self):
        self.assert_rejected(
            "work_item.get",
            {"work_item_id": "wi_not-a-uuid"},
            "string argument has invalid format",
        )

    def test_integer_argument_required(self):
        for value in ("5", 5.0, True):
            with self.subTest(value=value):
                self.assert_rejected(
                    "work_item.list",
                    {"page_size": value},
                    "integer argument required",
                )

    def test_integer_argument_below_minimum(self):
        self.assert_rejected(
            "session.context",
            {"session_id": SESSION_ID, "query": "x", "limit": 0},
            "integer argument below minimum",
        )

    def test_boolean_argument_required(self):
        self.assert_rejected(
            "session.list",
            {"work_item_id": WORK_ITEM_ID, "include_unlinked": "yes"},
            "boolean argument required",
        )

    def test_cursor_bound_is_the_schema_max_length(self):
        # #125 deleted the "cursor is too long" branch because the schema
        # maxLength is identical and strictly earlier. This pins the schema as
        # the single source: the limit is enforced, and the message names the
        # generic string branch, not a cursor-specific one.
        self.assertEqual(MAX_CURSOR_CHARS, 2048)

        for tool in ("work_item.list", "session.list"):
            with self.subTest(tool=tool):
                arguments = {"cursor": "x" * (MAX_CURSOR_CHARS + 1)}
                if tool == "session.list":
                    arguments["work_item_id"] = WORK_ITEM_ID
                self.assert_rejected(tool, arguments, "string argument too long")

        accepted = _validate_arguments(
            "work_item.list", {"cursor": "x" * MAX_CURSOR_CHARS}
        )
        self.assertEqual(len(accepted["cursor"]), MAX_CURSOR_CHARS)


if __name__ == "__main__":
    unittest.main()


class ChatGPTSessionArgumentContractTests(unittest.TestCase):
    def test_session_send_requires_conversation_id(self):
        with self.assertRaisesRegex(ValueError, "required argument missing"):
            _validate_arguments(
                "chatgpt.session.send",
                {
                    "prompt": "probe",
                    "idempotency_key": str(uuid.uuid4()),
                },
            )

    def test_session_send_rejects_malformed_conversation_id(self):
        with self.assertRaisesRegex(ValueError, "invalid format"):
            _validate_arguments(
                "chatgpt.session.send",
                {
                    "conversation_id": "not-a-conversation-id",
                    "prompt": "probe",
                    "idempotency_key": str(uuid.uuid4()),
                },
            )

    def test_chatgpt_account_schema_accepts_dynamic_account_ids(self):
        for account in ("acct7", "acct10", "acct123"):
            with self.subTest(account=account):
                args = _validate_arguments(
                    "chatgpt.session.create",
                    {"account": account, "idempotency_key": str(uuid.uuid4())},
                )
                self.assertEqual(args["account"], account)
                send_args = _validate_arguments(
                    "chatgpt.session.send",
                    {"conversation_id": SESSION_ID, "prompt": "probe", "account": account,
                     "idempotency_key": str(uuid.uuid4())},
                )
                self.assertEqual(send_args["account"], account)

    def test_chatgpt_account_schema_rejects_noncanonical_ids(self):
        for account in ("acct0", "acct01", "acctx", "nologin", "auto1"):
            with self.subTest(account=account):
                with self.assertRaisesRegex(ValueError, "invalid format"):
                    _validate_arguments(
                        "chatgpt.session.create",
                        {"account": account, "idempotency_key": str(uuid.uuid4())},
                    )

    def test_session_send_accepts_valid_conversation_id(self):
        args = _validate_arguments(
            "chatgpt.session.send",
            {
                "conversation_id": SESSION_ID,
                "prompt": "probe",
                "idempotency_key": str(uuid.uuid4()),
            },
        )
        self.assertEqual(args["conversation_id"], SESSION_ID)
        self.assertEqual(args["account"], "auto")
