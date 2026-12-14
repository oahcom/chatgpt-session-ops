"""Real-subprocess SIGTERM, grandchild reaping, restart recovery, and failover tests.

Runs real worker subprocesses (`python -m scripts.run_mcp_server --role worker`)
against real loopback HTTP stub bridges. No mocks replace the worker process,
SIGTERM signal handling, process groups, or HTTP sockets.
"""

from __future__ import annotations

import hashlib
import http.server
import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from typing import Any

from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient
from src.session_ops.direct_client_pkg.gemini_transport import (
    spawn_managed_subprocess,
    terminate_process_group,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _list_pgid_pids(pgid: int) -> list[int]:
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return []
    found: list[int] = []
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        try:
            if os.getpgid(pid) == pgid:
                found.append(pid)
        except (ProcessLookupError, PermissionError, OSError):
            continue
    return found


class _StubBridgeServer:
    """Real loopback HTTP bridge stub controllable per test."""

    def __init__(self, handler_fn) -> None:
        self._handler_fn = handler_fn
        self.post_count = 0
        self.health_count = 0
        self._lock = threading.Lock()
        outer = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path == "/health":
                    with outer._lock:
                        outer.health_count += 1
                    body = json.dumps(
                        {"ok": True, "idleClients": 2, "inFlight": 0, "maxConcurrency": 2}
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length > 0 else b"{}"
                with outer._lock:
                    outer.post_count += 1
                    call_num = outer.post_count
                status, payload = outer._handler_fn(call_num, json.loads(raw.decode("utf-8")))
                body = json.dumps(payload).encode("utf-8")
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self._server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


@unittest.skipIf(os.name == "nt", "POSIX real-process SIGTERM and process-group test")
class GeminiWorkerRealSubprocessTestCase(unittest.TestCase):
    def _prepare_env(self, tmp_dir: Path, *, nodes: str, extra: dict[str, str] | None = None) -> tuple[Path, dict[str, str]]:
        db_dir = tmp_dir / "db"
        runtime_dir = tmp_dir / "runtime"
        accounts_dir = tmp_dir / "accounts"
        for d in (db_dir, runtime_dir, accounts_dir):
            d.mkdir(parents=True, exist_ok=True)
            os.chmod(d, 0o700)
        db_path = db_dir / "work-items.sqlite3"
        env = os.environ.copy()
        env.update(
            {
                "PYTHONPATH": str(REPO_ROOT),
                "PYTHONUNBUFFERED": "1",
                "SO_MCP_ROLE": "worker",
                "SO_MCP_DB": str(db_path),
                "SO_MCP_ISSUER": "https://issuer.test/realms/so-mcp",
                "SO_MCP_AUDIENCE": "https://issuer.test/so-mcp",
                "SO_MCP_TENANT_CLAIM": "tenant_id",
                "SO_MCP_HOST": "127.0.0.1",
                "SO_MCP_PORT": "8791",
                "CHATGPT_SESSION_OPS_ROOT": str(REPO_ROOT),
                "CHATGPT_SESSION_OPS_ACCOUNTS_DIR": str(accounts_dir),
                "CHATGPT_SESSION_OPS_RUNTIME_DIR": str(runtime_dir),
                "SO_MCP_CHATGPT_WORKERS": "2",
                "SO_MCP_GEMINI_ENABLED": "1",
                "SO_MCP_GEMINI_NODES": nodes,
                "SO_MCP_GEMINI_MAX_WORKERS": "2",
                "SO_MCP_GEMINI_MAX_QUEUE_SIZE": "16",
                "SO_MCP_GEMINI_CONNECT_TIMEOUT_SEC": "2",
                "SO_MCP_GEMINI_FIRST_BYTE_TIMEOUT_SEC": "15",
                "SO_MCP_GEMINI_TOTAL_TIMEOUT_SEC": "60",
                "SO_MCP_GEMINI_HEALTH_INTERVAL_SEC": "5",
                "SO_MCP_GEMINI_CB_FAILURE_THRESHOLD": "2",
                "SO_MCP_GEMINI_CB_COOLDOWN_SEC": "30",
                "SO_MCP_WORKER_SHUTDOWN_WAIT_SEC": "5",
            }
        )
        if extra:
            env.update(extra)
        return db_path, env

    def _spawn_worker(self, env: dict[str, str]) -> subprocess.Popen[bytes]:
        return subprocess.Popen(
            [sys.executable, "-m", "scripts.run_mcp_server", "--role", "worker"],
            cwd=str(REPO_ROOT),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

    def _wait_worker_ready(self, db_path: Path, pid: int, timeout_sec: float = 15.0) -> None:
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            if db_path.is_file():
                try:
                    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
                    row = conn.execute(
                        "SELECT pid FROM chatgpt_worker_heartbeat WHERE pid=?",
                        (pid,),
                    ).fetchone()
                    conn.close()
                    if row is not None:
                        return
                except sqlite3.Error:
                    pass
            time.sleep(0.1)
        raise AssertionError(f"worker pid={pid} did not publish heartbeat within {timeout_sec}s")

    def _enqueue_via_gateway(self, db_path: Path, env: dict[str, str], *, prompt: str, routing_policy: str = "gemini_only") -> str:
        old = {k: os.environ.get(k) for k in env}
        try:
            os.environ.update(env)
            client = ChatGPTDirectClient.from_env(str(db_path), execution_mode="gateway")
            sub = client.enqueue(
                principal_id="ci-tester",
                tenant_id="ci",
                operation="session.create",
                arguments={
                    "account": "auto",
                    "provider": "gemini",
                    "routing_policy": routing_policy,
                    "prompt": prompt,
                },
                idempotency_key=str(uuid.uuid4()),
            )
            return sub["job_id"]
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def _wait_job_terminal(self, db_path: Path, job_id: str, timeout_sec: float = 20.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM chatgpt_jobs WHERE job_id=?", (job_id,)).fetchone()
            conn.close()
            if row and row["status"] in ("succeeded", "failed"):
                return dict(row)
            time.sleep(0.1)
        raise AssertionError(f"job {job_id} did not reach terminal state within {timeout_sec}s")

    def test_sigterm_interrupts_inflight_post_and_blocks_duplicate_post(self) -> None:
        post_started = threading.Event()
        release_stub = threading.Event()

        def _handler(_call_num: int, _payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            post_started.set()
            release_stub.wait(timeout=30.0)
            return 200, {"ok": True, "chatId": "c1", "reply": "late reply"}

        stub = _StubBridgeServer(_handler)
        proc1 = proc2 = None
        try:
            with tempfile.TemporaryDirectory() as tmp:
                db_path, env = self._prepare_env(Path(tmp), nodes=f"{stub.url}|100|1")
                proc1 = self._spawn_worker(env)
                pgid1 = os.getpgid(proc1.pid)
                self._wait_worker_ready(db_path, proc1.pid)

                job_id = self._enqueue_via_gateway(db_path, env, prompt="slow-inflight-test")
                self.assertTrue(post_started.wait(timeout=10.0), "stub did not receive POST")

                t0 = time.monotonic()
                os.kill(proc1.pid, signal.SIGTERM)
                rc = proc1.wait(timeout=8.0)
                elapsed = time.monotonic() - t0
                self.assertEqual(rc, 0)
                self.assertLess(elapsed, 10.0, f"SIGTERM drain too slow: {elapsed:.2f}s")
                self.assertEqual(_list_pgid_pids(pgid1), [])

                row = self._wait_job_terminal(db_path, job_id, timeout_sec=5.0)
                self.assertEqual(row["status"], "failed")
                self.assertEqual(row["outcome_unknown"], 1)

                # Restart a second real worker and verify zero duplicate POSTs.
                release_stub.set()
                proc2 = self._spawn_worker(env)
                self._wait_worker_ready(db_path, proc2.pid)
                time.sleep(1.2)
                os.kill(proc2.pid, signal.SIGTERM)
                proc2.wait(timeout=8.0)
                self.assertEqual(stub.post_count, 1)
        finally:
            release_stub.set()
            for p in (proc1, proc2):
                if p is not None and p.poll() is None:
                    terminate_process_group(p)
            stub.close()

    def test_sigterm_requeues_queued_job_and_resumes_after_restart(self) -> None:
        first_started = threading.Event()
        release_first = threading.Event()

        def _handler(call_num: int, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            if call_num == 1:
                first_started.set()
                release_first.wait(timeout=30.0)
                return 200, {"ok": True, "chatId": "c1", "reply": "late-1"}
            return 200, {"ok": True, "chatId": "c2", "reply": f"ok:{payload.get('prompt')}"}

        stub = _StubBridgeServer(_handler)
        proc1 = proc2 = None
        try:
            with tempfile.TemporaryDirectory() as tmp:
                # 2 worker threads with node concurrency=1: Job A occupies the
                # sole node slot in-flight while Job B is CLAIMED by worker #2
                # and waits pre-submit for capacity, exercising _requeue_interrupted_pre_submit_job
                # and proving prompt_path survives + attempt_seq increments cleanly on restart.
                db_path, env = self._prepare_env(
                    Path(tmp),
                    nodes=f"{stub.url}|100|1",
                    extra={"SO_MCP_GEMINI_MAX_WORKERS": "2"},
                )
                proc1 = self._spawn_worker(env)
                self._wait_worker_ready(db_path, proc1.pid)

                job_a = self._enqueue_via_gateway(db_path, env, prompt="job-A-inflight")
                self.assertTrue(first_started.wait(timeout=10.0))
                job_b = self._enqueue_via_gateway(db_path, env, prompt="job-B-claimed-presubmit")
                # Wait until Job B is actively claimed ('running') before SIGTERM.
                claim_deadline = time.monotonic() + 8.0
                while time.monotonic() < claim_deadline:
                    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
                    st = conn.execute("SELECT status FROM chatgpt_jobs WHERE job_id=?", (job_b,)).fetchone()
                    conn.close()
                    if st and st[0] == "running":
                        break
                    time.sleep(0.05)

                os.kill(proc1.pid, signal.SIGTERM)
                self.assertEqual(proc1.wait(timeout=8.0), 0)

                row_a = self._wait_job_terminal(db_path, job_a, timeout_sec=5.0)
                self.assertEqual(row_a["status"], "failed")
                self.assertEqual(row_a["outcome_unknown"], 1)

                # Job B must be back in 'queued' with its original prompt_path intact.
                conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
                conn.row_factory = sqlite3.Row
                jb_mid = conn.execute("SELECT status, prompt_path FROM chatgpt_jobs WHERE job_id=?", (job_b,)).fetchone()
                conn.close()
                self.assertEqual(jb_mid["status"], "queued")
                self.assertTrue(jb_mid["prompt_path"] and Path(jb_mid["prompt_path"]).is_file())

                # Restart worker: Job B must resume and finalize with original prompt & archive SHA-256.
                release_first.set()
                proc2 = self._spawn_worker(env)
                self._wait_worker_ready(db_path, proc2.pid)
                row_b = self._wait_job_terminal(db_path, job_b, timeout_sec=15.0)
                self.assertEqual(row_b["status"], "succeeded")
                res_b = json.loads(row_b["result_json"])
                arch = Path(res_b["archive_path"])
                self.assertTrue(arch.is_file())
                self.assertEqual(
                    hashlib.sha256(arch.read_bytes()).hexdigest(),
                    res_b["archive_sha256"],
                )
                self.assertIn("ok:job-B-claimed-presubmit", arch.read_text(encoding="utf-8"))
                self.assertEqual(stub.post_count, 2)

                os.kill(proc2.pid, signal.SIGTERM)
                self.assertEqual(proc2.wait(timeout=8.0), 0)
        finally:
            release_first.set()
            for p in (proc1, proc2):
                if p is not None and p.poll() is None:
                    terminate_process_group(p)
            stub.close()

    def test_sigterm_reaps_grandchild_process_group(self) -> None:
        # Spawn a real child that forks a real grandchild sleeping 60s.
        script = (
            "import subprocess, sys, time; "
            "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
            "print(gc.pid, flush=True); "
            "time.sleep(60)"
        )
        proc = spawn_managed_subprocess([sys.executable, "-c", script])
        try:
            line = proc.stdout.readline().decode("utf-8").strip() if proc.stdout else ""
            self.assertTrue(line.isdigit(), f"expected grandchild pid, got {line!r}")
            grandchild_pid = int(line)
            pgid = os.getpgid(proc.pid)
            self.assertIn(grandchild_pid, _list_pgid_pids(pgid))

            terminate_process_group(proc, grace_seconds=1.0)
            reap_deadline = time.monotonic() + 3.0
            while time.monotonic() < reap_deadline and _list_pgid_pids(pgid):
                time.sleep(0.05)
            self.assertEqual(_list_pgid_pids(pgid), [])
        finally:
            terminate_process_group(proc, grace_seconds=0.5)
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None:
                    pipe.close()

    def test_pre_submit_503_429_failover_and_circuit_breaker(self) -> None:
        primary_calls = {"n": 0}

        def _primary(_call_num: int, _payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            primary_calls["n"] += 1
            if primary_calls["n"] == 1:
                return 503, {"ok": False, "errorCode": "GEMINI_NO_HEALTHY_SLOTS", "preSubmit": True}
            return 429, {"ok": False, "errorCode": "GEMINI_BRIDGE_OVERLOADED", "preSubmit": True}

        def _backup(_call_num: int, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            return 200, {"ok": True, "chatId": "bak-1", "reply": f"backup:{payload.get('prompt')}"}

        primary = _StubBridgeServer(_primary)
        backup = _StubBridgeServer(_backup)
        proc = None
        try:
            with tempfile.TemporaryDirectory() as tmp:
                db_path, env = self._prepare_env(
                    Path(tmp),
                    nodes=f"{primary.url}|100|2,{backup.url}|20|2",
                    extra={"SO_MCP_GEMINI_CB_FAILURE_THRESHOLD": "2"},
                )
                proc = self._spawn_worker(env)
                self._wait_worker_ready(db_path, proc.pid)

                # First 2 jobs hit primary (503 then 429) and fail over to backup; primary CB opens.
                for idx in range(3):
                    jid = self._enqueue_via_gateway(db_path, env, prompt=f"failover-{idx}")
                    row = self._wait_job_terminal(db_path, jid, timeout_sec=15.0)
                    self.assertEqual(row["status"], "succeeded")
                    res = json.loads(row["result_json"])
                    self.assertEqual(res["node_url"], backup.url)

                # 3rd job must bypass OPEN primary completely (primary post_count stays 2).
                self.assertEqual(primary.post_count, 2)
                self.assertEqual(backup.post_count, 3)

                os.kill(proc.pid, signal.SIGTERM)
                self.assertEqual(proc.wait(timeout=8.0), 0)
        finally:
            if proc is not None and proc.poll() is None:
                terminate_process_group(proc)
            primary.close()
            backup.close()

    def test_post_started_timeout_never_fails_over_to_backup(self) -> None:
        release = threading.Event()

        def _hang(_call_num: int, _payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            release.wait(timeout=30.0)
            return 200, {"ok": True, "chatId": "late", "reply": "too late"}

        def _backup(_call_num: int, _payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            return 200, {"ok": True, "chatId": "bak", "reply": "must not be called"}

        primary = _StubBridgeServer(_hang)
        backup = _StubBridgeServer(_backup)
        proc = None
        try:
            with tempfile.TemporaryDirectory() as tmp:
                db_path, env = self._prepare_env(
                    Path(tmp),
                    nodes=f"{primary.url}|100|1,{backup.url}|20|1",
                    extra={"SO_MCP_GEMINI_FIRST_BYTE_TIMEOUT_SEC": "5"},
                )
                proc = self._spawn_worker(env)
                self._wait_worker_ready(db_path, proc.pid)

                jid = self._enqueue_via_gateway(
                    db_path, env, prompt="post-started-hang", routing_policy="gemini_first"
                )
                row = self._wait_job_terminal(db_path, jid, timeout_sec=15.0)
                self.assertEqual(row["status"], "failed")
                self.assertEqual(row["outcome_unknown"], 1)
                self.assertEqual(primary.post_count, 1)
                self.assertEqual(backup.post_count, 0)

                os.kill(proc.pid, signal.SIGTERM)
                self.assertEqual(proc.wait(timeout=8.0), 0)
        finally:
            release.set()
            if proc is not None and proc.poll() is None:
                terminate_process_group(proc)
            primary.close()
            backup.close()


if __name__ == "__main__":
    unittest.main()
