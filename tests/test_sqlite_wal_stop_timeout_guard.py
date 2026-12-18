"""Regression test for default stop() (wait_timeout=None) harvest join timeout.

Ensures that when client.stop() times out joining a live harvest thread under
the default wait_timeout=None path, shutdown_timed_out is marked True and the
WAL anchor connection + POSIX flock process lock remain held until exit.
"""

from __future__ import annotations

import gc
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows does not provide fcntl
    fcntl = None  # type: ignore[assignment]

REPO_ROOT = Path(__file__).resolve().parents[1]


class SQLiteWalStopTimeoutGuardTests(unittest.TestCase):
    @unittest.skipIf(
        os.name != "posix" or fcntl is None,
        "POSIX flock verification requires POSIX and fcntl",
    )
    def test_default_stop_preserves_wal_anchor_and_lock_when_harvest_join_times_out(
        self,
    ) -> None:
        from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient
        from src.session_ops.direct_client_pkg import lifecycle_runtime

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            os.chmod(root, 0o700)
            db_path = root / "so_mcp.sqlite3"
            shm_path = Path(f"{db_path}-shm")
            lock_path = Path(f"{db_path}.lock")
            accounts_dir = root / "accounts"
            accounts_dir.mkdir(mode=0o700)
            runtime_dir = root / "runtime"
            runtime_dir.mkdir(mode=0o700)

            harvest_entered = threading.Event()
            release_harvest = threading.Event()
            harvest_exited = threading.Event()

            def _stuck_harvest_loop(_client_self: ChatGPTDirectClient) -> None:
                harvest_entered.set()
                release_harvest.wait(timeout=10.0)
                harvest_exited.set()

            client: ChatGPTDirectClient | None = None
            try:
                with patch.object(
                    ChatGPTDirectClient, "_harvest_loop", _stuck_harvest_loop
                ):
                    client = ChatGPTDirectClient(
                        db_path,
                        repository_root=REPO_ROOT,
                        accounts_dir=accounts_dir,
                        runtime_dir=runtime_dir,
                        execution_mode="worker",
                        enable_async_harvest=True,
                    )
                    self.assertTrue(
                        harvest_entered.wait(timeout=5.0),
                        "harvest thread did not start before stop()",
                    )
                    anchor_conn = client._wal_anchor_conn
                    anchor_finalizer = client._wal_anchor_finalizer
                    self.assertIsNotNone(anchor_conn)
                    self.assertIsNotNone(anchor_finalizer)
                    self.assertTrue(anchor_finalizer.alive)
                    self.assertTrue(shm_path.exists())

                    with (
                        patch.object(
                            lifecycle_runtime,
                            "_STOP_HARVEST_JOIN_TIMEOUT_SECONDS",
                            0.05,
                        ),
                        self.assertLogs(
                            lifecycle_runtime.logger, level="WARNING"
                        ) as log_cm,
                    ):
                        client.stop()

                harvest_thread = client._harvest_thread
                self.assertIsNotNone(harvest_thread)
                self.assertTrue(harvest_thread.is_alive())
                self.assertTrue(client.shutdown_timed_out)
                self.assertTrue(
                    any(
                        "chatgpt_direct_client_harvest_stop_timed_out" in msg
                        for msg in log_cm.output
                    ),
                    f"Expected stop harvest timeout warning, got {log_cm.output!r}",
                )
                self.assertIs(client._wal_anchor_conn, anchor_conn)
                self.assertIsNone(client._wal_anchor_finalizer)
                self.assertFalse(anchor_finalizer.alive)
                self.assertEqual(anchor_conn.execute("SELECT 1").fetchone()[0], 1)
                self.assertFalse(anchor_conn.in_transaction)
                self.assertTrue(shm_path.exists())
                self.assertTrue(client._process_lock_files)

                fd = os.open(lock_path, os.O_RDWR)
                try:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    os.close(fd)
            finally:
                release_harvest.set()
                if client is not None:
                    if client._harvest_thread is not None:
                        client._harvest_thread.join(timeout=5.0)
                    client._close_wal_anchor()
                    client._release_process_lock()

            self.assertTrue(harvest_exited.is_set())
            self.assertFalse(client._harvest_thread.is_alive())
            self.assertIsNone(client._wal_anchor_conn)
            self.assertFalse(shm_path.exists())

    @unittest.skipIf(
        os.name != "posix" or fcntl is None,
        "POSIX flock verification requires POSIX and fcntl",
    )
    def test_default_stop_does_not_block_on_harvest_executor_when_harvest_join_times_out(
        self,
    ) -> None:
        from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient
        from src.session_ops.direct_client_pkg import lifecycle_runtime

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            os.chmod(root, 0o700)
            db_path = root / "so_mcp.sqlite3"
            shm_path = Path(f"{db_path}-shm")
            lock_path = Path(f"{db_path}.lock")
            accounts_dir = root / "accounts"
            accounts_dir.mkdir(mode=0o700)
            runtime_dir = root / "runtime"
            runtime_dir.mkdir(mode=0o700)

            harvest_entered = threading.Event()
            worker_entered = threading.Event()
            release_all = threading.Event()

            def _stuck_harvest_loop(_client_self: ChatGPTDirectClient) -> None:
                harvest_entered.set()
                release_all.wait(timeout=10.0)

            def _stuck_harvest_worker() -> None:
                worker_entered.set()
                release_all.wait(timeout=10.0)

            client: ChatGPTDirectClient | None = None
            fut = None
            try:
                with patch.object(
                    ChatGPTDirectClient, "_harvest_loop", _stuck_harvest_loop
                ):
                    client = ChatGPTDirectClient(
                        db_path,
                        repository_root=REPO_ROOT,
                        accounts_dir=accounts_dir,
                        runtime_dir=runtime_dir,
                        execution_mode="worker",
                        enable_async_harvest=True,
                    )
                    self.assertTrue(harvest_entered.wait(timeout=5.0))
                    self.assertIsNotNone(client._harvest_executor)
                    fut = client._harvest_executor.submit(_stuck_harvest_worker)
                    self.assertTrue(worker_entered.wait(timeout=5.0))

                    started = time.monotonic()
                    with (
                        patch.object(
                            lifecycle_runtime,
                            "_STOP_HARVEST_JOIN_TIMEOUT_SECONDS",
                            0.05,
                        ),
                        self.assertLogs(lifecycle_runtime.logger, level="WARNING"),
                    ):
                        client.stop()
                    elapsed = time.monotonic() - started

                self.assertLess(
                    elapsed,
                    2.0,
                    f"default stop() blocked on harvest_executor.shutdown(wait=True): elapsed={elapsed:.2f}s",
                )
                self.assertTrue(client.shutdown_timed_out)
                self.assertTrue(shm_path.exists())
                fd = os.open(lock_path, os.O_RDWR)
                try:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    os.close(fd)
            finally:
                release_all.set()
                if fut is not None:
                    fut.result(timeout=5.0)
                if client is not None:
                    if client._harvest_thread is not None:
                        client._harvest_thread.join(timeout=5.0)
                    if client._harvest_executor is not None:
                        client._harvest_executor.shutdown(wait=True)
                    client._close_wal_anchor()
                    client._release_process_lock()

    @unittest.skipIf(
        os.name != "posix" or fcntl is None,
        "POSIX flock verification requires POSIX and fcntl",
    )
    def test_timed_out_stop_pins_wal_anchor_and_lock_across_gc_collect(
        self,
    ) -> None:
        from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient
        from src.session_ops.direct_client_pkg import lifecycle_runtime

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            os.chmod(root, 0o700)
            db_path = root / "so_mcp.sqlite3"
            shm_path = Path(f"{db_path}-shm")
            lock_path = Path(f"{db_path}.lock")
            accounts_dir = root / "accounts"
            accounts_dir.mkdir(mode=0o700)
            runtime_dir = root / "runtime"
            runtime_dir.mkdir(mode=0o700)

            harvest_entered = threading.Event()
            release_harvest = threading.Event()

            def _stuck_harvest_loop(_client_self: ChatGPTDirectClient) -> None:
                harvest_entered.set()
                release_harvest.wait(timeout=10.0)

            before_pinned = len(lifecycle_runtime._PINNED_TIMED_OUT_RESOURCES)
            harvest_thread = None
            pinned_entry = None
            try:
                with patch.object(
                    ChatGPTDirectClient, "_harvest_loop", _stuck_harvest_loop
                ):
                    client = ChatGPTDirectClient(
                        db_path,
                        repository_root=REPO_ROOT,
                        accounts_dir=accounts_dir,
                        runtime_dir=runtime_dir,
                        execution_mode="worker",
                        enable_async_harvest=True,
                    )
                    self.assertTrue(harvest_entered.wait(timeout=5.0))
                    harvest_thread = client._harvest_thread
                    with (
                        patch.object(
                            lifecycle_runtime,
                            "_STOP_HARVEST_JOIN_TIMEOUT_SECONDS",
                            0.05,
                        ),
                        self.assertLogs(lifecycle_runtime.logger, level="WARNING"),
                    ):
                        client.stop()

                # Release the only local reference to client and force GC.
                del client
                gc.collect()

                self.assertEqual(
                    len(lifecycle_runtime._PINNED_TIMED_OUT_RESOURCES),
                    before_pinned + 1,
                )
                pinned_entry = lifecycle_runtime._PINNED_TIMED_OUT_RESOURCES[-1]
                pinned_conn, pinned_locks = pinned_entry
                self.assertIsNotNone(pinned_conn)
                self.assertTrue(pinned_locks)
                self.assertEqual(pinned_conn.execute("SELECT 1").fetchone()[0], 1)
                self.assertFalse(pinned_conn.in_transaction)
                self.assertTrue(shm_path.exists())

                # Process flock must remain held after client GC.
                fd = os.open(lock_path, os.O_RDWR)
                try:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    os.close(fd)

                # Process-global CLI owner lock must remain held while resources are pinned.
                self.assertFalse(
                    lifecycle_runtime._PROCESS_CLI_OWNER_LOCK.acquire(blocking=False)
                )
            finally:
                release_harvest.set()
                if harvest_thread is not None:
                    harvest_thread.join(timeout=5.0)
                if pinned_entry is not None:
                    lifecycle_runtime._cleanup_runtime_resources(
                        wal_anchor_conn=pinned_entry[0],
                        lock_files=pinned_entry[1],
                        owner_lock=lifecycle_runtime._PROCESS_CLI_OWNER_LOCK,
                        preserve_wal_and_locks=False,
                        suppress_lock_errors=False,
                    )

            self.assertEqual(
                len(lifecycle_runtime._PINNED_TIMED_OUT_RESOURCES),
                before_pinned,
            )
            self.assertFalse(shm_path.exists())
            self.assertTrue(
                lifecycle_runtime._PROCESS_CLI_OWNER_LOCK.acquire(blocking=False)
            )
            lifecycle_runtime._PROCESS_CLI_OWNER_LOCK.release()

    @unittest.skipIf(
        os.name != "posix" or fcntl is None,
        "POSIX flock verification requires POSIX and fcntl",
    )
    def test_init_failure_joins_harvest_before_executor_and_pins_across_gc_on_timeout(
        self,
    ) -> None:
        from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient
        from src.session_ops.direct_client_pkg import lifecycle_runtime

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            os.chmod(root, 0o700)
            db_path = root / "so_mcp.sqlite3"
            shm_path = Path(f"{db_path}-shm")
            lock_path = Path(f"{db_path}.lock")
            accounts_dir = root / "accounts"
            accounts_dir.mkdir(mode=0o700)
            runtime_dir = root / "runtime"
            runtime_dir.mkdir(mode=0o700)

            harvest_entered = threading.Event()
            worker_entered = threading.Event()
            release_all = threading.Event()
            captured_threads: list[tuple[threading.Thread | None, object]] = []
            cleanup_started: list[float] = []

            def _stuck_harvest_loop(_client_self: ChatGPTDirectClient) -> None:
                harvest_entered.set()
                release_all.wait(timeout=10.0)

            def _stuck_harvest_worker() -> None:
                worker_entered.set()
                release_all.wait(timeout=10.0)

            def _failing_recover(client_self: ChatGPTDirectClient) -> None:
                self.assertTrue(harvest_entered.wait(timeout=5.0))
                fut = client_self._harvest_executor.submit(_stuck_harvest_worker)
                self.assertTrue(worker_entered.wait(timeout=5.0))
                captured_threads.append(
                    (client_self._harvest_thread, (client_self._harvest_executor, fut))
                )
                cleanup_started.append(time.monotonic())
                raise RuntimeError("injected_init_failure_with_stuck_harvest")

            before_pinned = len(lifecycle_runtime._PINNED_TIMED_OUT_RESOURCES)
            pinned_entry = None
            try:
                with (
                    patch.object(
                        lifecycle_runtime,
                        "_INIT_HARVEST_JOIN_TIMEOUT_SECONDS",
                        0.05,
                    ),
                    patch.object(
                        ChatGPTDirectClient, "_harvest_loop", _stuck_harvest_loop
                    ),
                    patch.object(
                        ChatGPTDirectClient, "_recover_queued_jobs", _failing_recover
                    ),
                    self.assertLogs(lifecycle_runtime.logger, level="WARNING"),
                ):
                    with self.assertRaisesRegex(
                        RuntimeError, "injected_init_failure_with_stuck_harvest"
                    ):
                        ChatGPTDirectClient(
                            db_path,
                            repository_root=REPO_ROOT,
                            accounts_dir=accounts_dir,
                            runtime_dir=runtime_dir,
                            execution_mode="worker",
                            enable_async_harvest=True,
                        )
                self.assertEqual(len(cleanup_started), 1)
                elapsed = time.monotonic() - cleanup_started[0]
                self.assertLess(
                    elapsed,
                    2.0,
                    f"__init__ failure cleanup blocked on harvest_executor.shutdown(wait=True): elapsed={elapsed:.2f}s",
                )

                # Client instance was never bound to a local variable; force GC now.
                gc.collect()

                self.assertEqual(
                    len(lifecycle_runtime._PINNED_TIMED_OUT_RESOURCES),
                    before_pinned + 1,
                )
                pinned_entry = lifecycle_runtime._PINNED_TIMED_OUT_RESOURCES[-1]
                pinned_conn, pinned_locks = pinned_entry
                self.assertIsNotNone(pinned_conn)
                self.assertTrue(pinned_locks)
                self.assertEqual(pinned_conn.execute("SELECT 1").fetchone()[0], 1)
                self.assertTrue(shm_path.exists())

                fd = os.open(lock_path, os.O_RDWR)
                try:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    os.close(fd)
                self.assertFalse(
                    lifecycle_runtime._PROCESS_CLI_OWNER_LOCK.acquire(blocking=False)
                )
            finally:
                release_all.set()
                if captured_threads:
                    h_thread, (h_exec, fut) = captured_threads[0]
                    fut.result(timeout=5.0)
                    if h_thread is not None:
                        h_thread.join(timeout=5.0)
                    if h_exec is not None:
                        h_exec.shutdown(wait=True)
                if pinned_entry is not None:
                    lifecycle_runtime._cleanup_runtime_resources(
                        wal_anchor_conn=pinned_entry[0],
                        lock_files=pinned_entry[1],
                        owner_lock=lifecycle_runtime._PROCESS_CLI_OWNER_LOCK,
                        preserve_wal_and_locks=False,
                        suppress_lock_errors=False,
                    )

            self.assertEqual(
                len(lifecycle_runtime._PINNED_TIMED_OUT_RESOURCES),
                before_pinned,
            )
            self.assertFalse(shm_path.exists())
            self.assertTrue(
                lifecycle_runtime._PROCESS_CLI_OWNER_LOCK.acquire(blocking=False)
            )
            lifecycle_runtime._PROCESS_CLI_OWNER_LOCK.release()

    def test_stop_clear_heartbeat_error_does_not_skip_cleanup_or_lock_release(
        self,
    ) -> None:
        from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient
        from src.session_ops.direct_client_pkg import lifecycle_runtime

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            os.chmod(root, 0o700)
            accounts_dir = root / "accounts"
            accounts_dir.mkdir(mode=0o700)
            runtime_dir = root / "runtime"
            runtime_dir.mkdir(mode=0o700)
            client = ChatGPTDirectClient(
                root / "so_mcp.sqlite3",
                repository_root=REPO_ROOT,
                accounts_dir=accounts_dir,
                runtime_dir=runtime_dir,
                execution_mode="worker",
                enable_async_harvest=False,
            )
            with (
                patch.object(
                    client, "_clear_worker_heartbeat", side_effect=RuntimeError("hb_boom")
                ),
                self.assertLogs(lifecycle_runtime.logger, level="WARNING"),
            ):
                client.stop()
            self.assertNotIn(client, lifecycle_runtime._ACTIVE_DIRECT_CLIENTS)
            self.assertIsNone(client._wal_anchor_conn)
            self.assertEqual(client._process_lock_files, ())
            self.assertTrue(
                lifecycle_runtime._PROCESS_CLI_OWNER_LOCK.acquire(blocking=False)
            )
            lifecycle_runtime._PROCESS_CLI_OWNER_LOCK.release()
