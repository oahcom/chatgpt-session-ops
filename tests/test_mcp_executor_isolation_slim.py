"""Slim concurrency-isolation tests for dedicated job.wait & fast-tool executors."""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch

import src.session_ops.mcp_server as mcp_server
import src.session_ops.mcp_server_pkg.executors as executors_mod
from src.session_ops.authority import Principal
from src.session_ops.mcp_auth import AuthContext, JWTVerifier
from src.session_ops.mcp_server import (
    MCPToolService,
    _ResourceExhausted,
    _bounded_chatgpt_job_wait_workers,
    _bounded_fast_tool_workers,
    _run_chatgpt_job_wait,
    _shutdown_executors,
    _submit_chatgpt_job_wait,
    build_mcp_server,
)

try:
    import mcp.types as mcp_types
    from mcp.server import Server
except ImportError:
    mcp_types = None
    Server = None


def _find_mcp_server(app):
    inner = getattr(app, "inner", None)
    for route in getattr(inner, "routes", ()):
        for holder in (getattr(route, "endpoint", None), getattr(route, "app", None)):
            sm = getattr(holder, "session_manager", None)
            for attr in ("app", "_app"):
                cand = getattr(sm, attr, None)
                if Server is not None and isinstance(cand, Server):
                    return cand
    raise AssertionError("Unable to locate MCP Server instance")


class _DummyRequest:
    def __init__(self, auth: AuthContext) -> None:
        self.scope = {"state": {"session_ops_auth": auth}}
        self.headers = {}


class TestMCPExecutorIsolationSlim(unittest.TestCase):
    def test_facade_exports_and_worker_env_clamping(self):
        for name in (
            "_CHATGPT_JOB_WAIT_EXECUTOR",
            "_CHATGPT_JOB_WAIT_SLOTS",
            "_CHATGPT_JOB_WAIT_WORKERS",
            "_FAST_TOOL_EXECUTOR",
            "_FAST_TOOL_WORKERS",
            "_bounded_chatgpt_job_wait_workers",
            "_bounded_fast_tool_workers",
            "_run_chatgpt_job_wait",
            "_submit_chatgpt_job_wait",
            "_shutdown_executors",
        ):
            self.assertTrue(hasattr(mcp_server, name), name)

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SO_MCP_CHATGPT_JOB_WAIT_WORKERS", None)
            os.environ.pop("SO_MCP_FAST_TOOL_WORKERS", None)
            self.assertEqual(_bounded_chatgpt_job_wait_workers(), 32)
            self.assertEqual(_bounded_fast_tool_workers(), 16)
        with patch.dict(os.environ, {"SO_MCP_CHATGPT_JOB_WAIT_WORKERS": "0", "SO_MCP_FAST_TOOL_WORKERS": "0"}):
            self.assertEqual(_bounded_chatgpt_job_wait_workers(), 1)
            self.assertEqual(_bounded_fast_tool_workers(), 1)
        with patch.dict(os.environ, {"SO_MCP_CHATGPT_JOB_WAIT_WORKERS": "999", "SO_MCP_FAST_TOOL_WORKERS": "999"}):
            self.assertEqual(_bounded_chatgpt_job_wait_workers(), 64)
            self.assertEqual(_bounded_fast_tool_workers(), 64)
        with patch.dict(os.environ, {"SO_MCP_CHATGPT_JOB_WAIT_WORKERS": "bad", "SO_MCP_FAST_TOOL_WORKERS": "bad"}):
            self.assertEqual(_bounded_chatgpt_job_wait_workers(), 32)
            self.assertEqual(_bounded_fast_tool_workers(), 16)

    def test_job_wait_bounded_fail_closed_and_slot_release(self):
        pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="test-wait")
        slots = threading.BoundedSemaphore(2)
        self.addCleanup(pool.shutdown, wait=True)
        barrier = threading.Barrier(2)
        release = threading.Event()

        def worker():
            barrier.wait(timeout=2.0)
            self.assertTrue(release.wait(2.0))
            return threading.current_thread().name

        with (
            patch.object(mcp_server, "_CHATGPT_JOB_WAIT_EXECUTOR", pool),
            patch.object(mcp_server, "_CHATGPT_JOB_WAIT_SLOTS", slots),
        ):
            f1 = _submit_chatgpt_job_wait(worker)
            f2 = _submit_chatgpt_job_wait(worker)
            with self.assertRaises(_ResourceExhausted):
                _submit_chatgpt_job_wait(lambda: "should-not-run")
            release.set()
            self.assertTrue(f1.result(timeout=2.0).startswith("test-wait"))
            self.assertTrue(f2.result(timeout=2.0).startswith("test-wait"))
            self.assertEqual(_submit_chatgpt_job_wait(lambda: "ok").result(timeout=2.0), "ok")

    def test_job_wait_submit_exception_releases_slot(self):
        slots = threading.BoundedSemaphore(1)

        class _BrokenPool:
            def submit(self, _fn):
                raise RuntimeError("pool down")

        with (
            patch.object(mcp_server, "_CHATGPT_JOB_WAIT_EXECUTOR", _BrokenPool()),
            patch.object(mcp_server, "_CHATGPT_JOB_WAIT_SLOTS", slots),
        ):
            with self.assertRaises(RuntimeError):
                _submit_chatgpt_job_wait(lambda: "x")
            self.assertTrue(slots.acquire(blocking=False))
            slots.release()

    def test_job_wait_timeout_shields_worker_and_releases_slot_on_completion(self):
        pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="test-shield")
        slots = threading.BoundedSemaphore(1)
        self.addCleanup(pool.shutdown, wait=True)
        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()

        def slow_worker():
            started.set()
            self.assertTrue(release.wait(2.0))
            finished.set()
            return "done"

        async def scenario():
            with (
                patch.object(mcp_server, "_CHATGPT_JOB_WAIT_EXECUTOR", pool),
                patch.object(mcp_server, "_CHATGPT_JOB_WAIT_SLOTS", slots),
            ):
                with self.assertRaises(asyncio.TimeoutError):
                    await _run_chatgpt_job_wait(slow_worker, timeout=0.05)
                self.assertTrue(started.wait(1.0))
                # Slot remains occupied while worker is still running (fail-closed)
                with self.assertRaises(_ResourceExhausted):
                    _submit_chatgpt_job_wait(lambda: "overflow")
                release.set()
                self.assertTrue(finished.wait(2.0))
                # Wait briefly for done-callback to release slot
                deadline = time.monotonic() + 1.0
                while time.monotonic() < deadline:
                    try:
                        res = await _run_chatgpt_job_wait(lambda: "recovered", timeout=1.0)
                        self.assertEqual(res, "recovered")
                        return
                    except _ResourceExhausted:
                        await asyncio.sleep(0.01)
                self.fail("slot was not released after shielded worker completed")

        asyncio.run(scenario())

    def test_shutdown_executors_covers_all_five_pools_idempotently(self):
        calls: list[tuple[str, bool, bool | None]] = []

        class _Pool:
            def __init__(self, name: str, *, legacy: bool = False):
                self.name = name
                self.legacy = legacy

            def shutdown(self, *, wait=True, **kwargs):
                if self.legacy and "cancel_futures" in kwargs:
                    raise TypeError("legacy")
                calls.append((self.name, wait, kwargs.get("cancel_futures")))

        p_wait = _Pool("wait")
        p_fast = _Pool("fast", legacy=True)
        p_read = _Pool("read")
        p_auth = _Pool("auth")
        p_db = _Pool("db")
        with (
            patch.object(mcp_server, "_CHATGPT_JOB_WAIT_EXECUTOR", p_wait),
            patch.object(mcp_server, "_FAST_TOOL_EXECUTOR", p_fast),
            patch.object(mcp_server, "_CHATGPT_READ_EXECUTOR", p_read),
            patch.object(mcp_server, "_AUTH_EXECUTOR", p_auth),
            patch.object(mcp_server, "_DB_EXECUTOR", p_db),
        ):
            _shutdown_executors(wait=False)
            self.assertEqual(
                calls,
                [
                    ("wait", False, True),
                    ("fast", False, None),
                    ("read", False, True),
                    ("auth", False, True),
                    ("db", False, True),
                ],
            )
            # Duplicate reference and None are safely deduplicated/skipped
            calls.clear()
            with patch.object(mcp_server, "_DB_EXECUTOR", p_wait), patch.object(mcp_server, "_AUTH_EXECUTOR", None):
                _shutdown_executors(wait=False)
                self.assertEqual([c[0] for c in calls], ["wait", "fast", "read"])
        self.assertTrue(callable(executors_mod._shutdown_executors))

    @unittest.skipIf(mcp_types is None, "mcp package not installed")
    def test_asgi_routes_job_wait_and_fast_tools_to_isolated_executors(self):
        wait_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="iso-wait")
        wait_slots = threading.BoundedSemaphore(1)
        fast_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="iso-fast")
        self.addCleanup(wait_pool.shutdown, wait=True)
        self.addCleanup(fast_pool.shutdown, wait=True)

        wait_started = threading.Event()
        release_wait = threading.Event()
        threads_seen: dict[str, str] = {}

        class _FakeService(MCPToolService):
            def __init__(self):
                self.work_item_submit_enabled = False
                self.events_store = None
                self.tool_timeout_seconds = 5.0
            def dispatch(self, tool_name, arguments, auth, *, request_id=None, **kwargs):
                threads_seen[tool_name] = threading.current_thread().name
                if tool_name == "chatgpt.job.wait":
                    wait_started.set()
                    release_wait.wait(timeout=2.0)
                    return {"ok": True, "request_id": request_id, "result": {"job_id": "j1", "status": "completed"}}
                return {"ok": True, "request_id": request_id, "result": {"sessions": []}}

        auth = AuthContext(
            principal=Principal(tenant_id="tenant-a", principal_id="principal-a"),
            scopes=("session_ops.chatgpt.read", "session_ops.chatgpt.write"),
            issuer="https://issuer.example.test",
            subject="sub-a",
            realm_namespace="test",
        )

        async def scenario():
            verifier = JWTVerifier.__new__(JWTVerifier)
            verifier.issuer = 'https://issuer.example.test'
            verifier.audience = 'https://session-ops.example.test/mcp'
            verifier.realm_namespace = 'test'
            app = build_mcp_server(_FakeService(), verifier)
            server = _find_mcp_server(app)
            handler = server.get_request_handler("tools/call").handler

            async def invoke(name: str, args: dict):
                ctx = SimpleNamespace(request=_DummyRequest(auth), request_id=f"req-{name}")
                params = mcp_types.CallToolRequestParams(name=name, arguments=args)
                res = await handler(ctx, params)
                return res.structured_content

            with (
                patch.object(mcp_server, "_CHATGPT_JOB_WAIT_EXECUTOR", wait_pool),
                patch.object(mcp_server, "_CHATGPT_JOB_WAIT_SLOTS", wait_slots),
                patch.object(mcp_server, "_FAST_TOOL_EXECUTOR", fast_pool),
            ):
                wait_task = asyncio.create_task(invoke("chatgpt.job.wait", {"job_id": "j1"}))
                self.assertTrue(await asyncio.to_thread(wait_started.wait, 2.0))
                # 2nd job.wait fails closed immediately with RESOURCE_EXHAUSTED
                overflow = await invoke("chatgpt.job.wait", {"job_id": "j2"})
                self.assertFalse(overflow["ok"])
                self.assertEqual(overflow["error"]["code"], "RESOURCE_EXHAUSTED")
                # Fast tool executes immediately on isolated fast-tool pool while job.wait is blocked
                fast_res = await asyncio.wait_for(invoke("chatgpt.session.list", {}), timeout=1.0)
                self.assertTrue(fast_res["ok"])
                release_wait.set()
                wait_res = await asyncio.wait_for(wait_task, timeout=2.0)
                self.assertTrue(wait_res["ok"])

        asyncio.run(scenario())
        self.assertTrue(threads_seen["chatgpt.job.wait"].startswith("iso-wait"), threads_seen)
        self.assertTrue(threads_seen["chatgpt.session.list"].startswith("iso-fast"), threads_seen)


if __name__ == "__main__":
    unittest.main()
