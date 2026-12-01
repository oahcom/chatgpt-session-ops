import threading
import unittest
from contextlib import contextmanager
from unittest.mock import patch

import scripts.chatgpt_send as chatgpt_send


class TestConcurrentCreateChatRotatingLock(unittest.TestCase):
    def setUp(self):
        self.originals = {
            name: getattr(chatgpt_send, name)
            for name in (
                "_attempt_create",
                "_mark_success",
                "send_prompt",
                "create_chat_rotating",
            )
        }
        self.account_locks = {}
        self.account_locks_guard = threading.Lock()

        @contextmanager
        def account_lock(account):
            with self.account_locks_guard:
                lock = self.account_locks.setdefault(
                    account, threading.Lock()
                )
            with lock:
                yield

        self.account_lock_patch = patch.object(
            chatgpt_send, "account_submit_lock", account_lock
        )
        self.account_lock_patch.start()

    def tearDown(self):
        self.account_lock_patch.stop()
        for name, value in self.originals.items():
            setattr(chatgpt_send, name, value)

    def test_different_accounts_progress_while_first_network_call_blocks(self):
        first_io_started = threading.Event()
        release_first_io = threading.Event()
        second_finished = threading.Event()
        errors = []

        def attempt_create(_st, account, *_args, **_kwargs):
            if account == "acct7":
                first_io_started.set()
                if not release_first_io.wait(3):
                    raise TimeoutError("test did not release acct7")
            else:
                second_finished.set()
            return account

        def create_chat_rotating(
            _prompt_file,
            _thinking=None,
            _result_out=None,
            *,
            account=None,
            **_kwargs,
        ):
            return chatgpt_send._attempt_create(
                None, account, None, 1
            )

        chatgpt_send._attempt_create = attempt_create
        chatgpt_send.create_chat_rotating = create_chat_rotating
        chatgpt_send._install_submit_lock_wrappers()

        def invoke(account):
            try:
                chatgpt_send.create_chat_rotating(
                    "prompt.txt", account=account
                )
            except BaseException as exc:
                errors.append(exc)

        first = threading.Thread(target=invoke, args=("acct7",))
        second = threading.Thread(target=invoke, args=("acct8",))
        first.start()
        try:
            self.assertTrue(first_io_started.wait(1))
            second.start()
            self.assertTrue(
                second_finished.wait(1),
                "acct8 must complete while acct7 network I/O is blocked",
            )
        finally:
            release_first_io.set()
            first.join(2)
            if second.ident is not None:
                second.join(2)

        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(errors, [])

    def test_mark_success_still_holds_rotation_state_lock(self):
        entered = []

        @contextmanager
        def rotation_lock():
            entered.append(True)
            yield

        def mark_success(*args, **kwargs):
            self.assertTrue(entered)
            return "updated"

        chatgpt_send._mark_success = mark_success
        chatgpt_send.create_chat_rotating = lambda *a, **k: None
        with patch.object(
            chatgpt_send, "rotation_state_lock", rotation_lock
        ):
            chatgpt_send._install_submit_lock_wrappers()
            result = chatgpt_send._mark_success(
                None, "acct7", "conversation", "prompt.txt", 1
            )

        self.assertEqual(result, "updated")
        self.assertEqual(len(entered), 1)


if __name__ == "__main__":
    unittest.main()
