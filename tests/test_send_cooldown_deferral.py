"""Unit tests for bounded pre-POST cooldown deferral on session.send and pinned session.create."""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from src.session_ops.direct_client_pkg.common import SessionOpsError
from tests.test_so_mcp_p2_speed import ClientTestCase


CONV_ID = "11111111-2222-3333-4444-555555555555"


class _FakeCliBase:
    @staticmethod
    def account_submit_lock(_account):
        return nullcontext()

    @staticmethod
    def load_rotation():
        return {"unavailable": {}}

    @staticmethod
    def is_unavailable(rotation, account):
        entry = (rotation.get("unavailable") or {}).get(account) if isinstance(rotation, dict) else None
        if not isinstance(entry, dict):
            return False
        return time.time() - float(entry.get("epoch", 0.0)) <= float(entry.get("ttl", 0.0))


class TestSendCooldownDeferral(ClientTestCase):
    def setUp(self):
        super().setUp()
        self.slept: list[float] = []
        self.client = self.make_client(
            enable_async_harvest=True,
            sleep_fn=self._record_sleep,
            jitter_fn=lambda lo, hi: lo,
        )
        # Prevent background executor from racing with explicit _execute_job calls
        self.client._executor.shutdown(wait=True)
        self.client._executor = SimpleNamespace(submit=lambda *a, **kw: None, shutdown=lambda **kw: None)
        self.client._store_owner(CONV_ID, "t1", "p1", "acct1")
        self.client._active_accounts = lambda: ("acct1",)
        self.client._ensure_harvest_rate_limit_state()

    def _record_sleep(self, seconds: float) -> None:
        self.slept.append(seconds)

    def _enqueue_send(self, key: str) -> str:
        queued = self.client.enqueue(
            principal_id="p1",
            tenant_id="t1",
            operation="session.send",
            arguments={"account": "acct1", "conversation_id": CONV_ID, "prompt": "hello"},
            idempotency_key=key,
        )
        return queued["job_id"]

    def test_short_harvest_cooldown_defers_and_admits_session_send(self):
        """(a) Account in short harvest cooldown -> deferred via sleep_fn & admitted after expiry."""
        cooldown_until = time.time() + 12.0

        def sleep_and_expire(seconds: float) -> None:
            self.slept.append(seconds)
            # Simulate wall-clock passing past cooldown_until
            self.client._submit_account_cooldowns["acct1"] = 0.0

        self.client._sleep_fn = sleep_and_expire

        api = SimpleNamespace(
            account="acct1",
            last_fast_submit_acked=False,
            last_send_certainty="SUBMITTED",
        )
        send_calls = []

        class FakeCli(_FakeCliBase):
            ChatGPTAPI = Mock(return_value=api)

            @staticmethod
            def send_prompt(_api, conversation_id, _prompt_path):
                send_calls.append(conversation_id)
                _api.last_fast_submit_acked = True
                return 200, None, SimpleNamespace(reply_complete=False, send_truncated=False)

        self.client._cli = FakeCli
        job_id = self._enqueue_send("defer-short-harvest")
        self.client._submit_account_cooldowns["acct1"] = cooldown_until
        self.client._execute_job(job_id)

        self.assertEqual(len(self.slept), 1)
        # remaining (~12s) + jitter (0.5s)
        self.assertGreaterEqual(self.slept[0], 11.0)
        self.assertLessEqual(self.slept[0], 14.0)
        self.assertEqual(send_calls, [CONV_ID])
        FakeCli.ChatGPTAPI.assert_called_once_with(account="acct1")

        job = self.client.get_job(principal_id="p1", tenant_id="t1", job_id=job_id)
        self.assertEqual(job["status"], "running")
        self.assertEqual(job["phase"], "harvesting")

    def test_short_rotation_429_cooldown_defers_and_admits_session_send(self):
        """(a2) Account in short 429 rotation cooldown -> deferred & admitted after TTL expires."""
        rotation_state = {
            "unavailable": {
                "acct1": {
                    "reason": "HTTP 429 限速冷却",
                    "epoch": time.time(),
                    "ttl": 10.0,
                }
            }
        }

        def sleep_and_expire(seconds: float) -> None:
            self.slept.append(seconds)
            rotation_state["unavailable"].clear()

        self.client._sleep_fn = sleep_and_expire
        api = SimpleNamespace(account="acct1", last_fast_submit_acked=False)
        send_calls = []

        class FakeCli(_FakeCliBase):
            ChatGPTAPI = Mock(return_value=api)

            @staticmethod
            def load_rotation():
                return rotation_state

            @staticmethod
            def send_prompt(_api, conversation_id, _prompt_path):
                send_calls.append(conversation_id)
                _api.last_fast_submit_acked = True
                return 200, None, SimpleNamespace(reply_complete=False, send_truncated=False)

        self.client._cli = FakeCli
        job_id = self._enqueue_send("defer-short-rotation-429")
        self.client._execute_job(job_id)

        self.assertEqual(len(self.slept), 1)
        self.assertGreaterEqual(self.slept[0], 9.0)
        self.assertLessEqual(self.slept[0], 12.0)
        self.assertEqual(send_calls, [CONV_ID])

    def test_cooldown_exceeding_cap_fails_closed_with_resource_exhausted(self):
        """(b) Cooldown exceeding max wait cap -> fails closed cleanly with RESOURCE_EXHAUSTED."""
        self.client._send_cooldown_max_wait_seconds = 30.0

        class FakeCli(_FakeCliBase):
            ChatGPTAPI = Mock()
            send_prompt = Mock()

        self.client._cli = FakeCli
        job_id = self._enqueue_send("exceed-cap-fail-closed")
        self.client._submit_account_cooldowns["acct1"] = time.time() + 60.0
        self.client._execute_job(job_id)

        self.assertEqual(self.slept, [])
        FakeCli.ChatGPTAPI.assert_not_called()
        FakeCli.send_prompt.assert_not_called()

        job = self.client.get_job(principal_id="p1", tenant_id="t1", job_id=job_id)
        self.assertEqual(job["status"], "failed")
        self.assertFalse(job["outcome_unknown"])
        self.assertEqual(job["error"]["code"], "RESOURCE_EXHAUSTED")
        self.assertTrue(job["error"]["retryable"])

        # Pre-POST fail-closed must transition directly to NOT_SUBMITTED (never DISPATCH_ARMED)
        with self.client._connect() as conn:
            attempt = conn.execute(
                "SELECT state FROM chatgpt_session_send_attempts WHERE job_id=?",
                (job_id,),
            ).fetchone()
        self.assertEqual(attempt["state"], "NOT_SUBMITTED")

    def test_auth_unavailable_never_waits_and_fails_closed(self):
        """(b2) Non-deferrable 401 auth_unavailable fails closed immediately with zero sleep."""
        rotation_state = {
            "unavailable": {
                "acct1": {
                    "reason": "HTTP 401 auth_unavailable: credentials rejected",
                    "epoch": time.time(),
                    "ttl": 15.0,
                }
            }
        }

        class FakeCli(_FakeCliBase):
            ChatGPTAPI = Mock()
            send_prompt = Mock()

            @staticmethod
            def load_rotation():
                return rotation_state

        self.client._cli = FakeCli
        job_id = self._enqueue_send("auth-unavailable-no-wait")
        self.client._execute_job(job_id)

        self.assertEqual(self.slept, [])
        FakeCli.ChatGPTAPI.assert_not_called()
        job = self.client.get_job(principal_id="p1", tenant_id="t1", job_id=job_id)
        self.assertEqual(job["status"], "failed")
        self.assertEqual(job["error"]["code"], "RESOURCE_EXHAUSTED")

    def test_post_deferral_uncertain_send_preserves_outcome_unknown_no_replay(self):
        """(c) Existing no-replay / OUTCOME_UNKNOWN invariants remain intact after cooldown deferral."""

        def sleep_and_expire(seconds: float) -> None:
            self.slept.append(seconds)
            self.client._submit_account_cooldowns["acct1"] = 0.0

        self.client._sleep_fn = sleep_and_expire

        api = SimpleNamespace(
            account="acct1",
            last_send_certainty="UNKNOWN",
            last_send_stage="conversation_post",
        )
        send_calls = []

        class FakeCli(_FakeCliBase):
            ChatGPTAPI = Mock(return_value=api)

            @staticmethod
            def send_prompt(_api, conversation_id, _prompt_path):
                send_calls.append(conversation_id)
                return 0, None, None

        self.client._cli = FakeCli
        job_id = self._enqueue_send("defer-then-unknown")
        self.client._submit_account_cooldowns["acct1"] = time.time() + 5.0
        self.client._execute_job(job_id)

        self.assertEqual(len(self.slept), 1)
        self.assertEqual(len(send_calls), 1)

        job = self.client.get_job(principal_id="p1", tenant_id="t1", job_id=job_id)
        self.assertEqual(job["status"], "failed")
        self.assertTrue(job["outcome_unknown"])
        self.assertEqual(job["error"], {"code": "OUTCOME_UNKNOWN", "retryable": False})

    def test_pinned_session_create_defers_short_cooldown_without_replay(self):
        """Pinned session.create defers short harvest cooldown before calling create_chat_rotating."""

        def sleep_and_expire(seconds: float) -> None:
            self.slept.append(seconds)
            self.client._submit_account_cooldowns["acct1"] = 0.0

        self.client._sleep_fn = sleep_and_expire
        create_calls = []

        class FakeCli(_FakeCliBase):
            ROTATION_PRIMARY = ("acct1",)

            @staticmethod
            def create_chat_rotating(prompt_path, **kwargs):
                create_calls.append((prompt_path, kwargs.get("account")))
                result = kwargs.get("result")
                if isinstance(result, dict):
                    result["terminal_cause"] = "HTTP_413"
                return 1

        self.client._cli = FakeCli
        queued = self.client.enqueue(
            principal_id="p1",
            tenant_id="t1",
            operation="session.create",
            arguments={"account": "acct1", "prompt": "hi"},
            idempotency_key="pinned-create-defer",
        )
        self.client._submit_account_cooldowns["acct1"] = time.time() + 8.0
        self.client._execute_job(queued["job_id"])

        self.assertEqual(len(self.slept), 1)
        self.assertGreaterEqual(self.slept[0], 7.0)
        self.assertEqual(len(create_calls), 1)
        self.assertEqual(create_calls[0][1], "acct1")

    def test_default_105s_cap_defers_and_admits_90s_cooldown(self):
        """Default 105.0s cap defers a 90s harvest cooldown and admits session.send."""
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SO_MCP_SEND_COOLDOWN_MAX_WAIT_SEC", None)
            self.assertEqual(self.client._get_send_cooldown_max_wait_seconds(), 105.0)

            def sleep_and_expire(seconds: float) -> None:
                self.slept.append(seconds)
                self.client._submit_account_cooldowns["acct1"] = 0.0

            self.client._sleep_fn = sleep_and_expire
            api = SimpleNamespace(
                account="acct1",
                last_fast_submit_acked=False,
                last_send_certainty="SUBMITTED",
            )
            send_calls = []

            class FakeCli(_FakeCliBase):
                ChatGPTAPI = Mock(return_value=api)

                @staticmethod
                def send_prompt(_api, conversation_id, _prompt_path):
                    send_calls.append(conversation_id)
                    _api.last_fast_submit_acked = True
                    return 200, None, SimpleNamespace(reply_complete=False, send_truncated=False)

            self.client._cli = FakeCli
            job_id = self._enqueue_send("default-cap-defer-90s")
            self.client._submit_account_cooldowns["acct1"] = time.time() + 90.0
            self.client._execute_job(job_id)

        self.assertEqual(len(self.slept), 1)
        self.assertGreaterEqual(self.slept[0], 89.0)
        self.assertLessEqual(self.slept[0], 92.0)
        self.assertEqual(send_calls, [CONV_ID])
        job = self.client.get_job(principal_id="p1", tenant_id="t1", job_id=job_id)
        self.assertEqual(job["status"], "running")
        self.assertEqual(job["phase"], "harvesting")

    def test_default_105s_cap_fails_closed_at_120s_cooldown(self):
        """Default 105.0s cap fails closed with RESOURCE_EXHAUSTED on a 120s cooldown."""
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SO_MCP_SEND_COOLDOWN_MAX_WAIT_SEC", None)
            self.assertEqual(self.client._get_send_cooldown_max_wait_seconds(), 105.0)

            class FakeCli(_FakeCliBase):
                ChatGPTAPI = Mock()
                send_prompt = Mock()

            self.client._cli = FakeCli
            job_id = self._enqueue_send("default-cap-fail-closed-120s")
            self.client._submit_account_cooldowns["acct1"] = time.time() + 120.0
            self.client._execute_job(job_id)

        self.assertEqual(self.slept, [])
        FakeCli.ChatGPTAPI.assert_not_called()
        FakeCli.send_prompt.assert_not_called()
        job = self.client.get_job(principal_id="p1", tenant_id="t1", job_id=job_id)
        self.assertEqual(job["status"], "failed")
        self.assertFalse(job["outcome_unknown"])
        self.assertEqual(job["error"]["code"], "RESOURCE_EXHAUSTED")
        self.assertTrue(job["error"]["retryable"])


if __name__ == "__main__":
    unittest.main()
