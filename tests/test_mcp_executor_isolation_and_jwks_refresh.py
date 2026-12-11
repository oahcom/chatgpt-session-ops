"""Regression tests for MCP executor isolation (P0) and JWKS concurrent refresh (P1)."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import os
import threading
import time
import unittest
from unittest.mock import patch

try:
    import mcp  # noqa: F401
except ImportError:
    mcp = None

from src.session_ops import mcp_server
from src.session_ops.authority import Principal
from src.session_ops.mcp_auth import (
    AuthConfigurationError,
    AuthContext,
    AuthenticationError,
    JWKSFetchError,
    JWKSProvider,
    JWTVerifier,
)
from src.session_ops.mcp_server import (
    MCPToolService,
    build_mcp_server,
)
from src.session_ops.mcp_server_pkg import executors as mcp_executors
from src.session_ops.scopes import CHATGPT_SESSION_READ_SCOPE

WORK_ITEM_READ_SCOPE = "session_ops.work_item.read"

ISSUER = "https://issuer.example.test/realm"
AUDIENCE = "https://session-ops.example.test/mcp"
KID_1 = "key-1"
KID_2 = "key-2"
JWK_1 = {"kid": KID_1, "kty": "RSA", "n": "AQAB", "e": "AQAB"}
JWK_2 = {"kid": KID_2, "kty": "RSA", "n": "AQAC", "e": "AQAB"}


def _find_mcp_server(app):
    from mcp.server import Server

    inner = getattr(app, "inner", None)
    for route in getattr(inner, "routes", ()):
        endpoint = getattr(route, "endpoint", None)
        route_app = getattr(route, "app", None)
        for root, first, second in (
            (endpoint, "session_manager", "app"),
            (endpoint, "session_manager", "_app"),
            (route_app, "session_manager", "app"),
            (route_app, "session_manager", "_app"),
        ):
            try:
                candidate = getattr(getattr(root, first), second)
            except (AttributeError, TypeError):
                continue
            if isinstance(candidate, Server):
                return candidate
    raise AssertionError("Unable to locate MCP Server instance from built ASGI app")


class _DummyRequest:
    def __init__(self, auth: AuthContext) -> None:
        self.scope = {"state": {"session_ops_auth": auth}}
        self.headers = {}


class _DummyStore:
    def __init__(self, thread_log: list[tuple[str, str]], lock: threading.Lock) -> None:
        self._thread_log = thread_log
        self._lock = lock

    def list_work_items(self, principal, *, page_size=25, cursor=None, status=None, kind=None):
        with self._lock:
            self._thread_log.append(("work_item.list", threading.current_thread().name))
        return []


class _BlockingSessionOps:
    def __init__(
        self,
        *,
        expected_waits: int,
        all_waits_started: threading.Event,
        release_waits: threading.Event,
        thread_log: list[tuple[str, str]],
        lock: threading.Lock,
    ) -> None:
        self._expected_waits = expected_waits
        self._all_waits_started = all_waits_started
        self._release_waits = release_waits
        self._thread_log = thread_log
        self._lock = lock
        self._started_waits = 0

    def enqueue(self, **kwargs):
        raise NotImplementedError

    def get_job(self, **kwargs):
        raise NotImplementedError

    def read_session(self, **kwargs):
        raise NotImplementedError

    def list_sessions(self, *, principal_id, tenant_id, page_size=25, cursor=None):
        with self._lock:
            self._thread_log.append(("chatgpt.session.list", threading.current_thread().name))
        return {"items": [], "next_cursor": None}

    def wait_jobs(
        self,
        *,
        principal_id,
        tenant_id,
        job_ids,
        timeout_seconds,
        wait_mode,
        include_reply,
        wait_cursor=None,
    ):
        with self._lock:
            self._thread_log.append(("chatgpt.job.wait", threading.current_thread().name))
            self._started_waits += 1
            if self._started_waits >= self._expected_waits:
                self._all_waits_started.set()
        self._release_waits.wait(timeout=5.0)
        return {
            "timed_out": False,
            "wait_mode": wait_mode,
            "elapsed_seconds": 0.05,
            "jobs": [
                {
                    "job_id": jid,
                    "operation": "session.send",
                    "status": "succeeded",
                    "terminal_version": 1,
                    "created_at": "2026-12-11T00:00:00Z",
                }
                for jid in job_ids
            ],
            "wait_cursor": "cursor_ok",
            "next_poll_after_ms": 0,
        }


class TestMCPExecutorIsolation(unittest.TestCase):
    def test_worker_env_bounds_and_defaults(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SO_MCP_JOB_WAIT_WORKERS", None)
            os.environ.pop("SO_MCP_FAST_TOOL_WORKERS", None)
            self.assertEqual(mcp_executors._bounded_job_wait_workers(), 32)
            self.assertEqual(mcp_executors._bounded_fast_tool_workers(), 16)

        with patch.dict(os.environ, {"SO_MCP_JOB_WAIT_WORKERS": "48", "SO_MCP_FAST_TOOL_WORKERS": "24"}):
            self.assertEqual(mcp_executors._bounded_job_wait_workers(), 48)
            self.assertEqual(mcp_executors._bounded_fast_tool_workers(), 24)

        with patch.dict(os.environ, {"SO_MCP_JOB_WAIT_WORKERS": "0", "SO_MCP_FAST_TOOL_WORKERS": "-3"}):
            self.assertEqual(mcp_executors._bounded_job_wait_workers(), 1)
            self.assertEqual(mcp_executors._bounded_fast_tool_workers(), 1)

        with patch.dict(os.environ, {"SO_MCP_JOB_WAIT_WORKERS": "999", "SO_MCP_FAST_TOOL_WORKERS": "999"}):
            self.assertEqual(mcp_executors._bounded_job_wait_workers(), 128)
            self.assertEqual(mcp_executors._bounded_fast_tool_workers(), 64)

        with patch.dict(os.environ, {"SO_MCP_JOB_WAIT_WORKERS": "bad", "SO_MCP_FAST_TOOL_WORKERS": "bad"}):
            self.assertEqual(mcp_executors._bounded_job_wait_workers(), 32)
            self.assertEqual(mcp_executors._bounded_fast_tool_workers(), 16)

    def test_facade_exports_distinct_executors(self):
        pools = [
            mcp_server._JOB_WAIT_EXECUTOR,
            mcp_server._FAST_TOOL_EXECUTOR,
            mcp_server._CHATGPT_READ_EXECUTOR,
            mcp_server._DB_EXECUTOR,
            mcp_server._AUTH_EXECUTOR,
        ]
        self.assertEqual(len({id(p) for p in pools}), len(pools))
        self.assertIs(mcp_server._JOB_WAIT_EXECUTOR, mcp_executors._JOB_WAIT_EXECUTOR)
        self.assertIs(mcp_server._FAST_TOOL_EXECUTOR, mcp_executors._FAST_TOOL_EXECUTOR)
        self.assertGreaterEqual(mcp_server._JOB_WAIT_WORKERS, 1)
        self.assertGreaterEqual(mcp_server._FAST_TOOL_WORKERS, 1)

    def test_shutdown_executors_is_idempotent_and_graceful(self):
        calls = []

        class FullShutdownExecutor:
            def shutdown(self, wait=True, *, cancel_futures=False):
                calls.append(("full", wait, cancel_futures))

        class LegacyShutdownExecutor:
            def shutdown(self, wait=True):
                calls.append(("legacy", wait))

        class FailingShutdownExecutor:
            def shutdown(self, wait=True, *, cancel_futures=False):
                calls.append(("failing", wait, cancel_futures))
                raise RuntimeError("already closed")

        full_exec = FullShutdownExecutor()
        legacy_exec = LegacyShutdownExecutor()
        failing_exec = FailingShutdownExecutor()

        with (
            patch.object(mcp_server, "_JOB_WAIT_EXECUTOR", full_exec),
            patch.object(mcp_server, "_FAST_TOOL_EXECUTOR", legacy_exec),
            patch.object(mcp_server, "_CHATGPT_READ_EXECUTOR", failing_exec),
            patch.object(mcp_server, "_AUTH_EXECUTOR", full_exec),
            patch.object(mcp_server, "_DB_EXECUTOR", None),
        ):
            mcp_server._shutdown_executors()
            mcp_server._shutdown_executors()

        # Deduplicated per call: 3 distinct executors x 2 invocations = 6 calls.
        self.assertEqual(len(calls), 6)
        self.assertIn(("full", False, True), calls)
        self.assertIn(("legacy", False), calls)
        self.assertIn(("failing", False, True), calls)

    @unittest.skipIf(mcp is None, "MCP SDK is not installed")
    def test_concurrent_job_wait_does_not_starve_fast_tools(self):
        from mcp import types
        from mcp.server.context import ServerRequestContext

        wait_count = 10  # Exceeds the 8-thread default executor on 4-vCPU hosts.
        all_waits_started = threading.Event()
        release_waits = threading.Event()
        thread_log: list[tuple[str, str]] = []
        log_lock = threading.Lock()

        store = _DummyStore(thread_log, log_lock)
        session_ops = _BlockingSessionOps(
            expected_waits=wait_count,
            all_waits_started=all_waits_started,
            release_waits=release_waits,
            thread_log=thread_log,
            lock=log_lock,
        )
        service = MCPToolService(store, session_ops=session_ops)
        verifier = JWTVerifier(
            issuer=ISSUER,
            audience=AUDIENCE,
            realm_namespace="session_ops",
        )
        app = build_mcp_server(service, verifier)
        server = _find_mcp_server(app)
        call_tool_handler = server.get_request_handler("tools/call").handler

        auth = AuthContext(
            principal=Principal(tenant_id="tenant-a", principal_id="principal-a"),
            scopes=frozenset({CHATGPT_SESSION_READ_SCOPE, WORK_ITEM_READ_SCOPE}),
            issuer=ISSUER,
            subject="sub-a",
            realm_namespace="session_ops",
        )

        def make_ctx(req_id: str) -> ServerRequestContext:
            return ServerRequestContext(
                session=None,
                lifespan_context=None,
                protocol_version="2025-11-25",
                method="tools/call",
                request_id=req_id,
                request=_DummyRequest(auth),
            )

        async def scenario():
            loop = asyncio.get_running_loop()
            # Even with a tiny 2-thread default loop executor, isolated pools
            # must let 10 concurrent job.wait calls run AND fast tools finish immediately.
            tiny_default = ThreadPoolExecutor(max_workers=2, thread_name_prefix="tiny-default")
            loop.set_default_executor(tiny_default)
            try:
                wait_tasks = [
                    asyncio.create_task(
                        call_tool_handler(
                            make_ctx(f"wait-{i}"),
                            types.CallToolRequestParams(
                                name="chatgpt.job.wait",
                                arguments={
                                    "job_id": f"cgj_00000000-0000-4000-8000-{i:012d}",
                                    "timeout_seconds": 30,
                                },
                            ),
                        )
                    )
                    for i in range(wait_count)
                ]

                # Wait until all 10 job.wait calls are concurrently blocked inside wait_jobs.
                started_ok = await asyncio.to_thread(all_waits_started.wait, 3.0)
                self.assertTrue(started_ok, "All 10 concurrent chatgpt.job.wait calls must enter wait_jobs")

                # While all 10 job.wait calls are blocked, fast tools must complete promptly.
                fast_started = time.monotonic()
                fast_results = await asyncio.wait_for(
                    asyncio.gather(
                        call_tool_handler(
                            make_ctx("fast-sessions-1"),
                            types.CallToolRequestParams(name="chatgpt.session.list", arguments={}),
                        ),
                        call_tool_handler(
                            make_ctx("fast-sessions-2"),
                            types.CallToolRequestParams(name="chatgpt.session.list", arguments={}),
                        ),
                        call_tool_handler(
                            make_ctx("fast-wi-1"),
                            types.CallToolRequestParams(name="work_item.list", arguments={}),
                        ),
                    ),
                    timeout=2.0,
                )
                fast_elapsed = time.monotonic() - fast_started
                self.assertLess(fast_elapsed, 1.5)
                for res in fast_results:
                    self.assertFalse(res.is_error, f"Fast tool unexpectedly failed: {res}")
                    self.assertTrue(res.structured_content["ok"])

                release_waits.set()
                wait_results = await asyncio.wait_for(asyncio.gather(*wait_tasks), timeout=3.0)
                for res in wait_results:
                    self.assertFalse(res.is_error, f"job.wait unexpectedly failed: {res}")
                    self.assertTrue(res.structured_content["ok"])
            finally:
                release_waits.set()
                tiny_default.shutdown(wait=False, cancel_futures=True)

        asyncio.run(scenario())

        wait_threads = [t for tool, t in thread_log if tool == "chatgpt.job.wait"]
        session_list_threads = [t for tool, t in thread_log if tool == "chatgpt.session.list"]
        work_item_threads = [t for tool, t in thread_log if tool == "work_item.list"]
        self.assertEqual(len(wait_threads), wait_count)
        self.assertEqual(len(session_list_threads), 2)
        self.assertEqual(len(work_item_threads), 1)
        self.assertTrue(all(t.startswith("session-ops-job-wait") for t in wait_threads), wait_threads)
        self.assertTrue(all(t.startswith("session-ops-fast-tool") for t in session_list_threads), session_list_threads)
        self.assertTrue(all(t.startswith("session-ops-db") for t in work_item_threads), work_item_threads)

    @unittest.skipIf(mcp is None, "MCP SDK is not installed")
    def test_facade_monkeypatch_routes_to_patched_executors(self):
        from mcp import types
        from mcp.server.context import ServerRequestContext

        thread_log: list[tuple[str, str]] = []
        log_lock = threading.Lock()
        all_waits_started = threading.Event()
        release_waits = threading.Event()
        release_waits.set()

        store = _DummyStore(thread_log, log_lock)
        session_ops = _BlockingSessionOps(
            expected_waits=1,
            all_waits_started=all_waits_started,
            release_waits=release_waits,
            thread_log=thread_log,
            lock=log_lock,
        )
        service = MCPToolService(store, session_ops=session_ops)
        verifier = JWTVerifier(
            issuer=ISSUER,
            audience=AUDIENCE,
            realm_namespace="session_ops",
        )
        app = build_mcp_server(service, verifier)
        server = _find_mcp_server(app)
        call_tool_handler = server.get_request_handler("tools/call").handler

        auth = AuthContext(
            principal=Principal(tenant_id="tenant-a", principal_id="principal-a"),
            scopes=frozenset({CHATGPT_SESSION_READ_SCOPE}),
            issuer=ISSUER,
            subject="sub-a",
            realm_namespace="session_ops",
        )

        custom_wait = ThreadPoolExecutor(max_workers=2, thread_name_prefix="patched-wait")
        custom_fast = ThreadPoolExecutor(max_workers=2, thread_name_prefix="patched-fast")
        try:
            with (
                patch.object(mcp_server, "_JOB_WAIT_EXECUTOR", custom_wait),
                patch.object(mcp_server, "_FAST_TOOL_EXECUTOR", custom_fast),
            ):
                async def run_both():
                    ctx1 = ServerRequestContext(
                        session=None,
                        lifespan_context=None,
                        protocol_version="2025-11-25",
                        method="tools/call",
                        request_id="p-wait",
                        request=_DummyRequest(auth),
                    )
                    ctx2 = ServerRequestContext(
                        session=None,
                        lifespan_context=None,
                        protocol_version="2025-11-25",
                        method="tools/call",
                        request_id="p-fast",
                        request=_DummyRequest(auth),
                    )
                    r1 = await call_tool_handler(
                        ctx1,
                        types.CallToolRequestParams(
                            name="chatgpt.job.wait",
                            arguments={
                                "job_id": "cgj_00000000-0000-4000-8000-000000000001",
                                "timeout_seconds": 10,
                            },
                        ),
                    )
                    r2 = await call_tool_handler(
                        ctx2,
                        types.CallToolRequestParams(name="chatgpt.session.list", arguments={}),
                    )
                    self.assertFalse(r1.is_error, f"job.wait failed: {r1}")
                    self.assertFalse(r2.is_error, f"session.list failed: {r2}")

                asyncio.run(run_both())
        finally:
            custom_wait.shutdown(wait=True)
            custom_fast.shutdown(wait=True)

        by_tool = dict(thread_log)
        self.assertTrue(by_tool["chatgpt.job.wait"].startswith("patched-wait"), by_tool)
        self.assertTrue(by_tool["chatgpt.session.list"].startswith("patched-fast"), by_tool)


class TestJWKSConcurrentRefresh(unittest.TestCase):
    def _make_provider(self, fetch_json, **kwargs) -> JWKSProvider:
        provider = JWKSProvider(ISSUER, fetch_json=fetch_json, **kwargs)
        provider._jwks_uri = ISSUER + "/protocol/openid-connect/certs"
        return provider

    def test_negative_stale_grace_or_refresh_wait_rejected(self):
        with self.assertRaises(AuthConfigurationError):
            JWKSProvider(ISSUER, fetch_json=lambda *a: {}, stale_grace_seconds=-1.0)
        with self.assertRaises(AuthConfigurationError):
            JWKSProvider(ISSUER, fetch_json=lambda *a: {}, refresh_wait_seconds=-0.1)

    def test_concurrent_requests_within_stale_grace_serve_cached_kid_without_503(self):
        refresh_started = threading.Event()
        release_refresh = threading.Event()
        fetch_calls = []

        def slow_fetch(url, timeout, max_bytes):
            fetch_calls.append(url)
            refresh_started.set()
            release_refresh.wait(timeout=5.0)
            return {"keys": [JWK_1]}

        provider = self._make_provider(
            slow_fetch,
            cache_seconds=300.0,
            stale_grace_seconds=30.0,
            refresh_wait_seconds=1.0,
        )
        # Seed a previously valid cache that just expired 1s ago (within 30s grace).
        provider._jwks = {"keys": [JWK_1]}
        provider._expires_at = time.monotonic() - 1.0

        refresher_result = []
        refresher_errors = []

        def run_refresher():
            try:
                refresher_result.append(provider.get_jwk(KID_1))
            except BaseException as exc:
                refresher_errors.append(exc)

        t_refresh = threading.Thread(target=run_refresher)
        t_refresh.start()
        self.assertTrue(refresh_started.wait(timeout=2.0))

        # 8 concurrent callers arrive while refresh is still in-flight.
        results = []
        errors = []

        def concurrent_caller():
            try:
                results.append(provider.get_jwk(KID_1))
            except BaseException as exc:
                errors.append(exc)

        callers = [threading.Thread(target=concurrent_caller) for _ in range(8)]
        for t in callers:
            t.start()
        for t in callers:
            t.join(timeout=2.0)
            self.assertFalse(t.is_alive())

        # All 8 callers must have succeeded immediately WITHOUT waiting for release_refresh.
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 8)
        self.assertTrue(all(r == JWK_1 for r in results))
        self.assertEqual(len(fetch_calls), 1)

        release_refresh.set()
        t_refresh.join(timeout=2.0)
        self.assertEqual(refresher_errors, [])
        self.assertEqual(refresher_result, [JWK_1])
        self.assertFalse(provider._refresh_in_progress)
        self.assertGreater(provider._expires_at, time.monotonic())

    def test_rotated_kid_during_inflight_refresh_waits_and_succeeds(self):
        refresh_started = threading.Event()
        release_refresh = threading.Event()
        fetch_calls = []

        def slow_fetch(url, timeout, max_bytes):
            fetch_calls.append(url)
            refresh_started.set()
            release_refresh.wait(timeout=5.0)
            return {"keys": [JWK_1, JWK_2]}

        provider = self._make_provider(
            slow_fetch,
            cache_seconds=300.0,
            stale_grace_seconds=30.0,
            refresh_wait_seconds=2.0,
        )
        provider._jwks = {"keys": [JWK_1]}
        provider._expires_at = time.monotonic() - 1.0

        t1 = threading.Thread(target=lambda: provider.get_jwk(KID_1))
        t1.start()
        self.assertTrue(refresh_started.wait(timeout=2.0))

        waiter_result = []
        waiter_errors = []

        def wait_for_new_kid():
            try:
                waiter_result.append(provider.get_jwk(KID_2))
            except BaseException as exc:
                waiter_errors.append(exc)

        t2 = threading.Thread(target=wait_for_new_kid)
        t2.start()
        time.sleep(0.05)
        release_refresh.set()

        t1.join(timeout=2.0)
        t2.join(timeout=2.0)
        self.assertEqual(waiter_errors, [])
        self.assertEqual(waiter_result, [JWK_2])
        self.assertEqual(len(fetch_calls), 1)

    def test_cold_cache_concurrent_requests_coalesce_on_single_refresh(self):
        refresh_started = threading.Event()
        release_refresh = threading.Event()
        fetch_calls = []

        def slow_fetch(url, timeout, max_bytes):
            fetch_calls.append(url)
            refresh_started.set()
            release_refresh.wait(timeout=5.0)
            return {"keys": [JWK_1]}

        provider = self._make_provider(
            slow_fetch,
            cache_seconds=300.0,
            stale_grace_seconds=30.0,
            refresh_wait_seconds=2.0,
        )

        results = []
        errors = []

        def worker():
            try:
                results.append(provider.get_jwk(KID_1))
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(5)]
        for t in threads:
            t.start()
        self.assertTrue(refresh_started.wait(timeout=2.0))
        time.sleep(0.05)
        release_refresh.set()
        for t in threads:
            t.join(timeout=2.0)

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 5)
        self.assertTrue(all(r == JWK_1 for r in results))
        self.assertEqual(len(fetch_calls), 1)

    def test_past_stale_grace_period_strictly_fails_closed_on_wait_timeout(self):
        refresh_started = threading.Event()
        release_refresh = threading.Event()

        def stuck_fetch(url, timeout, max_bytes):
            refresh_started.set()
            release_refresh.wait(timeout=5.0)
            return {"keys": [JWK_1]}

        provider = self._make_provider(
            stuck_fetch,
            cache_seconds=300.0,
            stale_grace_seconds=5.0,
            refresh_wait_seconds=0.15,
        )
        # Expired 10s ago: strictly past the 5s stale grace period.
        provider._jwks = {"keys": [JWK_1]}
        provider._expires_at = time.monotonic() - 10.0

        t1 = threading.Thread(target=lambda: provider.get_jwk(KID_1))
        t1.start()
        try:
            self.assertTrue(refresh_started.wait(timeout=2.0))
            with self.assertRaises(JWKSFetchError) as caught:
                provider.get_jwk(KID_1)
            self.assertEqual(str(caught.exception), "JWKS refresh is already in progress")
            self.assertEqual(caught.exception.category, "dependency_unavailable")
        finally:
            release_refresh.set()
            t1.join(timeout=2.0)

    def test_inflight_refresh_failure_fails_closed_for_waiters(self):
        refresh_started = threading.Event()
        release_refresh = threading.Event()

        def failing_fetch(url, timeout, max_bytes):
            refresh_started.set()
            release_refresh.wait(timeout=5.0)
            raise RuntimeError("oidc upstream down")

        provider = self._make_provider(
            failing_fetch,
            cache_seconds=300.0,
            stale_grace_seconds=30.0,
            refresh_wait_seconds=2.0,
        )

        refresher_exc = []
        waiter_exc = []

        def run_refresher():
            try:
                provider.get_jwk(KID_1)
            except BaseException as exc:
                refresher_exc.append(exc)

        def run_waiter():
            try:
                provider.get_jwk(KID_1)
            except BaseException as exc:
                waiter_exc.append(exc)

        t1 = threading.Thread(target=run_refresher)
        t1.start()
        self.assertTrue(refresh_started.wait(timeout=2.0))

        t2 = threading.Thread(target=run_waiter)
        t2.start()
        time.sleep(0.05)
        release_refresh.set()

        t1.join(timeout=2.0)
        t2.join(timeout=2.0)

        self.assertEqual(len(refresher_exc), 1)
        self.assertIsInstance(refresher_exc[0], JWKSFetchError)
        self.assertEqual(len(waiter_exc), 1)
        self.assertIsInstance(waiter_exc[0], JWKSFetchError)
        self.assertEqual(str(waiter_exc[0]), "JWKS refresh is in backoff")
        self.assertEqual(waiter_exc[0].category, "dependency_unavailable")

    def test_unknown_kid_still_rejected_after_inflight_refresh(self):
        refresh_started = threading.Event()
        release_refresh = threading.Event()

        def slow_fetch(url, timeout, max_bytes):
            refresh_started.set()
            release_refresh.wait(timeout=5.0)
            return {"keys": [JWK_1]}

        provider = self._make_provider(
            slow_fetch,
            cache_seconds=300.0,
            stale_grace_seconds=30.0,
            refresh_wait_seconds=2.0,
        )
        provider._jwks = {"keys": [JWK_1]}
        provider._expires_at = time.monotonic() - 1.0

        t1 = threading.Thread(target=lambda: provider.get_jwk(KID_1))
        t1.start()
        self.assertTrue(refresh_started.wait(timeout=2.0))

        waiter_exc = []

        def query_unknown_kid():
            try:
                provider.get_jwk("unknown-attacker-kid")
            except BaseException as exc:
                waiter_exc.append(exc)

        t2 = threading.Thread(target=query_unknown_kid)
        t2.start()
        time.sleep(0.05)
        release_refresh.set()

        t1.join(timeout=2.0)
        t2.join(timeout=2.0)

        self.assertEqual(len(waiter_exc), 1)
        self.assertIsInstance(waiter_exc[0], AuthenticationError)
        self.assertNotIsInstance(waiter_exc[0], JWKSFetchError)
        self.assertEqual(str(waiter_exc[0]), "no matching RS256 signing key")


if __name__ == "__main__":
    unittest.main()
