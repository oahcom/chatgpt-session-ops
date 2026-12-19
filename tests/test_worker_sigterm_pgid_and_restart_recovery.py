"""L0 real-subprocess tests for worker SIGTERM PGID reclamation and restart recovery."""

from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

if os.name == "posix":
    import fcntl


REPO_ROOT = Path(__file__).resolve().parents[1]
STARTUP_TIMEOUT_SEC = float(
    os.environ.get("SO_MCP_TEST_WORKER_STARTUP_TIMEOUT_SEC", "15.0")
)
SIGTERM_TIMEOUT_SEC = float(
    os.environ.get("SO_MCP_TEST_WORKER_SIGTERM_TIMEOUT_SEC", "15.0")
)
RECOVERY_TIMEOUT_SEC = float(
    os.environ.get("SO_MCP_TEST_WORKER_RECOVERY_TIMEOUT_SEC", "15.0")
)


def _is_flock_held(lock_path: Path) -> bool:
    if not lock_path.exists():
        return False
    fd = os.open(lock_path, os.O_RDWR)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def _kill_pgid_best_effort(pgid: int, sig: int = signal.SIGKILL) -> None:
    if pgid <= 0:
        return
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError:
        pass
    except OSError:
        pass


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _pgid_alive(pgid: int) -> bool:
    if pgid <= 0:
        return False
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


@unittest.skipUnless(os.name == "posix", "POSIX process-group signals and flock required")
class TestWorkerSigtermPgidAndRestartRecovery(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory(prefix="so_mcp_worker_l0_")
        self.root = Path(self._tmpdir.name)
        self.db_path = self.root / "session_ops.db"
        self.runtime_dir = self.root / "runtime"
        self.accounts_dir = self.root / "accounts"
        self.runtime_dir.mkdir(mode=0o700)
        self.accounts_dir.mkdir(mode=0o700)
        self.db_lock_path = Path(f"{self.db_path}.lock")
        self.runtime_lock_path = self.runtime_dir / ".chatgpt-direct-client.lock"
        self._tracked_pgids: list[int] = []
        self._tracked_procs: list[subprocess.Popen[str]] = []

    def tearDown(self) -> None:
        for pgid in self._tracked_pgids:
            _kill_pgid_best_effort(pgid, signal.SIGKILL)
        for proc in self._tracked_procs:
            if proc.poll() is None:
                _kill_pgid_best_effort(proc.pid, signal.SIGKILL)
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    pass
        self._tmpdir.cleanup()

    def _build_worker_env(self, *, shutdown_wait_sec: str = "2") -> dict[str, str]:
        env = dict(os.environ)
        for key in (
            "SO_MCP_EVENTS_DB",
            "SO_MCP_EVENTS_KEY_FILE",
            "SO_MCP_DISCOVERY_URL",
        ):
            env.pop(key, None)
        env.update(
            {
                "SO_MCP_ISSUER": "https://auth.example.test/realms/session-ops",
                "SO_MCP_AUDIENCE": "https://mcp.example.test/mcp",
                "SO_MCP_DB": str(self.db_path),
                "SO_MCP_TENANT_CLAIM": "tenant_id",
                "SO_MCP_ROLE": "worker",
                "SO_MCP_WORKER_SHUTDOWN_WAIT_SEC": shutdown_wait_sec,
                "SO_MCP_CHATGPT_WORKERS": "2",
                "CHATGPT_SESSION_OPS_ROOT": str(REPO_ROOT),
                "CHATGPT_SESSION_OPS_RUNTIME_DIR": str(self.runtime_dir),
                "CHATGPT_SESSION_OPS_ACCOUNTS_DIR": str(self.accounts_dir),
                "PYTHONPATH": str(REPO_ROOT),
                "PYTHONDONTWRITEBYTECODE": "1",
            }
        )
        return env

    def _spawn_worker(
        self,
        cmd: list[str],
        *,
        shutdown_wait_sec: str = "2",
    ) -> subprocess.Popen[str]:
        proc = subprocess.Popen(
            cmd,
            cwd=str(REPO_ROOT),
            env=self._build_worker_env(shutdown_wait_sec=shutdown_wait_sec),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        self._tracked_procs.append(proc)
        self._tracked_pgids.append(proc.pid)
        return proc

    def _wait_for_worker_locks(self, proc: subprocess.Popen[str]) -> None:
        deadline = time.monotonic() + STARTUP_TIMEOUT_SEC
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                stdout, stderr = proc.communicate(timeout=2.0)
                self.fail(
                    f"worker exited prematurely rc={proc.returncode}\n"
                    f"STDOUT:\n{stdout}\nSTDERR:\n{stderr}"
                )
            if _is_flock_held(self.db_lock_path) and _is_flock_held(self.runtime_lock_path):
                return
            time.sleep(0.05)
        stdout = ""
        stderr = ""
        if proc.poll() is not None:
            stdout, stderr = proc.communicate(timeout=2.0)
        self.fail(
            f"worker did not acquire both flock locks within {STARTUP_TIMEOUT_SEC}s "
            f"(db_lock={_is_flock_held(self.db_lock_path)}, "
            f"runtime_lock={_is_flock_held(self.runtime_lock_path)})\n"
            f"STDOUT:\n{stdout}\nSTDERR:\n{stderr}"
        )

    def _wait_for_session_create_schema(self) -> None:
        """Do not seed jobs until the worker's versioned schema migration commits."""
        deadline = time.monotonic() + STARTUP_TIMEOUT_SEC
        while time.monotonic() < deadline:
            try:
                with sqlite3.connect(self.db_path, timeout=0.2) as conn:
                    columns = {
                        row[1] for row in conn.execute("PRAGMA table_info(chatgpt_jobs)")
                    }
                    tables = {
                        row[0]
                        for row in conn.execute(
                            "SELECT name FROM sqlite_master WHERE type='table'"
                        )
                    }
                if (
                    "active_attempt_id" in columns
                    and "chatgpt_session_create_attempts" in tables
                    and "chatgpt_session_create_receipts" in tables
                ):
                    return
            except sqlite3.OperationalError:
                # The worker may still hold the schema migration transaction.
                pass
            time.sleep(0.05)
        self.fail("worker did not commit the session.create Attempt schema migration")

    def _assert_pgid_empty(self, pgid: int, label: str) -> None:
        deadline = time.monotonic() + SIGTERM_TIMEOUT_SEC
        while time.monotonic() < deadline:
            if not _pgid_alive(pgid):
                return
            time.sleep(0.05)
        self.fail(f"orphan process still alive in {label} pgid={pgid}")

    def _assert_pid_dead(self, pid: int, label: str) -> None:
        deadline = time.monotonic() + SIGTERM_TIMEOUT_SEC
        while time.monotonic() < deadline:
            if not _pid_alive(pid):
                return
            time.sleep(0.05)
        self.fail(f"orphan process still alive for {label} pid={pid}")

    def test_worker_sigterm_graceful_exit_reclaims_pgid_and_releases_locks(self) -> None:
        proc = self._spawn_worker(
            [sys.executable, str(REPO_ROOT / "scripts" / "run_mcp_server.py"), "--role", "worker"],
            shutdown_wait_sec="2",
        )
        self._wait_for_worker_locks(proc)

        os.killpg(proc.pid, signal.SIGTERM)
        rc = proc.wait(timeout=SIGTERM_TIMEOUT_SEC)
        stdout, stderr = proc.communicate(timeout=2.0)
        self.assertEqual(rc, 0, f"expected clean exit 0, got {rc}\nSTDOUT:\n{stdout}\nSTDERR:\n{stderr}")
        self._assert_pgid_empty(proc.pid, "worker")
        self.assertFalse(_is_flock_held(self.db_lock_path), "DB flock lock remained held after SIGTERM")
        self.assertFalse(_is_flock_held(self.runtime_lock_path), "runtime flock lock remained held after SIGTERM")

    def test_worker_busy_sigterm_timeout_reclaims_detached_child_pgid_zero_orphans(self) -> None:
        child_state_file = self.root / "detached_child_state.json"
        child_script = self.root / "busy_memory_adapter_child.py"
        child_script.write_text(
            textwrap.dedent(
                f"""\
                import json, os, subprocess, sys, time
                from pathlib import Path

                grandchild = subprocess.Popen(
                    [sys.executable, "-c", "import time; time.sleep(120)"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                state = {{
                    "child_pid": os.getpid(),
                    "child_pgid": os.getpgrp(),
                    "grandchild_pid": grandchild.pid,
                }}
                tmp = Path({str(child_state_file)!r} + ".tmp")
                tmp.write_text(json.dumps(state), encoding="utf-8")
                os.replace(tmp, {str(child_state_file)!r})
                time.sleep(120)
                """
            ),
            encoding="utf-8",
        )

        harness_script = self.root / "busy_worker_harness.py"
        harness_script.write_text(
            textwrap.dedent(
                f"""\
                import sys
                from scripts import run_mcp_server
                from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient
                from src.session_ops.memory_adapter_process import _run_bounded_process

                _orig_start = ChatGPTDirectClient.start

                def _start_with_busy_child(self):
                    _orig_start(self)
                    self._executor.submit(
                        _run_bounded_process,
                        [sys.executable, {str(child_script)!r}],
                        b"{{}}",
                        60.0,
                    )

                ChatGPTDirectClient.start = _start_with_busy_child
                sys.argv = ["run_mcp_server.py", "--role", "worker"]
                run_mcp_server.main()
                """
            ),
            encoding="utf-8",
        )

        proc = self._spawn_worker(
            [sys.executable, str(harness_script)],
            shutdown_wait_sec="1",
        )
        self._wait_for_worker_locks(proc)

        deadline = time.monotonic() + STARTUP_TIMEOUT_SEC
        while time.monotonic() < deadline and not child_state_file.exists():
            if proc.poll() is not None:
                stdout, stderr = proc.communicate(timeout=2.0)
                self.fail(
                    f"busy worker exited before spawning detached child rc={proc.returncode}\n"
                    f"STDOUT:\n{stdout}\nSTDERR:\n{stderr}"
                )
            time.sleep(0.05)
        self.assertTrue(child_state_file.exists(), "detached child did not report PID/PGID in time")

        child_state = json.loads(child_state_file.read_text(encoding="utf-8"))
        child_pid = int(child_state["child_pid"])
        child_pgid = int(child_state["child_pgid"])
        grandchild_pid = int(child_state["grandchild_pid"])
        self._tracked_pgids.append(child_pgid)

        self.assertNotEqual(child_pgid, proc.pid, "memory adapter child must run in its own session PGID")
        self.assertTrue(_pid_alive(child_pid), "detached child must be alive before SIGTERM")
        self.assertTrue(_pid_alive(grandchild_pid), "detached grandchild must be alive before SIGTERM")

        os.killpg(proc.pid, signal.SIGTERM)
        rc = proc.wait(timeout=SIGTERM_TIMEOUT_SEC)
        stdout, stderr = proc.communicate(timeout=2.0)
        self.assertEqual(rc, 0, f"expected bounded os._exit(0), got {rc}\nSTDOUT:\n{stdout}\nSTDERR:\n{stderr}")

        self._assert_pgid_empty(proc.pid, "worker")
        self._assert_pid_dead(child_pid, "detached memory adapter child")
        self._assert_pid_dead(grandchild_pid, "detached memory adapter grandchild")
        self._assert_pgid_empty(child_pgid, "detached child session")
        self.assertFalse(_is_flock_held(self.db_lock_path), "DB flock lock remained held after timeout exit")
        self.assertFalse(_is_flock_held(self.runtime_lock_path), "runtime flock lock remained held after timeout exit")

    def test_worker_busy_sigterm_and_restart_recovers_locks_and_sqlite_state(self) -> None:
        worker_cmd = [
            sys.executable,
            str(REPO_ROOT / "scripts" / "run_mcp_server.py"),
            "--role",
            "worker",
        ]

        # 1. Start Worker #1 and verify both process locks are held.
        worker1 = self._spawn_worker(worker_cmd, shutdown_wait_sec="2")
        self._wait_for_worker_locks(worker1)
        self._wait_for_session_create_schema()

        # 2. Seed busy in-flight + finalized-receipt + queued SQLite state while Worker #1 is live.
        now = "2026-12-18T14:00:00Z"
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        try:
            conn.execute(
                "INSERT INTO chatgpt_jobs("
                "job_id,tenant_id,principal_id,operation,idempotency_key,status,"
                "conversation_id,requested_account,created_at,started_at,outcome_unknown,arguments_json"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "job-inflight-send-1",
                    "tenant-a",
                    "principal-a",
                    "session.send",
                    "idem-inflight-1",
                    "running",
                    "conv-busy-1",
                    "acct-test-1",
                    now,
                    now,
                    0,
                    json.dumps({"prompt": "busy-turn"}),
                ),
            )
            conn.execute(
                "INSERT INTO chatgpt_jobs("
                "job_id,tenant_id,principal_id,operation,idempotency_key,status,"
                "requested_account,created_at,started_at,outcome_unknown,active_attempt_id,arguments_json"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "job-finalized-create-1",
                    "tenant-a",
                    "principal-a",
                    "session.create",
                    "idem-create-1",
                    "running",
                    "acct-test-1",
                    now,
                    now,
                    0,
                    "attempt-create-1",
                    json.dumps({"prompt": "create-turn"}),
                ),
            )
            conn.execute(
                "INSERT INTO chatgpt_session_create_attempts("
                "attempt_id,job_id,created_at"
                ") VALUES(?,?,?)",
                (
                    "attempt-create-1",
                    "job-finalized-create-1",
                    now,
                ),
            )
            conn.execute(
                "INSERT INTO chatgpt_session_create_receipts("
                "attempt_id,job_id,tenant_id,principal_id,requested_account,account,"
                "state,http_status,conversation_id,archive_path,archive_sha256,archive_size,created_at"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "attempt-create-1",
                    "job-finalized-create-1",
                    "tenant-a",
                    "principal-a",
                    "acct-test-1",
                    "acct-test-1",
                    "FINALIZED",
                    200,
                    "conv-recovered-1",
                    "/tmp/reply-12345678-000001.md",
                    "a" * 64,
                    128,
                    now,
                ),
            )
            conn.execute(
                "INSERT INTO chatgpt_jobs("
                "job_id,tenant_id,principal_id,operation,idempotency_key,status,"
                "conversation_id,requested_account,created_at,outcome_unknown,arguments_json"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "job-queued-send-1",
                    "tenant-a",
                    "principal-a",
                    "session.send",
                    "idem-queued-1",
                    "queued",
                    "conv-queued-1",
                    "acct-test-1",
                    now,
                    0,
                    json.dumps({"prompt": "queued-turn"}),
                ),
            )
            conn.commit()
        finally:
            conn.close()

        # 3. Interrupt Worker #1 with real SIGTERM and verify zero orphans + lock release.
        os.killpg(worker1.pid, signal.SIGTERM)
        rc1 = worker1.wait(timeout=SIGTERM_TIMEOUT_SEC)
        out1, err1 = worker1.communicate(timeout=2.0)
        self.assertEqual(rc1, 0, f"worker1 expected rc=0, got {rc1}\nSTDOUT:\n{out1}\nSTDERR:\n{err1}")
        self._assert_pgid_empty(worker1.pid, "worker1")
        self.assertFalse(_is_flock_held(self.db_lock_path))
        self.assertFalse(_is_flock_held(self.runtime_lock_path))

        # 4. Restart Worker #2 against the same SQLite DB & runtime dir.
        worker2 = self._spawn_worker(worker_cmd, shutdown_wait_sec="2")
        self._wait_for_worker_locks(worker2)

        # 5. Verify SQLite state recovery without stuck locks or duplicate dirty rows.
        deadline = time.monotonic() + RECOVERY_TIMEOUT_SEC
        rows_by_id: dict[str, dict[str, object]] = {}
        while time.monotonic() < deadline:
            ro = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=3.0)
            ro.row_factory = sqlite3.Row
            try:
                rows = ro.execute(
                    "SELECT job_id,status,outcome_unknown,error_json,conversation_id,resolved_account "
                    "FROM chatgpt_jobs ORDER BY job_id"
                ).fetchall()
            finally:
                ro.close()
            rows_by_id = {str(r["job_id"]): dict(r) for r in rows}
            if (
                len(rows) == 3
                and rows_by_id["job-inflight-send-1"]["status"] == "failed"
                and rows_by_id["job-finalized-create-1"]["status"] == "succeeded"
                and rows_by_id["job-queued-send-1"]["status"] != "queued"
            ):
                break
            time.sleep(0.05)

        self.assertEqual(len(rows_by_id), 3, f"expected exactly 3 jobs with zero duplicates: {rows_by_id}")

        inflight = rows_by_id["job-inflight-send-1"]
        self.assertEqual(inflight["status"], "failed")
        self.assertEqual(inflight["outcome_unknown"], 1)
        inflight_err = json.loads(str(inflight["error_json"] or "{}"))
        self.assertEqual(inflight_err.get("code"), "OUTCOME_UNKNOWN")

        finalized = rows_by_id["job-finalized-create-1"]
        self.assertEqual(finalized["status"], "succeeded")
        self.assertEqual(finalized["outcome_unknown"], 0)
        self.assertIsNone(finalized["error_json"])
        self.assertEqual(finalized["conversation_id"], "conv-recovered-1")
        self.assertEqual(finalized["resolved_account"], "acct-test-1")

        queued = rows_by_id["job-queued-send-1"]
        self.assertNotEqual(
            queued["status"],
            "queued",
            f"restarted worker did not pick up durable queued job: {queued}",
        )

        # 6. Verify Worker #2 remained healthy and shuts down cleanly on SIGTERM.
        self.assertIsNone(worker2.poll(), "worker2 crashed during startup recovery")
        os.killpg(worker2.pid, signal.SIGTERM)
        rc2 = worker2.wait(timeout=SIGTERM_TIMEOUT_SEC)
        out2, err2 = worker2.communicate(timeout=2.0)
        self.assertEqual(rc2, 0, f"worker2 expected rc=0, got {rc2}\nSTDOUT:\n{out2}\nSTDERR:\n{err2}")
        self._assert_pgid_empty(worker2.pid, "worker2")
        self.assertFalse(_is_flock_held(self.db_lock_path))
        self.assertFalse(_is_flock_held(self.runtime_lock_path))


if __name__ == "__main__":
    unittest.main()
