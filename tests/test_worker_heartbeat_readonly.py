from __future__ import annotations

import asyncio
import errno
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient
from src.session_ops.deployment_asgi import DeploymentASGI


class _NoopASGI:
    async def __call__(self, scope, receive, send):
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send({"type": "http.response.body", "body": b"{}"})


def _call_readyz(app: DeploymentASGI) -> tuple[int, dict]:
    sent: list[dict] = []

    async def _run():
        async def _receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def _send(message):
            sent.append(message)

        await app(
            {
                "type": "http",
                "method": "GET",
                "path": "/readyz",
                "query_string": b"require_worker=1",
                "headers": [],
            },
            _receive,
            _send,
        )

    asyncio.run(_run())
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    body = b"".join(
        m.get("body", b"") for m in sent if m["type"] == "http.response.body"
    )
    return status, json.loads(body.decode("utf-8"))


class WorkerHeartbeatReadonlyTests(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.root = Path(self._tmpdir.name)
        self.db_path = self.root / "so_mcp.sqlite3"
        self.accounts_dir = self.root / "accounts"
        self.accounts_dir.mkdir(mode=0o700)
        self.runtime_dir = self.root / "runtime"
        self.runtime_dir.mkdir(mode=0o700)

    def _make_client(self, *, execution_mode: str = "gateway") -> ChatGPTDirectClient:
        client = ChatGPTDirectClient(
            self.db_path,
            repository_root=self.root,
            accounts_dir=self.accounts_dir,
            runtime_dir=self.runtime_dir,
            execution_mode=execution_mode,
            enable_async_harvest=False,
        )
        self.addCleanup(client.stop)
        return client

    def test_connect_readonly_enforces_query_only_and_no_filesystem_side_effects(self):
        worker = self._make_client(execution_mode="worker")
        gateway = self._make_client(execution_mode="gateway")
        worker._record_worker_heartbeat(force=True)

        with (
            mock.patch(
                "src.session_ops.direct_client_pkg.lifecycle_runtime.prepare_private_sqlite_path"
            ) as prepare_path,
            mock.patch(
                "src.session_ops.direct_client_pkg.lifecycle_runtime.secure_sqlite_artifacts"
            ) as secure_artifacts,
            mock.patch("os.chmod") as chmod,
        ):
            snapshot = gateway.worker_heartbeat_snapshot()
            self.assertTrue(snapshot["present"])
            self.assertFalse(snapshot["stale"])

            with gateway._connect_readonly() as conn:
                self.assertEqual(conn.execute("PRAGMA query_only").fetchone()[0], 1)
                self.assertEqual(conn.execute("PRAGMA busy_timeout").fetchone()[0], 500)
                with self.assertRaises(sqlite3.OperationalError):
                    conn.execute(
                        "DELETE FROM chatgpt_worker_heartbeat WHERE worker_role = 'worker'"
                    )

        prepare_path.assert_not_called()
        secure_artifacts.assert_not_called()
        chmod.assert_not_called()

    def test_connect_readonly_rejects_invalid_timeout_values(self):
        gateway = self._make_client(execution_mode="gateway")
        for invalid in (True, False, 0, -0.1, 1.5, float("nan"), float("inf"), "0.5"):
            with self.subTest(timeout_seconds=invalid):
                with self.assertRaises(ValueError):
                    with gateway._connect_readonly(timeout_seconds=invalid):  # type: ignore[arg-type]
                        pass

    def test_worker_heartbeat_snapshot_missing_db_fails_closed_without_creating_files(self):
        missing_db = self.root / "subdir #1" / "missing db?.sqlite3"
        client = ChatGPTDirectClient.__new__(ChatGPTDirectClient)
        client.database_path = missing_db

        with (
            mock.patch(
                "src.session_ops.direct_client_pkg.lifecycle_runtime.prepare_private_sqlite_path"
            ) as prepare_path,
            mock.patch(
                "src.session_ops.direct_client_pkg.lifecycle_runtime.secure_sqlite_artifacts"
            ) as secure_artifacts,
        ):
            with self.assertRaises(sqlite3.OperationalError):
                client.worker_heartbeat_snapshot()

        prepare_path.assert_not_called()
        secure_artifacts.assert_not_called()
        self.assertFalse(missing_db.exists())
        self.assertFalse(missing_db.parent.exists())
        self.assertFalse(Path(f"{missing_db}-wal").exists())
        self.assertFalse(Path(f"{missing_db}-shm").exists())

    def test_worker_heartbeat_snapshot_uninitialized_db_fails_closed(self):
        empty_db = self.root / "uninitialized.sqlite3"
        with sqlite3.connect(str(empty_db)) as conn:
            conn.execute("CREATE TABLE unrelated (id INTEGER PRIMARY KEY)")

        client = ChatGPTDirectClient.__new__(ChatGPTDirectClient)
        client.database_path = empty_db

        with self.assertRaises(sqlite3.OperationalError):
            client.worker_heartbeat_snapshot()

    def test_worker_heartbeat_snapshot_wal_missing_shm_fails_closed_without_creating_shm(self):
        worker = self._make_client(execution_mode="worker")
        worker._record_worker_heartbeat(force=True)

        copied_dir = self.root / "wal-missing-shm"
        copied_dir.mkdir(mode=0o700)
        copied_db = copied_dir / "so_mcp.sqlite3"

        # Keep a WAL connection open while copying db + -wal so an uncheckpointed
        # -wal file exists without a -shm sidecar in the destination directory.
        with sqlite3.connect(str(self.db_path), isolation_level=None) as wal_conn:
            self.assertEqual(
                str(wal_conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]).lower(),
                "wal",
            )
            wal_conn.execute("BEGIN IMMEDIATE")
            wal_conn.execute(
                "UPDATE chatgpt_worker_heartbeat SET loop_seq = loop_seq + 1"
            )
            wal_conn.execute("COMMIT")
            shutil.copy2(self.db_path, copied_db)
            shutil.copy2(f"{self.db_path}-wal", f"{copied_db}-wal")

        before_files = sorted(p.name for p in copied_dir.iterdir())
        self.assertEqual(before_files, ["so_mcp.sqlite3", "so_mcp.sqlite3-wal"])

        client = ChatGPTDirectClient.__new__(ChatGPTDirectClient)
        client.database_path = copied_db

        with self.assertRaises(sqlite3.OperationalError):
            client.worker_heartbeat_snapshot()

        after_files = sorted(p.name for p in copied_dir.iterdir())
        self.assertEqual(after_files, before_files)
        self.assertFalse(Path(f"{copied_db}-shm").exists())

        # A symlinked -shm sidecar must also fail closed without being followed.
        decoy = copied_dir / "decoy.shm"
        decoy.write_bytes(b"\x00" * 32)
        os.symlink(decoy, f"{copied_db}-shm")
        with self.assertRaises(sqlite3.OperationalError):
            client.worker_heartbeat_snapshot()
        os.unlink(f"{copied_db}-shm")

        # A FIFO at the -shm path must fail closed promptly (never block on open).
        if hasattr(os, "mkfifo"):
            os.mkfifo(f"{copied_db}-shm", 0o600)
            started = time.monotonic()
            with self.assertRaises(sqlite3.OperationalError):
                client.worker_heartbeat_snapshot()
            elapsed = time.monotonic() - started
            self.assertLess(elapsed, 0.5)

    def test_worker_heartbeat_snapshot_bounded_return_under_exclusive_lock(self):
        worker = self._make_client(execution_mode="worker")
        gateway = self._make_client(execution_mode="gateway")
        worker._record_worker_heartbeat(force=True)

        # Switch this test DB to DELETE journal mode so a real BEGIN EXCLUSIVE
        # write transaction blocks concurrent readers deterministically across SQLite builds.
        with sqlite3.connect(str(self.db_path), isolation_level=None) as setup_conn:
            mode = setup_conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0]
            self.assertEqual(str(mode).lower(), "delete")

        before_files = sorted(p.name for p in self.root.iterdir())
        lock_acquired = threading.Event()
        release_lock = threading.Event()
        holder_errors: list[BaseException] = []

        def _hold_exclusive_lock():
            conn = sqlite3.connect(str(self.db_path), isolation_level=None, timeout=5.0)
            try:
                conn.execute("BEGIN EXCLUSIVE")
                conn.execute(
                    "UPDATE chatgpt_worker_heartbeat SET loop_seq = loop_seq + 1"
                )
                lock_acquired.set()
                release_lock.wait(timeout=10.0)
            except BaseException as exc:
                holder_errors.append(exc)
                lock_acquired.set()
            finally:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                conn.close()

        holder = threading.Thread(target=_hold_exclusive_lock, daemon=True)
        holder.start()
        try:
            self.assertTrue(lock_acquired.wait(timeout=5.0))
            self.assertEqual(holder_errors, [])

            started = time.monotonic()
            with self.assertRaises(sqlite3.OperationalError) as ctx:
                gateway.worker_heartbeat_snapshot()
            elapsed = time.monotonic() - started

            self.assertRegex(str(ctx.exception).lower(), r"locked|busy")
            self.assertGreaterEqual(elapsed, 0.35)
            self.assertLess(elapsed, 2.5)

            app = DeploymentASGI(
                _NoopASGI(),
                issuer="https://issuer.example/realms/test",
                audience="so-mcp",
                readiness_snapshot=lambda: {
                    "role": "gateway",
                    "worker": gateway.worker_heartbeat_snapshot(),
                },
            )
            readyz_started = time.monotonic()
            status, body = _call_readyz(app)
            readyz_elapsed = time.monotonic() - readyz_started

            self.assertEqual(status, 503)
            self.assertEqual(body["status"], "degraded")
            self.assertEqual(body["events"]["snapshot"], "unavailable")
            self.assertLess(readyz_elapsed, 2.5)
        finally:
            release_lock.set()
            holder.join(timeout=5.0)

        after_files = sorted(p.name for p in self.root.iterdir())
        self.assertEqual(before_files, after_files)
        # Once the exclusive lock is released, the heartbeat snapshot recovers immediately.
        recovered = gateway.worker_heartbeat_snapshot()
        self.assertTrue(recovered["present"])
        self.assertFalse(recovered["stale"])

    def test_worker_heartbeat_snapshot_succeeds_concurrently_with_wal_writer(self):
        worker = self._make_client(execution_mode="worker")
        gateway = self._make_client(execution_mode="gateway")
        worker._record_worker_heartbeat(force=True)

        with sqlite3.connect(str(self.db_path), isolation_level=None) as setup_conn:
            mode = setup_conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            self.assertEqual(str(mode).lower(), "wal")

        writer_started = threading.Event()
        release_writer = threading.Event()
        writer_errors: list[BaseException] = []

        def _hold_wal_write_txn():
            conn = sqlite3.connect(str(self.db_path), isolation_level=None, timeout=5.0)
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "UPDATE chatgpt_worker_heartbeat SET loop_seq = loop_seq + 100"
                )
                writer_started.set()
                release_writer.wait(timeout=10.0)
            except BaseException as exc:
                writer_errors.append(exc)
                writer_started.set()
            finally:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                conn.close()

        writer = threading.Thread(target=_hold_wal_write_txn, daemon=True)
        writer.start()
        try:
            self.assertTrue(writer_started.wait(timeout=5.0))
            self.assertEqual(writer_errors, [])

            started = time.monotonic()
            snapshot = gateway.worker_heartbeat_snapshot()
            elapsed = time.monotonic() - started

            self.assertTrue(snapshot["present"])
            self.assertFalse(snapshot["stale"])
            self.assertEqual(snapshot["loop_seq"], 1)
            self.assertLess(elapsed, 1.0)
        finally:
            release_writer.set()
            writer.join(timeout=5.0)

    @unittest.skipIf(fcntl is None, "POSIX fcntl(F_SETLK) lock test requires POSIX")
    def test_connect_readonly_preserves_process_fcntl_locks_on_shm(self):
        worker = self._make_client(execution_mode="worker")
        gateway = self._make_client(execution_mode="gateway")
        worker._record_worker_heartbeat(force=True)

        shm_path = Path(f"{self.db_path}-shm")
        probe_script = (
            "import errno, fcntl, os, sys\n"
            "fd = os.open(sys.argv[1], os.O_RDWR)\n"
            "try:\n"
            "    fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB, 1, 512, os.SEEK_SET)\n"
            "except OSError as exc:\n"
            "    if exc.errno in (errno.EAGAIN, errno.EACCES):\n"
            "        print(f'CONTENDED:{exc.errno}')\n"
            "        sys.exit(0)\n"
            "    raise\n"
            "finally:\n"
            "    os.close(fd)\n"
            "print('ACQUIRED')\n"
            "sys.exit(1)\n"
        )

        def _assert_child_contended():
            proc = subprocess.run(
                [sys.executable, "-c", probe_script, str(shm_path)],
                capture_output=True,
                text=True,
                timeout=10.0,
                check=False,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"Expected child F_SETLK to fail with EAGAIN/EACCES, got rc={proc.returncode} "
                f"stdout={proc.stdout!r} stderr={proc.stderr!r}",
            )
            self.assertTrue(proc.stdout.strip().startswith("CONTENDED:"))

        with sqlite3.connect(str(self.db_path), isolation_level=None) as wal_conn:
            self.assertEqual(
                str(wal_conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]).lower(),
                "wal",
            )
            wal_conn.execute("BEGIN IMMEDIATE")
            wal_conn.execute(
                "UPDATE chatgpt_worker_heartbeat SET loop_seq = loop_seq + 1"
            )
            wal_conn.execute("COMMIT")
            self.assertTrue(shm_path.exists())

            lock_fd = os.open(shm_path, os.O_RDWR)
            try:
                fcntl.lockf(
                    lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB, 1, 512, os.SEEK_SET
                )
                _assert_child_contended()

                with gateway._connect_readonly() as conn:
                    self.assertEqual(conn.execute("SELECT 1").fetchone()[0], 1)
                    _assert_child_contended()

                _assert_child_contended()

                snapshot = gateway.worker_heartbeat_snapshot()
                self.assertTrue(snapshot["present"])
                _assert_child_contended()
            finally:
                os.close(lock_fd)

    def test_connect_readonly_retries_when_shm_unlinked_between_lstat_and_access(self):
        worker = self._make_client(execution_mode="worker")
        gateway = self._make_client(execution_mode="gateway")
        worker._record_worker_heartbeat(force=True)
        worker.stop()

        wal_path = Path(f"{self.db_path}-wal")
        shm_path = Path(f"{self.db_path}-shm")
        wal_path.write_bytes(b"")
        shm_path.write_bytes(b"")
        real_access = os.access

        def _unlink_on_shm_access(path, mode, *args, **kwargs):
            if Path(path) == shm_path:
                shm_path.unlink(missing_ok=True)
                wal_path.unlink(missing_ok=True)
                return False
            return real_access(path, mode, *args, **kwargs)

        with (
            mock.patch("os.access", side_effect=_unlink_on_shm_access),
            mock.patch("src.session_ops.direct_client_pkg.lifecycle_runtime.time.sleep") as sleep_mock,
        ):
            with gateway._connect_readonly() as conn:
                self.assertEqual(conn.execute("SELECT 1").fetchone()[0], 1)
        sleep_mock.assert_called_once_with(0.005)

        # If -shm still exists but is unreadable, fail closed immediately without retrying.
        wal_path.write_bytes(b"")
        shm_path.write_bytes(b"")
        with (
            mock.patch("os.access", side_effect=lambda p, m, *a, **kw: False if Path(p) == shm_path else real_access(p, m, *a, **kw)),
            mock.patch("src.session_ops.direct_client_pkg.lifecycle_runtime.time.sleep") as sleep_mock2,
        ):
            with self.assertRaises(sqlite3.OperationalError):
                with gateway._connect_readonly():
                    pass
        sleep_mock2.assert_not_called()

    def test_connect_readonly_allows_clean_close_on_final_attempt_access_race(self):
        worker = self._make_client(execution_mode="worker")
        gateway = self._make_client(execution_mode="gateway")
        worker._record_worker_heartbeat(force=True)
        worker.stop()

        wal_path = Path(f"{self.db_path}-wal")
        shm_path = Path(f"{self.db_path}-shm")
        wal_path.write_bytes(b"")
        shm_path.write_bytes(b"")
        real_access = os.access
        calls = 0

        def _race_until_final_attempt(path, mode, *args, **kwargs):
            nonlocal calls
            if Path(path) == shm_path:
                calls += 1
                shm_path.unlink(missing_ok=True)
                if calls == 3:
                    wal_path.unlink(missing_ok=True)
                return False
            return real_access(path, mode, *args, **kwargs)

        def _recreate_shm(_delay):
            shm_path.write_bytes(b"")

        with (
            mock.patch("os.access", side_effect=_race_until_final_attempt),
            mock.patch(
                "src.session_ops.direct_client_pkg.lifecycle_runtime.time.sleep",
                side_effect=_recreate_shm,
            ) as sleep_mock,
        ):
            with gateway._connect_readonly() as conn:
                self.assertEqual(conn.execute("SELECT 1").fetchone()[0], 1)
        self.assertEqual(calls, 3)
        self.assertEqual(sleep_mock.call_count, 2)

        # If -wal still remains on attempt == 2, fail closed.
        wal_path.write_bytes(b"")
        shm_path.write_bytes(b"")
        calls = 0

        def _unlink_shm_only(path, mode, *args, **kwargs):
            nonlocal calls
            if Path(path) == shm_path:
                calls += 1
                shm_path.unlink(missing_ok=True)
                return False
            return real_access(path, mode, *args, **kwargs)

        with (
            mock.patch("os.access", side_effect=_unlink_shm_only),
            mock.patch(
                "src.session_ops.direct_client_pkg.lifecycle_runtime.time.sleep",
                side_effect=_recreate_shm,
            ) as sleep_mock2,
        ):
            with self.assertRaises(sqlite3.OperationalError):
                with gateway._connect_readonly():
                    pass
        self.assertEqual(calls, 3)
        self.assertEqual(sleep_mock2.call_count, 2)

    def test_worker_heartbeat_snapshot_retries_transient_execute_open_error(self):
        from contextlib import contextmanager

        worker = self._make_client(execution_mode="worker")
        gateway = self._make_client(execution_mode="gateway")
        worker._record_worker_heartbeat(force=True)

        real_connect_readonly = gateway._connect_readonly
        connect_calls = 0
        closed_flags: list[bool] = []

        class _FailFirstExecuteConn:
            def __init__(self, conn):
                self._conn = conn

            def execute(self, *args, **kwargs):
                raise sqlite3.OperationalError("unable to open database file")

        @contextmanager
        def _flaky_connect_readonly(*args, **kwargs):
            nonlocal connect_calls
            connect_calls += 1
            attempt = connect_calls
            with real_connect_readonly(*args, **kwargs) as conn:
                try:
                    if attempt == 1:
                        yield _FailFirstExecuteConn(conn)
                    else:
                        yield conn
                finally:
                    closed_flags.append(True)

        with (
            mock.patch.object(
                gateway, "_connect_readonly", side_effect=_flaky_connect_readonly
            ),
            mock.patch(
                "src.session_ops.direct_client_pkg.harvest_worker_recovery.time.sleep"
            ) as sleep_mock,
        ):
            snapshot = gateway.worker_heartbeat_snapshot()

        self.assertTrue(snapshot["present"])
        self.assertFalse(snapshot["stale"])
        self.assertEqual(connect_calls, 2)
        self.assertEqual(len(closed_flags), 2)
        sleep_mock.assert_called_once_with(0.01)

    def test_dispatch_due_reconciliations_retries_transient_execute_open_error(self):
        from contextlib import contextmanager

        worker = self._make_client(execution_mode="worker")
        real_connect_readonly = worker._connect_readonly
        connect_calls = 0
        closed_flags: list[bool] = []

        class _FailFirstExecuteConn:
            def execute(self, *args, **kwargs):
                raise sqlite3.OperationalError("unable to open database file")

        @contextmanager
        def _flaky_connect_readonly(*args, **kwargs):
            nonlocal connect_calls
            connect_calls += 1
            attempt = connect_calls
            with real_connect_readonly(*args, **kwargs) as conn:
                try:
                    if attempt == 1:
                        yield _FailFirstExecuteConn()
                    else:
                        yield conn
                finally:
                    closed_flags.append(True)

        with (
            mock.patch.object(
                worker, "_connect_readonly", side_effect=_flaky_connect_readonly
            ),
            mock.patch.object(worker, "_get_harvest_executor", return_value=None),
            mock.patch(
                "src.session_ops.direct_client_pkg.reconciliation_engine.time.sleep"
            ) as sleep_mock,
        ):
            submitted = worker._dispatch_due_reconciliations()

        self.assertEqual(submitted, 0)
        self.assertEqual(connect_calls, 2)
        self.assertEqual(len(closed_flags), 2)
        sleep_mock.assert_called_once_with(0.01)

    def test_job_payload_with_diagnostics_degrades_on_exhausted_heartbeat_open_error(
        self,
    ):
        from contextlib import contextmanager

        gateway = self._make_client(execution_mode="gateway")
        connect_calls = 0

        class _AlwaysFailExecuteConn:
            def execute(self, *args, **kwargs):
                raise sqlite3.OperationalError("unable to open database file")

        @contextmanager
        def _always_fail_connect_readonly(*args, **kwargs):
            nonlocal connect_calls
            connect_calls += 1
            yield _AlwaysFailExecuteConn()

        now_iso = "2026-12-15T11:00:00Z"
        row = {
            "job_id": "cgj_diag_degrade",
            "operation": "session.send",
            "status": "running",
            "terminal_version": 0,
            "conversation_id": "conv-1",
            "created_at": now_iso,
            "started_at": now_iso,
            "completed_at": None,
            "result_json": None,
            "error_json": None,
            "outcome_unknown": 0,
            "phase": "harvesting",
            "harvest_attempts": 1,
            "rate_limit_deferrals": 0,
            "harvest_after": None,
            "resolved_account": "acct1",
            "requested_account": "acct1",
        }

        with (
            mock.patch.object(
                gateway, "_connect_readonly", side_effect=_always_fail_connect_readonly
            ),
            mock.patch(
                "src.session_ops.direct_client_pkg.harvest_worker_recovery.time.sleep"
            ) as sleep_mock,
            self.assertLogs(level="WARNING") as logs,
        ):
            payload = gateway._job_payload_with_diagnostics(row)

        self.assertEqual(connect_calls, 3)
        self.assertEqual(sleep_mock.call_count, 2)
        self.assertEqual(payload["job_id"], "cgj_diag_degrade")
        self.assertEqual(payload["status"], "running")
        self.assertIsNone(payload["worker_heartbeat_stale"])
        self.assertTrue(
            any("heartbeat" in msg.lower() for msg in logs.output),
            f"Expected warning log about heartbeat degradation, got: {logs.output}",
        )

    def test_connect_readonly_wraps_wal_lstat_oserror_as_operational_error(self):
        worker = self._make_client(execution_mode="worker")
        gateway = self._make_client(execution_mode="gateway")
        worker._record_worker_heartbeat(force=True)
        worker.stop()

        wal_path = Path(f"{self.db_path}-wal")
        shm_path = Path(f"{self.db_path}-shm")
        real_lstat = Path.lstat

        def _eperm_wal_lstat(path_self):
            if path_self == wal_path:
                raise PermissionError(errno.EACCES, "wal lstat denied")
            return real_lstat(path_self)

        with mock.patch.object(Path, "lstat", _eperm_wal_lstat):
            with self.assertRaises(sqlite3.OperationalError) as ctx:
                with gateway._connect_readonly():
                    pass
        self.assertIsInstance(ctx.exception.__cause__, PermissionError)

        # Also verify the final-attempt wal_path.lstat() re-check wraps OSError.
        wal_path.write_bytes(b"")
        shm_path.unlink(missing_ok=True)
        wal_calls = 0

        def _eio_on_final_wal_lstat(path_self):
            nonlocal wal_calls
            if path_self == wal_path:
                wal_calls += 1
                if wal_calls == 4:
                    raise OSError(errno.EIO, "wal lstat io error")
            return real_lstat(path_self)

        with (
            mock.patch.object(Path, "lstat", _eio_on_final_wal_lstat),
            mock.patch(
                "src.session_ops.direct_client_pkg.lifecycle_runtime.time.sleep"
            ),
        ):
            with self.assertRaises(sqlite3.OperationalError) as ctx2:
                with gateway._connect_readonly():
                    pass
        self.assertEqual(wal_calls, 4)
        self.assertIsInstance(ctx2.exception.__cause__, OSError)

    def test_connect_readonly_dangling_shm_symlink_race_hits_lexists_fail_closed(self):
        worker = self._make_client(execution_mode="worker")
        gateway = self._make_client(execution_mode="gateway")
        worker._record_worker_heartbeat(force=True)
        worker.stop()

        wal_path = Path(f"{self.db_path}-wal")
        shm_path = Path(f"{self.db_path}-shm")
        wal_path.write_bytes(b"")
        shm_path.write_bytes(b"")
        real_access = os.access

        def _swap_to_dangling_symlink(path, mode, *args, **kwargs):
            if Path(path) == shm_path:
                shm_path.unlink(missing_ok=True)
                os.symlink(self.root / "nonexistent-shm-target", shm_path)
                return False
            return real_access(path, mode, *args, **kwargs)

        with (
            mock.patch("os.access", side_effect=_swap_to_dangling_symlink),
            mock.patch(
                "src.session_ops.direct_client_pkg.lifecycle_runtime.time.sleep"
            ) as sleep_mock,
        ):
            with self.assertRaises(sqlite3.OperationalError):
                with gateway._connect_readonly():
                    pass

        self.assertFalse(os.path.exists(shm_path))
        self.assertTrue(os.path.lexists(shm_path))
        sleep_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
