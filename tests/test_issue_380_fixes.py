"""Focused regression coverage for the Issue #380 fixes."""
import asyncio
import unittest
import importlib.util
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

from src.session_ops.authority import InvalidTransition, Principal, SessionAlreadyLinked
from src.session_ops.chatgpt_direct_client import SessionOpsError
from src.session_ops.mcp_auth import AuthContext, JWTVerifier
from src.session_ops.mcp_server import MCPToolService, _error, _exception_code, build_mcp_server
from src.session_ops.mcp_server_pkg.executors import _ResourceExhausted
from src.session_ops.mcp_server_pkg.projections import _project_job
from tests.test_so_mcp_p2_speed import ClientTestCase

CONV = "00000000-0000-4000-8000-000000000099"
TENANT = "00000000-0000-4000-8000-000000000001"
PRINCIPAL = "00000000-0000-4000-8000-000000000002"
SECRET = "Bearer secret-token-value"


class MCPErrorDetailTests(unittest.TestCase):

    def _call_tool(self, error, tool_name="work_item.create"):
        service = MCPToolService(object())
        if isinstance(error, BaseException):
            service.dispatch = Mock(side_effect=error)
        else:
            service.dispatch = Mock(return_value=error)
        verifier = JWTVerifier(issuer="https://issuer.example.test/realm", audience="https://session-ops.example.test/mcp", realm_namespace="session_ops")
        app = build_mcp_server(service, verifier)
        server = None
        for route in app.inner.routes:
            endpoint = getattr(route, "endpoint", None)
            route_app = getattr(route, "app", None)
            for root in (endpoint, route_app):
                manager = getattr(root, "session_manager", None)
                candidate = getattr(manager, "app", None) or getattr(manager, "_app", None)
                if candidate is not None and hasattr(candidate, "get_request_handler"):
                    server = candidate
                    break
            if server is not None:
                break
        self.assertIsNotNone(server)
        entry = server.get_request_handler("tools/call")
        handler = getattr(entry, "handler", None)
        auth = AuthContext(Principal(TENANT, PRINCIPAL), ("session_ops.work_item.write", "chatgpt.session.read"), "https://issuer.example.test/realm", "subject", "session_ops")
        request = SimpleNamespace(scope={"state": {"session_ops_auth": auth}})
        ctx = SimpleNamespace(request_id="issue-380-test", request=request)
        from mcp import types
        result = asyncio.run(handler(ctx, types.CallToolRequestParams(name=tool_name, arguments={})))
        return result

    def test_conflict_envelopes_and_text_content_redact_bearer(self):
        for exc_type in (InvalidTransition, SessionAlreadyLinked):
            with self.subTest(exc_type=exc_type.__name__):
                code, details = _exception_code(exc_type("transition rejected; " + SECRET))
                self.assertEqual(code, "CONFLICT")
                self.assertIn("detail", details)
                self.assertNotIn("secret-token-value", details["detail"])
                envelope = _error(code, "issue-380-test", details)
                result = self._call_tool(envelope)
                msg = result.structured_content["error"]["message"]
                detail = result.structured_content["error"]["details"]["detail"]
                self.assertEqual(result.content[0].text, f"{msg}: {detail}")
                self.assertNotIn("secret-token-value", result.content[0].text)

    def test_resource_exhausted_envelope_and_text_content_redact_bearer(self):
        exc = _ResourceExhausted("read admission rejected; " + SECRET)
        code, details = _exception_code(exc)
        self.assertEqual(code, "RESOURCE_EXHAUSTED")
        self.assertNotIn("secret-token-value", details["detail"])
        result = self._call_tool(_ResourceExhausted("read admission rejected; " + SECRET), "chatgpt.session.read")
        self.assertTrue(result.is_error)
        msg = result.structured_content["error"]["message"]
        detail = result.structured_content["error"]["details"]["detail"]
        self.assertEqual(result.content[0].text, f"{msg}: {detail}")
        self.assertNotIn("secret-token-value", result.content[0].text)


class Issue380SnapshotFallbackTests(ClientTestCase):
    def setUp(self):
        super().setUp()
        self.client = self.make_client(enable_async_harvest=False)
        original = self.client._cli.ChatGPTAPI
        self.addCleanup(setattr, self.client._cli, "ChatGPTAPI", original)
        self._insert_owner()

    def _insert_owner(self):
        stamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        with self.client._connect() as conn:
            conn.execute("INSERT INTO chatgpt_session_owners(conversation_id, tenant_id, principal_id, account, created_at) VALUES(?,?,?,?,?)", (CONV, TENANT, PRINCIPAL, "acct1", stamp))

    def _seed_snapshot(self):
        with self.client._connect() as conn:
            self.client._upsert_conversation_snapshot_in_conn(conn, conversation_id=CONV, tenant_id=TENANT, principal_id=PRINCIPAL, account="acct1", messages=[{"message_id": "cached-1", "role": "assistant", "content": "cached reply", "created_at": "2026-12-05T10:00:00Z"}], complete=True, source="direct_read")

    def _failed_refresh(self):
        stamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        with self.client._connect() as conn:
            conn.execute("INSERT INTO chatgpt_snapshot_refresh_requests(conversation_id, tenant_id, principal_id, account, status, request_gen, failed_gen, error_code, error_detail, retryable, requested_at, updated_at) VALUES(?,?,?,?, 'failed',1,1,'RESOURCE_EXHAUSTED','refresh admission denied',1,?,?)", (CONV, TENANT, PRINCIPAL, "acct1", stamp, stamp))

    def _read_429(self, **kwargs):
        self.client.execution_mode = "all"
        self.client._active_accounts = Mock(return_value=["acct1"])
        self.client._cli.ChatGPTAPI = Mock()
        self.client._cli.ChatGPTAPI.return_value.live_tail_once.return_value = (None, None, 429, "rate limited")
        self.client._cli.ChatGPTAPI.return_value.retry_after_seconds.return_value = 60
        return self.client.read_session(principal_id=PRINCIPAL, tenant_id=TENANT, conversation_id=CONV, **kwargs)

    def _assert_resource_exhausted(self, **kwargs):
        with self.assertRaises(SessionOpsError) as raised:
            self._read_429(**kwargs)
        self.assertEqual(raised.exception.code, "RESOURCE_EXHAUSTED")
        self.assertTrue(raised.exception.retryable)

    def _insert_job(self, job_id, status, completed_at=None):
        stamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        with self.client._connect() as conn:
            conn.execute("INSERT INTO chatgpt_jobs(job_id,tenant_id,principal_id,operation,idempotency_key,status,conversation_id,created_at,completed_at) VALUES(?,?,?,?,?,?,?,?,?)", (job_id, TENANT, PRINCIPAL, "session.send", job_id, status, CONV, stamp, completed_at))

    def test_gateway_resource_exhausted_uses_cached_snapshot_and_preserves_error_without_cache(self):
        self.client.execution_mode = "gateway"
        self.client.worker_heartbeat_snapshot = Mock(return_value={"present": True, "stale": False})
        def enqueue(**_kwargs):
            self._failed_refresh()
            self._seed_snapshot()
            return 1
        self.client._enqueue_snapshot_refresh = Mock(side_effect=enqueue)
        result = self.client.read_session(principal_id=PRINCIPAL, tenant_id=TENANT, conversation_id=CONV)
        self.assertEqual(result["messages"][0]["content"], "cached reply")
        self.client._enqueue_snapshot_refresh = Mock(return_value=1)
        with self.client._connect() as conn:
            conn.execute("DELETE FROM chatgpt_conversation_snapshots WHERE conversation_id=?", (CONV,))
        with self.assertRaises(SessionOpsError) as raised:
            self.client.read_session(principal_id=PRINCIPAL, tenant_id=TENANT, conversation_id=CONV)
        self.assertEqual(raised.exception.code, "RESOURCE_EXHAUSTED")
        self.assertEqual(str(raised.exception), "refresh admission denied")

    def test_direct_http_429_uses_cached_snapshot_and_errors_without_cache(self):
        self._seed_snapshot()
        result = self._read_429()
        self.assertEqual(result["messages"][0]["content"], "cached reply")
        with self.client._connect() as conn:
            conn.execute("DELETE FROM chatgpt_conversation_snapshots WHERE conversation_id=?", (CONV,))
        self.client._harvest_account_cooldowns.clear()
        self.client._persist_account_cooldown("acct1", None)
        self.client._clear_harvest_account_get("acct1")
        with self.assertRaises(SessionOpsError) as raised:
            self._read_429()
        self.assertEqual(raised.exception.code, "RESOURCE_EXHAUSTED")
        self.assertTrue(raised.exception.retryable)
        self.assertIn("HTTP 429", str(raised.exception))

    def test_429_rejects_snapshot_with_old_schema_version(self):
        self._seed_snapshot()
        with self.client._connect() as conn:
            conn.execute("UPDATE chatgpt_conversation_snapshots SET schema_version=0 WHERE conversation_id=?", (CONV,))
        self._assert_resource_exhausted()

    def test_429_rejects_snapshot_predating_newer_succeeded_job(self):
        self._seed_snapshot()
        self._insert_job("job-380-newer", "succeeded", "2999-01-01T00:00:00Z")
        self._assert_resource_exhausted()

    def test_429_rejects_snapshot_with_queued_or_running_job(self):
        for status in ("queued", "running"):
            with self.subTest(status=status):
                self._seed_snapshot()
                self._insert_job("job-380-" + status, status)
                self._assert_resource_exhausted()
                with self.client._connect() as conn:
                    conn.execute("DELETE FROM chatgpt_jobs WHERE conversation_id=?", (CONV,))
                    conn.execute("DELETE FROM chatgpt_conversation_snapshots WHERE conversation_id=?", (CONV,))

    def test_429_preserves_resource_exhausted_when_after_message_id_is_missing(self):
        self._seed_snapshot()
        self._assert_resource_exhausted(after_message_id="missing-message")

    def test_429_preserves_resource_exhausted_when_message_id_is_missing(self):
        self._seed_snapshot()
        self._assert_resource_exhausted(message_id="missing-message")


class Issue380HarvestDeferralTests(ClientTestCase):
    def setUp(self):
        super().setUp()
        self.client = self.make_client(enable_async_harvest=False)
        for name in ("ChatGPTAPI", "_scan_mapping"):
            original = getattr(self.client._cli, name)
            self.addCleanup(setattr, self.client._cli, name, original)
        self.client._jitter_fn = lambda _low, _high: 2.5

    def test_429_increments_deferrals_not_attempts_and_get_job_projects_cooldown(self):
        stamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        with self.client._connect() as conn:
            conn.execute("INSERT INTO chatgpt_jobs(job_id,tenant_id,principal_id,operation,idempotency_key,status,conversation_id,requested_account,resolved_account,created_at,started_at,submitted_at,harvest_after,harvest_attempts,phase,outcome_unknown) VALUES('job-380',?,?, 'session.send','key-380','running',?,'auto','acct1',?,?,?,NULL,4,'harvesting',0)", (TENANT, PRINCIPAL, CONV, stamp, stamp, stamp))
            row = conn.execute("SELECT * FROM chatgpt_jobs WHERE job_id='job-380'").fetchone()
        self.client._cli.ChatGPTAPI = Mock()
        self.client._cli.ChatGPTAPI.return_value.live_tail_once.return_value = (None, None, 429, "rate limited")
        self.client._harvest_one(row)
        saved = self.client.get_job(principal_id=PRINCIPAL, tenant_id=TENANT, job_id="job-380")
        self.assertEqual(saved["harvest_attempts"], 4)
        self.assertEqual(saved["rate_limit_deferrals"], 1)
        self.assertEqual(saved["stall_reason"], "account_cooldown")
        self.assertGreater(saved["account_cooldown_remaining_seconds"], 0)
        projected = _project_job(saved)
        self.assertEqual(projected["rate_limit_deferrals"], 1)
        self.assertEqual(projected["stall_reason"], "account_cooldown")
        self.assertGreater(projected["account_cooldown_remaining_seconds"], 0)


if importlib.util.find_spec("mcp") is None:
    MCPErrorDetailTests = unittest.skip("MCP SDK is not installed")(MCPErrorDetailTests)


if __name__ == "__main__":
    unittest.main()
