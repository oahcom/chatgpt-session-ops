"""Concurrency isolation and N+1 query regression tests for chatgpt.job.wait and list_activity_jobs."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import threading
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

try:
    import mcp  # noqa: F401
except ImportError:
    mcp = None

import src.session_ops.mcp_server as mcp_server
from src.session_ops.authority import (
    Principal,
    PrincipalRecord,
    SecureWorkItemStore,
    StaticPrincipalDirectory,
)
from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient
from src.session_ops.deployment_asgi import DeploymentASGI
from src.session_ops.mcp_auth import AuthContext, JWTVerifier
from src.session_ops.mcp_server import (
    MCPToolService,
    _ResourceExhausted,
    _bounded_chatgpt_job_wait_workers,
    _run_chatgpt_job_wait,
    _submit_chatgpt_job_wait,
    build_mcp_server,
)


class ChatGPTJobWaitExecutorUnitTests(unittest.TestCase):
    def test_bounded_worker_env_clamping(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SO_MCP_CHATGPT_JOB_WAIT_WORKERS", None)
            self.assertEqual(_bounded_chatgpt_job_wait_workers(), 32)
        with patch.dict(os.environ, {"SO_MCP_CHATGPT_JOB_WAIT_WORKERS": "0"}):
            self.assertEqual(_bounded_chatgpt_job_wait_workers(), 1)
        with patch.dict(os.environ, {"SO_MCP_CHATGPT_JOB_WAIT_WORKERS": "999"}):
            self.assertEqual(_bounded_chatgpt_job_wait_workers(), 64)
        with patch.dict(os.environ, {"SO_MCP_CHATGPT_JOB_WAIT_WORKERS": "invalid"}):
            self.assertEqual(_bounded_chatgpt_job_wait_workers(), 32)
        with patch.dict(os.environ, {"SO_MCP_CHATGPT_JOB_WAIT_WORKERS": "12"}):
            self.assertEqual(_bounded_chatgpt_job_wait_workers(), 12)

    def test_bounded_capacity_fast_fails_on_exhaustion_and_releases(self):
        pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="test-job-wait")
        slots = threading.BoundedSemaphore(2)
        self.addCleanup(pool.shutdown, wait=True)

        started = threading.Barrier(2)
        release = threading.Event()

        def worker():
            started.wait(timeout=2.0)
            if not release.wait(2.0):
                raise TimeoutError("worker release timed out")
            return threading.current_thread().name

        with (
            patch.object(mcp_server, "_CHATGPT_JOB_WAIT_EXECUTOR", pool),
            patch.object(mcp_server, "_CHATGPT_JOB_WAIT_SLOTS", slots),
        ):
            f1 = _submit_chatgpt_job_wait(worker)
            f2 = _submit_chatgpt_job_wait(worker)
            with self.assertRaises(_ResourceExhausted):
                _submit_chatgpt_job_wait(lambda: "overflow")
            release.set()
            names = [f1.result(timeout=2.0), f2.result(timeout=2.0)]
            self.assertTrue(all(n.startswith("test-job-wait") for n in names))
            # Wait briefly for done callbacks to release semaphore slots.
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                if slots.acquire(blocking=False):
                    slots.release()
                    break
                time.sleep(0.005)
            else:
                self.fail("job wait semaphore slot was not released")
            f3 = _submit_chatgpt_job_wait(lambda: "reused")
            self.assertEqual(f3.result(timeout=2.0), "reused")

    def test_waiter_timeout_and_cancel_keep_slot_until_worker_exits(self):
        pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="test-job-wait-single")
        slots = threading.BoundedSemaphore(1)
        self.addCleanup(pool.shutdown, wait=True)

        async def run_case(mode: str):
            started = threading.Event()
            release = threading.Event()

            def worker():
                started.set()
                if not release.wait(2.0):
                    raise TimeoutError("worker release timed out")
                return "done"

            with (
                patch.object(mcp_server, "_CHATGPT_JOB_WAIT_EXECUTOR", pool),
                patch.object(mcp_server, "_CHATGPT_JOB_WAIT_SLOTS", slots),
            ):
                if mode == "timeout":
                    waiter = asyncio.create_task(_run_chatgpt_job_wait(worker, timeout=0.02))
                    self.assertTrue(await asyncio.to_thread(started.wait, 1.0))
                    with self.assertRaises(asyncio.TimeoutError):
                        await waiter
                else:
                    waiter = asyncio.create_task(_run_chatgpt_job_wait(worker, timeout=2.0))
                    self.assertTrue(await asyncio.to_thread(started.wait, 1.0))
                    waiter.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await waiter

                # Slot must remain occupied until the underlying worker exits.
                with self.assertRaises(_ResourceExhausted):
                    _submit_chatgpt_job_wait(lambda: "overflow")

                release.set()
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    if slots.acquire(blocking=False):
                        slots.release()
                        break
                    await asyncio.sleep(0.005)
                else:
                    self.fail("job wait slot was not released after worker exit")

                self.assertEqual(
                    await _run_chatgpt_job_wait(lambda: "after-release", timeout=1.0),
                    "after-release",
                )

        asyncio.run(run_case("timeout"))
        asyncio.run(run_case("cancel"))


@unittest.skipIf(mcp is None, "MCP SDK is not installed")
class ChatGPTJobWaitStarvationRegressionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)

        self.owner = Principal("tenant-a", "principal-a")
        self.store = SecureWorkItemStore(
            root / "session-ops.sqlite3",
            principal_directory=StaticPrincipalDirectory([
                PrincipalRecord("principal-a", "tenant-a"),
            ]),
        )
        self.store.initialize()

        self.wait_entered_lock = threading.Lock()
        self.wait_entered_count = 0
        self.all_waits_entered = threading.Event()
        self.release_waits = threading.Event()
        self.wait_threads: list[str] = []
        self.read_threads: dict[str, str] = {}
        self.expected_concurrent_waits = 12

        test_case = self

        class BlockingSessionOps:
            memory_adapter_command = None
            memory_capability_key = None
            memory_capability_signer = None
            memory_capability_enabled = False

            def enqueue(self, **kwargs):
                return {}

            def get_job(self, **kwargs):
                return {}

            def list_sessions(self, *, tenant_id, principal_id, page_size=25, cursor=None):
                test_case.read_threads["chatgpt.session.list"] = threading.current_thread().name
                return {"items": [], "next_cursor": None}

            def read_session(self, **kwargs):
                return {"messages": []}

            def list_activity_jobs(self, tenant_id, principal_id, **kwargs):
                test_case.read_threads["work_item.activity.list"] = threading.current_thread().name
                return {
                    "conversations": [],
                    "pending_conversation_jobs": [],
                    "omitted_counts": {"conversations": 0, "jobs": 0},
                    "truncated": False,
                    "as_of": "2026-12-12T00:00:00Z",
                }

            def wait_jobs(self, *, principal_id, tenant_id, job_ids, timeout_seconds=180, wait_mode="all", include_reply=True, wait_cursor=None):
                with test_case.wait_entered_lock:
                    test_case.wait_threads.append(threading.current_thread().name)
                    test_case.wait_entered_count += 1
                    if test_case.wait_entered_count >= test_case.expected_concurrent_waits:
                        test_case.all_waits_entered.set()
                if not test_case.release_waits.wait(timeout=5.0):
                    raise TimeoutError("blocking wait_jobs was not released")
                return {
                    "timed_out": False,
                    "wait_mode": wait_mode,
                    "elapsed_seconds": 0.01,
                    "jobs": [
                        {
                            "job_id": jid,
                            "operation": "session.send",
                            "status": "succeeded",
                            "terminal_version": 1,
                            "conversation_id": None,
                            "created_at": "2026-12-12T00:00:00Z",
                            "started_at": "2026-12-12T00:00:00Z",
                            "completed_at": "2026-12-12T00:00:00Z",
                            "result": None,
                            "error": None,
                            "outcome_unknown": False,
                        }
                        for jid in job_ids
                    ],
                    "wait_cursor": "cursor",
                    "next_poll_after_ms": 0,
                }

        self.session_ops = BlockingSessionOps()
        self.service = MCPToolService(self.store, session_ops=self.session_ops)
        self.verifier = JWTVerifier(
            issuer="https://issuer.example.test/realm",
            audience="https://session-ops.example.test/mcp",
            realm_namespace="session_ops",
        )
        self.mcp_app = build_mcp_server(self.service, self.verifier, stateless_http=True)

        def readiness_snapshot():
            test_case.read_threads["readyz"] = threading.current_thread().name
            return {
                "role": "gateway",
                "dispatcher": {"running": True, "consecutive_errors": 0, "last_loop_at": time.time()},
                "store": {"outbox": {"pending": 0, "oldest_pending_age_seconds": 0, "retry_exhausted": 0}},
                "worker": {"present": True, "stale": False},
            }

        self.deployment_app = DeploymentASGI(
            self.mcp_app,
            issuer="https://issuer.example.test/realm",
            audience="https://session-ops.example.test/mcp",
            readiness_snapshot=readiness_snapshot,
        )

    def _find_server(self):
        from mcp.server import Server

        inner = getattr(self.mcp_app, "inner", None)
        for route in getattr(inner, "routes", ()):
            for root in (getattr(route, "endpoint", None), getattr(route, "app", None)):
                manager = getattr(root, "session_manager", None)
                for attr in ("app", "_app"):
                    candidate = getattr(manager, attr, None)
                    if isinstance(candidate, Server):
                        return candidate
        raise AssertionError("Could not locate mcp.server.Server in build_mcp_server app")

    def test_twelve_blocked_job_waits_do_not_starve_readyz_or_local_reads(self):
        from mcp import types
        from mcp.server.context import ServerRequestContext

        server = self._find_server()
        call_handler = server.get_request_handler("tools/call").handler

        auth = AuthContext(
            self.owner,
            (
                "session_ops.work_item.read",
                "session_ops.session.read",
                "session_ops.chatgpt.session.read",
            ),
            "https://issuer.example.test/realm",
            "principal-a",
            "session_ops",
        )

        def make_ctx(req_id: str):
            req = SimpleNamespace(scope={"state": {"session_ops_auth": auth}}, headers={})
            return ServerRequestContext(
                session=None,
                lifespan_context=None,
                protocol_version="2025-11-25",
                method="tools/call",
                request_id=req_id,
                request=req,
            )

        async def call_readyz():
            messages = []

            async def receive():
                return {"type": "http.request", "body": b"", "more_body": False}

            async def send(message):
                messages.append(message)

            scope = {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "GET",
                "scheme": "https",
                "path": "/readyz",
                "raw_path": b"/readyz",
                "query_string": b"",
                "headers": [],
            }
            await self.deployment_app(scope, receive, send)
            status = next(m["status"] for m in messages if m["type"] == "http.response.start")
            body = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
            return status, json.loads(body.decode("utf-8"))

        async def scenario():
            loop = asyncio.get_running_loop()
            default_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="test-asyncio-default")
            loop.set_default_executor(default_pool)
            try:
                wait_tasks = []
                for idx in range(self.expected_concurrent_waits):
                    jid = "cgj_" + str(uuid.uuid4())
                    params = types.CallToolRequestParams(
                        name="chatgpt.job.wait",
                        arguments={"job_id": jid, "timeout_seconds": 30, "include_reply": False},
                    )
                    wait_tasks.append(
                        asyncio.create_task(call_handler(make_ctx(f"wait-{idx}"), params))
                    )

                # Wait until all 12 job.wait calls are actively blocking in their executor threads.
                # Note: wait on a tiny polling loop on the event loop so we do NOT consume a default_pool thread.
                entered_deadline = time.monotonic() + 3.0
                while not self.all_waits_entered.is_set():
                    if time.monotonic() > entered_deadline:
                        self.fail(
                            f"Only {self.wait_entered_count}/{self.expected_concurrent_waits} "
                            "chatgpt.job.wait calls entered blocking state"
                        )
                    await asyncio.sleep(0.01)

                # With 12 (>8) job.wait calls blocking simultaneously, /readyz and local reads
                # must still execute immediately on the default 8-thread executor.
                started_reads = time.monotonic()
                readyz_task = asyncio.create_task(call_readyz())
                activity_task = asyncio.create_task(
                    call_handler(
                        make_ctx("activity-1"),
                        types.CallToolRequestParams(name="work_item.activity.list", arguments={}),
                    )
                )
                sessions_task = asyncio.create_task(
                    call_handler(
                        make_ctx("sessions-1"),
                        types.CallToolRequestParams(name="chatgpt.session.list", arguments={}),
                    )
                )
                (readyz_status, readyz_body), activity_res, sessions_res = await asyncio.wait_for(
                    asyncio.gather(readyz_task, activity_task, sessions_task),
                    timeout=1.0,
                )
                reads_elapsed = time.monotonic() - started_reads

                self.assertEqual(readyz_status, 200)
                self.assertEqual(readyz_body["status"], "ready")
                self.assertFalse(activity_res.is_error)
                self.assertTrue(activity_res.structured_content["ok"])
                self.assertFalse(sessions_res.is_error)
                self.assertTrue(sessions_res.structured_content["ok"])
                self.assertLess(reads_elapsed, 0.5)

                # Verify thread pool isolation directly.
                self.assertEqual(len(self.wait_threads), self.expected_concurrent_waits)
                self.assertTrue(
                    all(t.startswith("session-ops-job-wait") for t in self.wait_threads),
                    f"Unexpected job.wait threads: {self.wait_threads}",
                )
                for op_name in ("readyz", "chatgpt.session.list"):
                    self.assertTrue(
                        self.read_threads[op_name].startswith("test-asyncio-default"),
                        f"Expected {op_name} on default pool, got {self.read_threads[op_name]}",
                    )
                self.assertTrue(
                    self.read_threads["work_item.activity.list"].startswith("session-ops-db"),
                    f"Expected work_item.activity.list on db pool, got {self.read_threads['work_item.activity.list']}",
                )

                self.release_waits.set()
                wait_results = await asyncio.wait_for(asyncio.gather(*wait_tasks), timeout=3.0)
                self.assertEqual(len(wait_results), self.expected_concurrent_waits)
                for res in wait_results:
                    self.assertFalse(res.is_error)
                    self.assertTrue(res.structured_content["ok"])
            finally:
                self.release_waits.set()
                default_pool.shutdown(wait=True)

        asyncio.run(scenario())


class ListActivityJobsQueryEfficiencyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.client = ChatGPTDirectClient.__new__(ChatGPTDirectClient)
        self.client.database_path = root / "jobs.sqlite3"
        self.client._db_lock = threading.RLock()
        with self.client._connect() as db:
            db.execute("""
                CREATE TABLE chatgpt_jobs (
                    job_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    principal_id TEXT NOT NULL,
                    operation TEXT NOT NULL,
                    status TEXT NOT NULL,
                    conversation_id TEXT,
                    created_at TEXT NOT NULL,
                    started_at TEXT,
                    completed_at TEXT,
                    outcome_unknown INTEGER NOT NULL DEFAULT 0
                )
            """)
            db.execute("""
                CREATE INDEX idx_chatgpt_jobs_owner_created
                ON chatgpt_jobs(tenant_id, principal_id, created_at DESC, job_id DESC)
            """)

    def _insert_job(
        self,
        *,
        job_id: str,
        conversation_id: str | None,
        status: str,
        created_at: str,
        outcome_unknown: int = 0,
    ):
        with self.client._connect() as db:
            db.execute(
                """
                INSERT INTO chatgpt_jobs(
                    job_id, tenant_id, principal_id, operation, status,
                    conversation_id, created_at, outcome_unknown
                ) VALUES (?, 'tenant-a', 'principal-a', 'session.send', ?, ?, ?, ?)
                """,
                (job_id, status, conversation_id, created_at, outcome_unknown),
            )

    def test_empty_table_returns_cleanly_without_empty_in_clause(self):
        result = self.client.list_activity_jobs("tenant-a", "principal-a")
        self.assertEqual(result["conversations"], [])
        self.assertEqual(result["pending_conversation_jobs"], [])
        self.assertEqual(result["omitted_counts"], {"conversations": 0, "jobs": 0})
        self.assertFalse(result["truncated"])

    def test_eliminates_n_plus_1_and_preserves_ordering_and_counts(self):
        base_time = datetime.now(timezone.utc)
        num_convs = 15
        jobs_per_conv = 5

        for conv_idx in range(num_convs):
            conv_id = f"conv-{conv_idx:02d}"
            # Insert 4 succeeded jobs and 1 older unresolved (outcome_unknown=1) job.
            for j in range(jobs_per_conv - 1):
                ts = (base_time - timedelta(minutes=conv_idx * 10 + j)).isoformat().replace("+00:00", "Z")
                self._insert_job(
                    job_id=f"cgj_ok_{conv_idx:02d}_{j}",
                    conversation_id=conv_id,
                    status="succeeded",
                    created_at=ts,
                    outcome_unknown=0,
                )
            unresolved_ts = (base_time - timedelta(days=2, minutes=conv_idx)).isoformat().replace("+00:00", "Z")
            self._insert_job(
                job_id=f"cgj_unres_{conv_idx:02d}",
                conversation_id=conv_id,
                status="failed",
                created_at=unresolved_ts,
                outcome_unknown=1,
            )

        for p in range(4):
            ts = (base_time - timedelta(minutes=p)).isoformat().replace("+00:00", "Z")
            self._insert_job(
                job_id=f"cgj_pending_{p}",
                conversation_id=None,
                status="queued" if p == 3 else "succeeded",
                created_at=ts,
            )

        executed_selects: list[str] = []
        real_connect = self.client._connect

        def traced_connect():
            conn = real_connect()
            conn.set_trace_callback(
                lambda sql: executed_selects.append(sql)
                if sql.lstrip().upper().startswith("SELECT")
                else None
            )
            return conn

        with patch.object(self.client, "_connect", side_effect=traced_connect):
            result = self.client.list_activity_jobs(
                "tenant-a",
                "principal-a",
                max_conversations=15,
                max_jobs_per_conversation=3,
            )

        # Constant query count (5 SELECTs), NOT 4 + 15 = 19 (N+1).
        self.assertLessEqual(
            len(executed_selects),
            5,
            f"Expected constant <=5 SELECT queries (no N+1), saw {len(executed_selects)}",
        )
        self.assertEqual(len(result["conversations"]), 15)
        self.assertEqual(
            [c["conversation_id"] for c in result["conversations"]],
            [f"conv-{i:02d}" for i in range(num_convs)],
        )
        for conv_idx, conv in enumerate(result["conversations"]):
            self.assertEqual(conv["total_job_count"], 5)
            self.assertEqual(conv["unresolved_job_count"], 1)
            self.assertEqual(len(conv["jobs"]), 3)
            # Unresolved job must rank first ahead of newer succeeded jobs.
            self.assertEqual(conv["jobs"][0]["job_id"], f"cgj_unres_{conv_idx:02d}")
            self.assertEqual(conv["jobs"][1]["job_id"], f"cgj_ok_{conv_idx:02d}_0")
            self.assertEqual(conv["jobs"][2]["job_id"], f"cgj_ok_{conv_idx:02d}_1")

        # Pending jobs: queued job (p=3) ranks first, followed by p=0, p=1.
        self.assertEqual(
            [j["job_id"] for j in result["pending_conversation_jobs"]],
            ["cgj_pending_3", "cgj_pending_0", "cgj_pending_1"],
        )
        # 15*2 omitted conversation jobs + 1 omitted pending job = 31.
        self.assertEqual(result["omitted_counts"], {"conversations": 0, "jobs": 31})
        self.assertTrue(result["truncated"])


if __name__ == "__main__":
    unittest.main()
