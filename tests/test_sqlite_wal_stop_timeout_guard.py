"""Regression test for default stop() (wait_timeout=None) harvest join timeout.

Ensures that when client.stop() times out joining a live harvest thread under
the default wait_timeout=None path, shutdown_timed_out is marked True and the
WAL anchor connection + POSIX flock process lock remain held until exit.
"""

from __future__ import annotations

import fcntl
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]


class SQLiteWalStopTimeoutGuardTests(unittest.TestCase):
    @unittest.skipIf(os.name != "posix", "POSIX flock verification requires POSIX")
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
