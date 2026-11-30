import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import scripts.chatgpt_send as cli
from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient


class TestAccountSubmitLock(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

        self.root = Path(self._tmp.name)
        self.rotation_file = self.root / "account-rotation.json"
        self.original_rotation_file = cli.ROTATION_FILE
        cli.ROTATION_FILE = os.path.normcase(
            os.path.abspath(str(self.rotation_file))
        )
        self.addCleanup(
            lambda: setattr(cli, "ROTATION_FILE", self.original_rotation_file)
        )

    def _child_env(self):
        env = os.environ.copy()
        repo_root = str(Path(__file__).resolve().parents[1])
        existing = env.get("PYTHONPATH")
        env["PYTHONPATH"] = (
            repo_root if not existing else repo_root + os.pathsep + existing
        )
        env["AIMB_TEST_ROTATION_FILE"] = str(self.rotation_file)
        return env

    def _start_child(self, source, *args):
        return subprocess.Popen(
            [sys.executable, "-c", source, *map(str, args)],
            cwd=str(Path(__file__).resolve().parents[1]),
            env=self._child_env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    def _wait_for_result_file(self, path, process, timeout=8.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if path.exists():
                return path.read_text(encoding="utf-8").strip()
            if process.poll() is not None:
                stdout, stderr = process.communicate(timeout=1)
                self.fail(
                    "child exited before writing its result "
                    "(exit=%s, stdout=%r, stderr=%r)"
                    % (process.returncode, stdout, stderr)
                )
            time.sleep(0.01)
        process.kill()
        stdout, stderr = process.communicate(timeout=2)
        self.fail(
            "timed out waiting for child result "
            "(stdout=%r, stderr=%r)" % (stdout, stderr)
        )

    def _finish_child(self, process, timeout=8.0):
        stdout, stderr = process.communicate(timeout=timeout)
        self.assertEqual(
            process.returncode,
            0,
            "child failed (stdout=%r, stderr=%r)" % (stdout, stderr),
        )

    def test_account_submit_lock_serializes_two_processes(self):
        first_result = self.root / "first.result"
        second_result = self.root / "second.result"

        first_source = r'''
import os
import sys
import time
import scripts.chatgpt_send as cli

cli.ROTATION_FILE = os.path.normcase(
    os.path.abspath(os.environ["AIMB_TEST_ROTATION_FILE"])
)
result_path = sys.argv[1]

with cli.account_submit_lock("acct7", timeout=2.0):
    with open(result_path, "w", encoding="utf-8") as stream:
        stream.write("ACQUIRED")
    time.sleep(0.8)
'''
        second_source = r'''
import os
import sys
import scripts.chatgpt_send as cli

cli.ROTATION_FILE = os.path.normcase(
    os.path.abspath(os.environ["AIMB_TEST_ROTATION_FILE"])
)
result_path = sys.argv[1]

try:
    with cli.account_submit_lock("acct7", timeout=0.2):
        result = "ACQUIRED"
except cli.LockTimeout:
    result = "TIMEOUT"

with open(result_path, "w", encoding="utf-8") as stream:
    stream.write(result)
'''

        first = self._start_child(first_source, first_result)
        self.addCleanup(
            lambda: first.kill() if first.poll() is None else None
        )

        self.assertEqual(
            self._wait_for_result_file(first_result, first),
            "ACQUIRED",
        )

        second = self._start_child(second_source, second_result)
        self.addCleanup(
            lambda: second.kill() if second.poll() is None else None
        )

        self.assertEqual(
            self._wait_for_result_file(second_result, second),
            "TIMEOUT",
        )

        self._finish_child(first)
        self._finish_child(second)

    def test_account_submit_lock_reclaims_released_stale_lock(self):
        lock_path = cli.account_submit_lock_path("acct7")
        stale_file = lock_path + ".lock"

        os.makedirs(os.path.dirname(stale_file), exist_ok=True)
        with open(stale_file, "w", encoding="utf-8") as stream:
            json.dump({"released": True}, stream)

        before = cli.account_submit_lock_snapshot()
        before_count = before["stale_reclaim"]

        with cli.account_submit_lock("acct7", timeout=1.0):
            self.assertTrue(os.path.exists(stale_file))

        after = cli.account_submit_lock_snapshot()
        self.assertGreaterEqual(
            after["stale_reclaim"],
            before_count + 1,
        )

    def test_account_submit_lock_times_out_explicitly(self):
        import threading

        entered = threading.Event()
        release = threading.Event()

        def holder():
            with cli.account_submit_lock("acct7", timeout=1.0):
                entered.set()
                release.wait(5)

        thread = threading.Thread(target=holder)
        thread.start()
        try:
            self.assertTrue(entered.wait(5))
            with self.assertRaises(cli.LockTimeout):
                with cli.account_submit_lock("acct7", timeout=0.05):
                    self.fail("timed-out account lock entered its critical section")
        finally:
            release.set()
            thread.join(5)
            self.assertFalse(thread.is_alive())

    def test_client_helper_and_cli_post_entry_share_lock_path(self):
        client = ChatGPTDirectClient.__new__(ChatGPTDirectClient)
        client._cli = cli

        # Initialise only the lock registry used by the production helper;
        # no database, network client, or worker startup is needed.
        import threading

        client._locks_guard = threading.Lock()
        client._account_submit_locks = {}

        client_lock = client._get_account_submit_lock("acct7")
        cli_path = cli.account_submit_lock_path("acct7")

        self.assertEqual(client_lock.file_lock_path, cli_path)

        # The direct-client lock is the outer layer in _run_operation;
        # the CLI POST entry takes the same path again on the same thread.
        # This must use _file_lock's path-keyed reentrancy rather than
        # acquiring a second independent file lock.
        with client_lock:
            self.assertEqual(cli._LOCK_HELD.get(cli_path), __import__("threading").get_ident())
            with cli.account_submit_lock("acct7", timeout=0.05):
                self.assertEqual(
                    cli._LOCK_HELD.get(cli_path),
                    __import__("threading").get_ident(),
                )


import threading
from unittest.mock import Mock, patch

from src.session_ops.chatgpt_direct_client import _AccountSubmitLock


class TestAccountSubmitLockAcquireRelease(unittest.TestCase):
    def test_acquire_and_release_both_lock_layers(self):
        thread_lock = threading.Lock()
        file_context = Mock()
        file_context.__enter__ = Mock(return_value=None)
        file_context.__exit__ = Mock(return_value=False)
        cli = Mock()
        cli.account_submit_lock.return_value = file_context
        lock = _AccountSubmitLock(thread_lock, cli, "acct1")

        self.assertTrue(lock.acquire())
        self.assertTrue(thread_lock.locked())
        file_context.__enter__.assert_called_once_with()

        lock.release()
        self.assertFalse(thread_lock.locked())
        file_context.__exit__.assert_called_once_with(None, None, None)

    def test_nonblocking_acquire_returns_false_on_cli_lock_timeout(self):
        class LockTimeout(Exception):
            pass

        class FakeCli:
            @staticmethod
            def account_submit_lock(account, timeout=None):
                raise LockTimeout()

        FakeCli.LockTimeout = LockTimeout

        thread_lock = threading.Lock()
        lock = _AccountSubmitLock(thread_lock, FakeCli(), "acct1")

        self.assertFalse(lock.acquire(blocking=False))
        self.assertFalse(thread_lock.locked())

    def test_nonblocking_acquire_does_not_swallow_unrelated_locktimeout(self):
        class LockTimeout(Exception):
            pass

        class FakeCli:
            class LockTimeout(Exception):
                pass

            @staticmethod
            def account_submit_lock(account, timeout=None):
                raise LockTimeout("unrelated exception")

        thread_lock = threading.Lock()
        lock = _AccountSubmitLock(thread_lock, FakeCli(), "acct1")

        with self.assertRaises(LockTimeout):
            lock.acquire(blocking=False)
        self.assertFalse(thread_lock.locked())

    def test_release_from_different_thread_preserves_owner_lock(self):
        thread_lock = threading.Lock()
        file_context = Mock()
        file_context.__enter__ = Mock(return_value=None)
        file_context.__exit__ = Mock(return_value=False)
        cli = Mock()
        cli.account_submit_lock.return_value = file_context
        lock = _AccountSubmitLock(thread_lock, cli, "acct1")

        self.assertTrue(lock.acquire())
        errors = []

        def release_from_other_thread():
            try:
                lock.release()
            except RuntimeError as exc:
                errors.append(exc)

        other_thread = threading.Thread(target=release_from_other_thread)
        other_thread.start()
        other_thread.join()

        self.assertEqual(len(errors), 1)
        self.assertTrue(thread_lock.locked())
        self.assertIs(lock._file_context, file_context)
        self.assertEqual(lock._owner_thread_id, threading.get_ident())

        lock.release()
        self.assertFalse(thread_lock.locked())
        self.assertIsNone(lock._file_context)
        self.assertIsNone(lock._owner_thread_id)
        file_context.__exit__.assert_called_once_with(None, None, None)

    def test_finite_timeout_uses_remaining_budget_and_releases_thread_lock(self):
        class LockTimeout(Exception):
            pass

        class FakeCli:
            @staticmethod
            def account_submit_lock(account, timeout=None):
                raise LockTimeout()

        FakeCli.LockTimeout = LockTimeout
        thread_lock = threading.Lock()
        cli = FakeCli()
        lock = _AccountSubmitLock(thread_lock, cli, "acct1")

        with patch(
            "src.session_ops.chatgpt_direct_client.time.monotonic",
            side_effect=[10.0, 10.25],
        ), patch.object(
            cli,
            "account_submit_lock",
            wraps=cli.account_submit_lock,
        ) as account_submit_lock:
            self.assertFalse(lock.acquire(timeout=2.0))

        account_submit_lock.assert_called_once_with("acct1", timeout=1.75)
        self.assertFalse(thread_lock.locked())


if __name__ == "__main__":
    unittest.main()
