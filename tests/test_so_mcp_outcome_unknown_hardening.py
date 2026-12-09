from __future__ import annotations

import json
import threading
import time
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

from scripts import chatgpt_send
from scripts.chatgpt_send import WorkItemSubmitEvidenceError
from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient
from src.session_ops.direct_client_pkg.common import SessionOpsError
from tests.test_so_mcp_p2_speed import ClientTestCase


CONV_ID = "00000000-0000-4000-8000-000000000099"
USER_MESSAGE_ID = str(uuid.uuid4())
ASSISTANT_MESSAGE_ID = "00000000-0000-4000-8000-000000000098"
PROMPT = "the exact submitted prompt"
SUBMITTED_AT = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _mapping_body():
    return json.dumps({
        "mapping": {
            "user-node": {
                "message": {
                    "id": USER_MESSAGE_ID,
                    "author": {"role": "user"},
                    "content": {"parts": [PROMPT]},
                }
            },
            "assistant-node": {
                "message": {
                    "id": ASSISTANT_MESSAGE_ID,
                    "author": {"role": "assistant"},
                    "status": "finished_successfully",
                    "end_turn": True,
                    "recipient": "all",
                    "content": {"parts": ["verified reply"]},
                }
            },
        }
    })


class TestSendPromptFastSubmit(unittest.TestCase):
    def make_api(self, *, fast_submit):
        api = SimpleNamespace(
            account="acct1",
            is_anon=False,
            fast_submit=fast_submit,
            last_fast_submit_acked=True,
            _prefetched_tail_conv_id=CONV_ID,
            _prefetched_tail_raw='{"mapping":{}}',
            _prefetched_tail="parent-message",
            requirements=Mock(return_value=("requirements-token", "pow-proof")),
            send=Mock(return_value=(
                200,
                "event: message\ndata: {}\n\n",
            )),
            extract_reply_sse_checked=Mock(
                return_value=("partial reply", False, "missing DONE")
            ),
            harvest_mapping_checked=Mock(return_value=("complete reply", True)),
            save_reply=Mock(return_value="/tmp/reply.txt"),
            req=Mock(return_value=(200, '{"mapping":{}}')),
            last_truncated=False,
        )
        return api

    def invoke(self, api):
        with patch.object(
            chatgpt_send, "_sse_conv_ids", return_value=(CONV_ID, [CONV_ID])
        ), patch.object(
            chatgpt_send,
            "reply_digest",
            return_value={
                "message_id": "assistant",
                "parts": 1,
                "chars": len("complete reply"),
                "sha256": __import__("hashlib").sha256(
                    b"complete reply"
                ).hexdigest(),
            },
        ):
            return chatgpt_send._send_prompt_impl(
                api,
                CONV_ID,
                "prompt.txt",
                text="prompt",
                thinking=False,
            )

    def test_fast_submit_ack_skips_synchronous_get_and_returns_incomplete(self):
        api = self.make_api(fast_submit=True)

        status, path, conv = self.invoke(api)

        self.assertEqual(status, 200)
        self.assertEqual(path, "/tmp/reply.txt")
        self.assertIs(conv.reply_complete, False)
        api.req.assert_not_called()
        api.send.assert_called_once()

    def test_fast_submit_truncated_archive_preserves_incompleteness_marker(self):
        api = self.make_api(fast_submit=True)
        api.last_truncated = True

        status, path, conv = self.invoke(api)

        self.assertEqual(status, 200)
        self.assertEqual(path, "/tmp/reply.txt")
        self.assertIs(conv.reply_complete, False)
        api.req.assert_not_called()
        api.save_reply.assert_called_once()
        self.assertIn("回复完整性未证明", str(api.save_reply.call_args))

    def test_fast_submit_landing_mismatch_runs_get_and_quarantine_path(self):
        api = self.make_api(fast_submit=True)
        mismatched_conv_id = "00000000-0000-4000-8000-000000000097"
        with patch.object(
            chatgpt_send, "_sse_conv_ids",
            return_value=(mismatched_conv_id, [mismatched_conv_id]),
        ), patch.object(
            chatgpt_send,
            "reply_digest",
            return_value={
                "message_id": "assistant",
                "parts": 1,
                "chars": len("complete reply"),
                "sha256": __import__("hashlib").sha256(
                    b"complete reply"
                ).hexdigest(),
            },
        ):
            status, _path, _conv = chatgpt_send._send_prompt_impl(
                api,
                CONV_ID,
                "prompt.txt",
                text="prompt",
                thinking=False,
            )

        self.assertEqual(status, chatgpt_send.LANDING_MISMATCH_STATUS)
        api.req.assert_called_once()
        self.assertEqual(api.req.call_args.args[0], "GET")
        self.assertIn(mismatched_conv_id, api.req.call_args.args[1])

    def test_non_fast_submit_still_gets_to_prove_complete_reply(self):
        api = self.make_api(fast_submit=False)

        status, path, conv = self.invoke(api)

        self.assertEqual(status, 200)
        self.assertEqual(path, "/tmp/reply.txt")
        self.assertIs(conv.reply_complete, True)
        api.req.assert_called_once()
        self.assertEqual(api.req.call_args.args[0], "GET")
        self.assertIn(CONV_ID, api.req.call_args.args[1])

    def test_return_after_headers_peeks_sse_and_extracts_conversation_id(self):
        import io
        conv_id = "77777777-7777-4777-8777-777777777777"
        sse_payload = (
            f'data: {{"conversation_id": "{conv_id}", "message": {{"id": "m1"}}}}\n\n'
            'data: [DONE]\n\n'
        ).encode("utf-8")

        class _FakeResp:
            status = 200
            headers = {"Content-Type": "text/event-stream"}
            def __init__(self, raw):
                self._buf = io.BytesIO(raw)
            def read(self, n=-1):
                return self._buf.read(n)
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        api = chatgpt_send.ChatGPTAPI.__new__(chatgpt_send.ChatGPTAPI)
        api.is_anon = False
        api.cookie = ""
        api.token = "tok"
        api.account = "acct1"
        api._opener = Mock()
        api._opener.open.return_value = _FakeResp(sse_payload)

        status, body = api.req(
            "POST",
            "https://chatgpt.com/backend-api/conversation",
            body={"action": "next"},
            return_after_headers=True,
        )
        self.assertEqual(status, 200)
        self.assertEqual(chatgpt_send._extract_conversation_id_from_sse(body), conv_id)

    def test_return_after_headers_peeks_truncated_gzip_sse_and_falls_back_on_error(self):
        import io
        import zlib
        conv_id = "88888888-8888-4888-8888-888888888888"
        comp = zlib.compressobj(6, zlib.DEFLATED, 16 + zlib.MAX_WBITS)
        # Truncated gzip stream (no Z_FINISH / no CRC32 trailer)
        partial_gz = comp.compress(
            f'data: {{"conversation_id": "{conv_id}", "message": {{"id": "m1"}}}}\n\n'.encode("utf-8")
        ) + comp.flush(zlib.Z_SYNC_FLUSH)

        class _FakeGzipResp:
            status = 200
            headers = {"Content-Type": "text/event-stream", "Content-Encoding": "gzip"}
            def __init__(self, raw):
                self._buf = io.BytesIO(raw)
            def read(self, n=-1):
                return self._buf.read(n)
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        api = chatgpt_send.ChatGPTAPI.__new__(chatgpt_send.ChatGPTAPI)
        api.is_anon = False
        api.cookie = ""
        api.token = "tok"
        api.account = "acct1"
        api._opener = Mock()
        api._opener.open.return_value = _FakeGzipResp(partial_gz)

        status, body = api.req(
            "POST",
            "https://chatgpt.com/backend-api/conversation",
            body={"action": "next"},
            return_after_headers=True,
        )
        self.assertEqual(status, 200)
        self.assertEqual(chatgpt_send._extract_conversation_id_from_sse(body), conv_id)

        # Decompress/read error must still return (200, "") without breaking HTTP 200 contract
        class _BoomResp(_FakeGzipResp):
            def read(self, n=-1):
                raise OSError("boom")

        api._opener.open.return_value = _BoomResp(b"")
        status2, body2 = api.req(
            "POST",
            "https://chatgpt.com/backend-api/conversation",
            body={"action": "next"},
            return_after_headers=True,
        )
        self.assertEqual(status2, 200)
        self.assertEqual(body2, "")

    def test_until_done_ignores_inline_done_literal_and_stops_on_line_anchored_done(self):
        import io
        conv_id = "99999999-9999-4999-8999-999999999999"
        asst_id = "12121212-1212-4121-8121-121212121212"
        chunks = [
            (f'data: {{"conversation_id": "{conv_id}", "message": {{"id": "{asst_id}", "author": {{"role": "assistant"}}, "content": {{"parts": ["example data: [DONE] text"]}}}}}}\n\n').encode("utf-8"),
            b'data: [DONE]\n\n',
        ]

        class _ChunkResp:
            status = 200
            headers = {"Content-Type": "text/event-stream"}
            def __init__(self, parts):
                self._parts = list(parts)
            def read(self, n=-1):
                return self._parts.pop(0) if self._parts else b""

        sink = []
        resp = _ChunkResp(chunks)
        acked = chatgpt_send.ChatGPTAPI._read_stream_until_ack(resp, sink, until_done=True)
        self.assertTrue(acked)
        self.assertEqual(len(sink), 2)
        self.assertEqual(
            chatgpt_send._extract_assistant_message_id_from_sse(b"".join(sink).decode("utf-8")),
            asst_id,
        )


class TestSessionCreateReconciliation(unittest.TestCase):
    def make_api(self):
        api = SimpleNamespace(
            account="acct1",
            is_anon=False,
            last_failure_retry_after=30.0,
            req=Mock(),
            list_conversations=Mock(),
            harvest_mapping_checked=Mock(
                return_value=("verified reply", True)
            ),
            save_reply=Mock(return_value="/tmp/archived-reply.txt"),
        )
        return api

    def invoke(self, api, *, conversation_id=CONV_ID):
        with patch.object(
            chatgpt_send,
            "_verify_work_item_mapping",
            return_value=ASSISTANT_MESSAGE_ID,
        ), patch.object(
            chatgpt_send,
            "reply_digest",
            return_value={
                "chars": len("verified reply"),
                "sha256": __import__("hashlib").sha256(
                    b"verified reply"
                ).hexdigest(),
            },
        ), patch.object(
            chatgpt_send,
            "_read_work_item_reply_archive",
            return_value={"archive_verified": True},
        ):
            return chatgpt_send.reconcile_session_create(
                api,
                "prompt.txt",
                PROMPT,
                USER_MESSAGE_ID,
                SUBMITTED_AT,
                conversation_id=conversation_id,
            )

    def test_candidate_get_retries_429_and_503_then_succeeds_get_only(self):
        api = self.make_api()
        body = _mapping_body()
        def get_side_effect(*_args, **_kwargs):
            if api.req.call_count == 1:
                api.last_failure_retry_after = 30.0
                return 429, "rate limited"
            if api.req.call_count == 2:
                return 503, "unavailable"
            return 200, body

        api.req.side_effect = get_side_effect

        with patch.object(chatgpt_send.time, "sleep") as sleep:
            result = self.invoke(api)

        self.assertEqual(result["conversation_id"], CONV_ID)
        self.assertEqual(result["reply_state"], "captured")
        self.assertEqual(api.req.call_count, 3)
        self.assertEqual(
            [call.args[0] for call in api.req.call_args_list],
            ["GET", "GET", "GET"],
        )
        self.assertTrue(all(
            call.args[0] != "POST" for call in api.req.call_args_list
        ))
        self.assertEqual(
            [call.args[0] for call in sleep.call_args_list],
            [10.0, 2.0],
        )

    def test_conversation_list_retries_429_then_reconciles(self):
        api = self.make_api()
        body = _mapping_body()
        def list_side_effect(*_args, **_kwargs):
            if api.list_conversations.call_count == 1:
                api.last_failure_retry_after = 30.0
                return [], 429, None
            return [{"id": CONV_ID, "updated": SUBMITTED_AT}], 200, None

        api.list_conversations.side_effect = list_side_effect
        api.req.return_value = (200, body)

        with patch.object(chatgpt_send.time, "sleep") as sleep:
            result = self.invoke(api, conversation_id=None)

        self.assertEqual(result["conversation_id"], CONV_ID)
        self.assertEqual(api.list_conversations.call_count, 2)
        api.req.assert_called_once()
        self.assertEqual(api.req.call_args.args[0], "GET")
        sleep.assert_called_once_with(10.0)

    def test_candidate_get_without_retry_after_does_not_reuse_stale_value(self):
        api = self.make_api()
        api.last_failure_retry_after = 30.0
        api.req.side_effect = [(429, "rate limited"), (404, "not found")]

        with patch.object(chatgpt_send.time, "sleep") as sleep:
            with self.assertRaises(WorkItemSubmitEvidenceError) as raised:
                self.invoke(api)

        self.assertEqual(raised.exception.code, "OUTCOME_UNKNOWN")
        self.assertEqual(api.req.call_count, 2)
        sleep.assert_called_once_with(1.0)

    def test_boolean_candidate_statuses_fail_closed_without_retry(self):
        for boolean_status in (False, True):
            with self.subTest(status=boolean_status):
                api = self.make_api()
                api.req.return_value = (boolean_status, "boolean status")

                with patch.object(chatgpt_send.time, "sleep") as sleep:
                    with self.assertRaises(WorkItemSubmitEvidenceError) as raised:
                        self.invoke(api)

                self.assertEqual(raised.exception.code, "OUTCOME_UNKNOWN")
                self.assertEqual(api.req.call_count, 1)
                sleep.assert_not_called()

    def test_four_failed_conversation_list_attempts_raise_unknown(self):
        api = self.make_api()
        api.list_conversations.side_effect = [
            ([], 429, None),
            ([], 429, None),
            ([], 429, None),
            ([], 429, None),
        ]

        with patch.object(chatgpt_send.time, "sleep") as sleep:
            with self.assertRaises(WorkItemSubmitEvidenceError) as raised:
                self.invoke(api, conversation_id=None)

        self.assertEqual(raised.exception.code, "OUTCOME_UNKNOWN")
        self.assertEqual(api.list_conversations.call_count, 4)
        self.assertEqual(sleep.call_count, 3)
        api.req.assert_not_called()

    def test_non_retryable_candidate_404_fails_closed_without_sleep(self):
        api = self.make_api()
        api.req.return_value = (404, "not found")

        with patch.object(chatgpt_send.time, "sleep") as sleep:
            with self.assertRaises(WorkItemSubmitEvidenceError) as raised:
                self.invoke(api)

        self.assertEqual(raised.exception.code, "OUTCOME_UNKNOWN")
        self.assertEqual(api.req.call_count, 1)
        self.assertEqual(api.req.call_args.args[0], "GET")
        sleep.assert_not_called()


class TestHarvest429Hardening(ClientTestCase):
    def setUp(self):
        super().setUp()
        self.client = self.make_client(enable_async_harvest=False)
        for name in ("ChatGPTAPI", "_scan_mapping"):
            original = getattr(self.client._cli, name)
            self.addCleanup(setattr, self.client._cli, name, original)
        self.client._jitter_fn = lambda _low, _high: 2.5

    def insert_harvest_job(self, *, submitted_at=None, attempts=0):
        submitted_at = submitted_at or (
            datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        )
        with self.client._connect() as conn:
            conn.execute(
                """INSERT INTO chatgpt_jobs (
                    job_id, tenant_id, principal_id, operation,
                    idempotency_key, status, conversation_id,
                    requested_account, resolved_account, created_at,
                    started_at, submitted_at, harvest_after,
                    harvest_attempts, phase, outcome_unknown
                ) VALUES (
                    'job-hardening', 't1', 'p1', 'session.send',
                    'key-hardening', 'running', ?, 'auto', 'acct1', ?,
                    ?, ?, ?, ?, 'harvesting', 0
                )""",
                (
                    CONV_ID,
                    submitted_at,
                    submitted_at,
                    submitted_at,
                    submitted_at,
                    attempts,
                ),
            )
            return conn.execute(
                "SELECT * FROM chatgpt_jobs WHERE job_id='job-hardening'"
            ).fetchone()

    def saved_job(self):
        with self.client._connect() as conn:
            return conn.execute(
                "SELECT * FROM chatgpt_jobs WHERE job_id='job-hardening'"
            ).fetchone()

    def test_rate_limit_progresses_to_120_cap_and_caps_retry_after(self):
        first = self.client._record_harvest_rate_limit("acct1")
        second = self.client._record_harvest_rate_limit("acct1")
        third = self.client._record_harvest_rate_limit("acct1")
        fourth = self.client._record_harvest_rate_limit("acct1")
        retry_after = self.client._record_harvest_rate_limit(
            "acct2", retry_after=500.0
        )

        self.assertEqual(first[1], 62.5)
        self.assertEqual(second[1], 92.5)
        self.assertEqual(third[1], 122.5)
        self.assertEqual(fourth[1], 122.5)
        self.assertEqual(retry_after[1], 182.5)
        self.assertEqual(self.client._harvest_account_429_strikes["acct1"], 4)

    def test_concurrent_rate_limits_do_not_lose_strike_increments(self):
        thread_count = 12
        barrier = threading.Barrier(thread_count)
        errors = []

        def record_rate_limit():
            try:
                barrier.wait(timeout=5)
                self.client._record_harvest_rate_limit("acct1")
            except BaseException as exc:
                errors.append(exc)

        threads = [
            threading.Thread(target=record_rate_limit)
            for _ in range(thread_count)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

        self.assertFalse(errors)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(
            self.client._harvest_account_429_strikes["acct1"],
            thread_count,
        )

    def test_successful_http_200_clears_account_rate_limit_strikes(self):
        self.insert_harvest_job()
        with self.client._connect() as conn:
            conn.execute(
                "UPDATE chatgpt_jobs SET base_asst_count=0 WHERE job_id='job-hardening'"
            )
        row = self.saved_job()
        self.client._harvest_account_429_strikes["acct1"] = 3
        self.client._cli.ChatGPTAPI = Mock()
        api = self.client._cli.ChatGPTAPI.return_value
        api.live_tail_once.return_value = (
            None,
            '{"mapping":{}}',
            200,
            None,
        )
        self.client._cli._scan_mapping = Mock(
            return_value=([(ASSISTANT_MESSAGE_ID, "assistant", "reply")], True)
        )

        self.client._harvest_one(row)

        # Issue #420: harvest completion uses gradual strike decay (_record_harvest_incomplete_200),
        # never instantly resetting multi-strike accounts to 0 on a single 200.
        self.assertEqual(self.client._harvest_account_429_strikes["acct1"], 3)
        self.assertEqual(self.client._harvest_account_clean_streaks["acct1"], 1)
        self.assertEqual(self.saved_job()["status"], "succeeded")

    def test_stale_http_200_does_not_clear_newer_429_strike(self):
        row = self.insert_harvest_job()
        self.client._cli.ChatGPTAPI = Mock()
        api = self.client._cli.ChatGPTAPI.return_value

        def stale_request_returns_200(*_args, **_kwargs):
            self.client._record_harvest_rate_limit("acct1")
            return None, '{"mapping":{}}', 200, None

        api.live_tail_once.side_effect = stale_request_returns_200
        self.client._cli._scan_mapping = Mock(
            return_value=([(ASSISTANT_MESSAGE_ID, "assistant", "reply")], True)
        )

        self.client._harvest_one(row)

        self.assertEqual(self.client._harvest_account_429_strikes["acct1"], 1)

    def test_same_account_waiting_harvest_get_rechecks_cooldown_after_429(self):
        row = self.insert_harvest_job()
        self.client._cli.ChatGPTAPI = Mock()
        api = self.client._cli.ChatGPTAPI.return_value
        request_entered = threading.Event()
        release_request = threading.Event()
        second_waiting_for_lock = threading.Event()
        errors = []
        original_get_lock = self.client._get_harvest_get_lock

        def live_tail_once(*_args, **_kwargs):
            request_entered.set()
            if not release_request.wait(timeout=5):
                raise TimeoutError("timed out waiting to release first harvest GET")
            return None, None, 429, "rate limited"

        api.live_tail_once.side_effect = live_tail_once

        def tracked_get_lock(account):
            lock = original_get_lock(account)
            if threading.current_thread().name == "harvest-worker-a":
                second_waiting_for_lock.set()
            return lock

        self.client._get_harvest_get_lock = tracked_get_lock

        def run_harvest():
            try:
                self.client._harvest_one(row)
            except BaseException as exc:
                errors.append(exc)

        worker_b = threading.Thread(target=run_harvest, name="harvest-worker-b")
        worker_a = threading.Thread(target=run_harvest, name="harvest-worker-a")
        worker_b.start()
        self.assertTrue(request_entered.wait(timeout=5))
        worker_a.start()
        self.assertTrue(second_waiting_for_lock.wait(timeout=5))
        release_request.set()
        worker_b.join(timeout=10)
        worker_a.join(timeout=10)

        self.assertFalse(worker_b.is_alive())
        self.assertFalse(worker_a.is_alive())
        self.assertFalse(errors)
        api.live_tail_once.assert_called_once()
        self.assertGreater(
            datetime.fromisoformat(
                self.saved_job()["harvest_after"].replace("Z", "+00:00")
            ).timestamp(),
            time.time(),
        )

    def test_active_cooldown_persists_harvest_after_without_attempt_or_probe(self):
        row = self.insert_harvest_job(attempts=7)
        self.client._harvest_account_cooldowns["acct1"] = time.time() + 120.0
        self.client._cli.ChatGPTAPI = Mock()

        self.client._harvest_one(row)

        saved = self.saved_job()
        self.assertEqual(saved["harvest_attempts"], 7)
        self.assertIsNotNone(saved["harvest_after"])
        self.assertGreater(
            datetime.fromisoformat(saved["harvest_after"].replace("Z", "+00:00")).timestamp(),
            time.time(),
        )
        self.client._cli.ChatGPTAPI.assert_not_called()

    def test_http_429_schedules_without_burning_attempt_and_deadline_still_wins(self):
        row = self.insert_harvest_job(attempts=4)
        self.client._cli.ChatGPTAPI = Mock()
        api = self.client._cli.ChatGPTAPI.return_value
        api.live_tail_once.return_value = (None, None, 429, "rate limited")

        self.client._harvest_one(row)

        saved = self.saved_job()
        self.assertEqual(saved["harvest_attempts"], 4)
        self.assertIsNotNone(saved["harvest_after"])
        self.assertGreater(
            datetime.fromisoformat(saved["harvest_after"].replace("Z", "+00:00")).timestamp(),
            time.time(),
        )

        old = datetime.now(timezone.utc) - timedelta(seconds=1801)
        old_stamp = old.isoformat().replace("+00:00", "Z")
        with self.client._connect() as conn:
            conn.execute(
                "UPDATE chatgpt_jobs SET submitted_at=? WHERE job_id='job-hardening'",
                (old_stamp,),
            )
        expired = self.saved_job()
        with patch.object(self.client, "_notify_events_dispatcher") as notify:
            self.client._harvest_one(expired)
        terminal = self.saved_job()
        self.assertEqual(terminal["status"], "failed")
        self.assertEqual(terminal["outcome_unknown"], 1)
        self.assertEqual(json.loads(terminal["error_json"])["code"], "OUTCOME_UNKNOWN")
        notify.assert_called_once()


class TestCooldownSchedulingAndPrePostTail(ClientTestCase):
    def setUp(self):
        super().setUp()
        self.client = self.make_client(enable_async_harvest=True)
        for name in ("ChatGPTAPI", "is_unavailable", "send_prompt"):
            original = getattr(self.client._cli, name)
            self.addCleanup(setattr, self.client._cli, name, original)
        self.client._jitter_fn = lambda _low, _high: 2.0
        self.client._store_owner(CONV_ID, "t1", "p1", "acct1")

    def job_row(self):
        with self.client._connect() as conn:
            exists = conn.execute("SELECT 1 FROM chatgpt_jobs WHERE job_id='job-hardening'").fetchone()
        if exists is None:
            self.insert_running_job()
        with self.client._connect() as conn:
            attempt = conn.execute("SELECT 1 FROM chatgpt_session_send_attempts WHERE job_id='job-hardening'").fetchone()
            if attempt is None:
                conn.execute(
                    "INSERT INTO chatgpt_session_send_attempts(job_id,attempt_id,idempotency_key,state,created_at,updated_at) VALUES('job-hardening','ssa-hardening','key-hardening','PREPARED',?,?)",
                    (datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"), datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")),
                )
        return {
            "job_id": "job-hardening",
            "operation": "session.send",
            "tenant_id": "t1",
            "principal_id": "p1",
            "requested_account": "auto",
            "conversation_id": CONV_ID,
            "prompt_path": "prompt.txt",
            "active_attempt_id": None,
        }

    def insert_running_job(self):
        stamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        with self.client._connect() as conn:
            conn.execute(
                """INSERT INTO chatgpt_jobs (
                    job_id, tenant_id, principal_id, operation,
                    idempotency_key, status, conversation_id,
                    requested_account, resolved_account, created_at,
                    started_at, submitted_at, harvest_after,
                    harvest_attempts, phase, outcome_unknown
                ) VALUES (
                    'job-hardening', 't1', 'p1', 'session.send',
                    'key-hardening', 'running', ?, 'auto', 'acct1', ?,
                    ?, ?, ?, 0, 'running', 0
                )""",
                (CONV_ID, stamp, stamp, stamp, stamp),
            )

    def test_execute_job_schedules_harvest_after_account_cooldown(self):
        self.insert_running_job()
        cooldown_until = time.time() + 90.0
        self.client._harvest_account_cooldowns["acct1"] = cooldown_until
        row = self.job_row()
        self.client._claim_job = Mock(return_value=row)
        self.client._run_operation = Mock(return_value={
            "_harvest_pending": True,
            "conversation_id": CONV_ID,
            "account": "acct1",
        })

        self.client._execute_job("job-hardening")

        with self.client._connect() as conn:
            saved = conn.execute(
                "SELECT phase, harvest_after FROM chatgpt_jobs "
                "WHERE job_id='job-hardening'"
            ).fetchone()
        scheduled = datetime.fromisoformat(
            saved["harvest_after"].replace("Z", "+00:00")
        ).timestamp()
        self.assertEqual(saved["phase"], "harvesting")
        self.assertGreater(scheduled, cooldown_until)

    def test_format_harvest_after_ceil_rounds_fractional_epoch_up(self):
        self.assertEqual(
            self.client._format_harvest_after(1000.1),
            "1970-01-01T00:16:41Z",
        )

    def run_session_send(self, *, cooldown_until, history_status=200):
        self.client._harvest_account_cooldowns["acct1"] = cooldown_until
        api = SimpleNamespace(
            account="acct1",
            live_tail_once=Mock(
                return_value=(None, None, history_status, "history response")
            ),
            last_fast_submit_acked=False,
            last_failure_retry_after=25.0,
        )
        self.client._cli.ChatGPTAPI = Mock(return_value=api)
        self.client._cli.is_unavailable = Mock(return_value=False)
        self.client._active_accounts = Mock(return_value=["acct1"])
        self.client._load_rotation_state = Mock(return_value={})
        self.client._scan_mapping = Mock(return_value=([], True))
        self.client._record_harvest_rate_limit = Mock(
            wraps=self.client._record_harvest_rate_limit
        )

        def send_prompt(_api, _conversation_id, _prompt_path):
            _api.last_fast_submit_acked = True
            return 200, None, SimpleNamespace(
                reply_complete=False,
                send_truncated=False,
            )

        self.client._cli.send_prompt = Mock(side_effect=send_prompt)
        result = self.client._run_operation(self.job_row())
        return api, result

    def test_session_send_skips_pre_post_tail_during_account_cooldown(self):
        # Track 1 P0: harvest GET 429 cooldown is decoupled from submit/POST cooldown,
        # so session.send proceeds without issuing a pre-post tail GET.
        api, result = self.run_session_send(
            cooldown_until=time.time() + 120.0,
            history_status=200,
        )
        api.live_tail_once.assert_not_called()
        self.assertTrue(getattr(api, "_skip_pre_post_tail", False))
        self.assertTrue(result["_harvest_pending"])

        # Submit/POST 429 cooldown still fails fast with retryable RESOURCE_EXHAUSTED
        # before constructing ChatGPTAPI (isolated from harvest cooldown).
        self.client._record_submit_rate_limit("acct1", time.time() + 120.0)
        with self.assertRaises(SessionOpsError) as ctx:
            self.run_session_send(
                cooldown_until=0.0,
                history_status=200,
            )

        self.assertEqual(ctx.exception.code, "RESOURCE_EXHAUSTED")
        self.assertTrue(ctx.exception.retryable)
        self.client._cli.ChatGPTAPI.assert_not_called()

    def test_session_send_records_cooldown_when_pre_post_tail_returns_429(self):
        self.insert_running_job()
        with self.client._connect() as conn:
            self.client._upsert_conversation_snapshot_in_conn(
                conn,
                conversation_id=CONV_ID,
                tenant_id="t1",
                principal_id="p1",
                account="acct1",
                messages=[{"message_id": "msg-prev-1", "role": "assistant", "content": "prev", "created_at": "2026-12-05T10:00:00Z"}],
                complete=True,
                source="test_seed",
            )
        api, result = self.run_session_send(
            cooldown_until=0.0,
            history_status=429,
        )

        # Zero upstream pre-post GET: reads local snapshot instead and skips live_tail_once.
        api.live_tail_once.assert_not_called()
        self.assertTrue(getattr(api, "_skip_pre_post_tail", False))
        self.assertEqual(getattr(api, "_prefetched_tail", None), "msg-prev-1")
        with self.client._connect() as conn:
            saved = conn.execute(
                "SELECT base_asst_count FROM chatgpt_jobs "
                "WHERE job_id='job-hardening'"
            ).fetchone()
        self.assertEqual(saved["base_asst_count"], 1)
        self.assertTrue(result["_harvest_pending"])

    def test_session_send_pre_post_200_clears_only_preexisting_rate_limit_strikes(self):
        self.client._harvest_account_429_generations["acct1"] = 4
        self.client._harvest_account_429_strikes["acct1"] = 2
        api, result = self.run_session_send(
            cooldown_until=0.0,
            history_status=200,
        )

        # No upstream pre-post GET is issued on session.send, so strikes are untouched until harvest GET.
        api.live_tail_once.assert_not_called()
        self.assertTrue(getattr(api, "_skip_pre_post_tail", False))
        self.assertEqual(
            self.client._harvest_account_429_strikes.get("acct1", 0),
            2,
        )
        self.assertTrue(result["_harvest_pending"])

        # A 429 arriving while the successful GET is in flight advances the
        # generation, so clearing with the GET's older generation is stale.
        self.client._harvest_account_429_strikes["acct1"] = 2
        self.client._harvest_account_429_generations["acct1"] = 5
        self.client._clear_harvest_rate_limit_strikes("acct1", 4)
        self.assertEqual(
            self.client._harvest_account_429_strikes["acct1"],
            2,
        )

    def test_session_create_sse_done_finalizes_without_get_and_seeds_snapshot(self):
        job_id = "job-sse-done"
        attempt_id = "att_" + "a" * 36
        prompt_file = self.runtime / "create-sse-done.txt"
        prompt_file.write_text("Ping", encoding="utf-8")
        now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        with self.client._connect() as conn:
            conn.execute(
                """INSERT INTO chatgpt_jobs (
                    job_id, tenant_id, principal_id, operation, idempotency_key,
                    status, conversation_id, requested_account, resolved_account,
                    prompt_path, created_at, started_at, submitted_at, phase,
                    active_attempt_id
                ) VALUES (?,?,?,?,?,'running',NULL,'auto','acct1',?,?,?,?,'submitted',NULL)""",
                (job_id, "t1", "p1", "session.create", "99999999-9999-4999-8999-999999999999",
                 str(prompt_file), now_iso, now_iso, now_iso),
            )
            conn.execute(
                "INSERT INTO chatgpt_session_create_attempts(attempt_id, job_id, created_at) VALUES(?,?,?)",
                (attempt_id, job_id, now_iso),
            )
            conn.execute(
                "UPDATE chatgpt_jobs SET active_attempt_id=? WHERE job_id=?",
                (attempt_id, job_id),
            )
            conn.execute(
                """INSERT INTO chatgpt_session_create_receipts(
                    attempt_id, job_id, tenant_id, principal_id, requested_account,
                    account, state, user_message_id, submitted_at, http_status, created_at
                ) VALUES (?,?,?,?,?,?,'SUBMITTED',?,?,200,?)""",
                (attempt_id, job_id, "t1", "p1", "auto", "acct1", USER_MESSAGE_ID, now_iso, now_iso),
            )
            job_row = conn.execute("SELECT * FROM chatgpt_jobs WHERE job_id=?", (job_id,)).fetchone()

        archive_path = self.runtime / "sse-done-archive.md"

        def fake_save_reply(_conv, _label, text, archive_key=None):
            archive_path.write_text(text, encoding="utf-8")
            return str(archive_path)

        def fake_create(_prompt_path, **kwargs):
            out = kwargs["result_out"]
            out.clear()
            out.update({
                "terminal_cause": "SSE_DONE",
                "conversation_id": CONV_ID,
                "account": "acct1",
                "sse_reply_text": "Pong. Ready.",
                "outcomes": {"acct1": 200},
            })
            return 0

        api_mock = SimpleNamespace(save_reply=fake_save_reply)
        with patch.object(self.client, "_validate_create_account", return_value=["acct1"]), patch.object(
            self.client._cli, "load_rotation", return_value={}
        ), patch.object(
            self.client._cli, "create_chat_rotating", side_effect=fake_create
        ), patch.object(
            self.client._cli, "ChatGPTAPI", return_value=api_mock
        ), patch.object(
            self.client._cli, "reconcile_session_create", side_effect=AssertionError("must not GET")
        ):
            res = self.client._run_operation(job_row)

        self.assertTrue(res["_terminalized"])
        self.assertEqual(res["conversation_id"], CONV_ID)
        self.assertEqual(res["reply_source"], "sse_done")
        with self.client._connect() as conn:
            job = conn.execute("SELECT status, phase, conversation_id FROM chatgpt_jobs WHERE job_id=?", (job_id,)).fetchone()
            rcpt = conn.execute("SELECT state, conversation_id, archive_size FROM chatgpt_session_create_receipts WHERE job_id=?", (job_id,)).fetchone()
            snap = conn.execute("SELECT complete, messages_json FROM chatgpt_conversation_snapshots WHERE conversation_id=?", (CONV_ID,)).fetchone()
        self.assertEqual(job["status"], "succeeded")
        self.assertEqual(job["conversation_id"], CONV_ID)
        self.assertEqual(rcpt["state"], "FINALIZED")
        self.assertEqual(rcpt["conversation_id"], CONV_ID)
        self.assertGreater(rcpt["archive_size"], 0)
        self.assertIsNotNone(snap)
        self.assertEqual(snap["complete"], 1)

    def test_session_create_sse_done_rolls_back_when_job_not_running(self):
        job_id = "job-sse-done-raced"
        attempt_id = "att_" + "b" * 36
        prompt_file = self.runtime / "create-sse-raced.txt"
        prompt_file.write_text("Ping", encoding="utf-8")
        now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        with self.client._connect() as conn:
            conn.execute(
                """INSERT INTO chatgpt_jobs (
                    job_id, tenant_id, principal_id, operation, idempotency_key,
                    status, conversation_id, requested_account, resolved_account,
                    prompt_path, created_at, started_at, submitted_at, phase,
                    active_attempt_id
                ) VALUES (?,?,?,?,?,'failed',NULL,'auto','acct1',?,?,?,?,'failed',NULL)""",
                (job_id, "t1", "p1", "session.create", "88888888-8888-4888-8888-888888888881",
                 str(prompt_file), now_iso, now_iso, now_iso),
            )
            conn.execute(
                "INSERT INTO chatgpt_session_create_attempts(attempt_id, job_id, created_at) VALUES(?,?,?)",
                (attempt_id, job_id, now_iso),
            )
            conn.execute(
                "UPDATE chatgpt_jobs SET active_attempt_id=? WHERE job_id=?",
                (attempt_id, job_id),
            )
            conn.execute(
                """INSERT INTO chatgpt_session_create_receipts(
                    attempt_id, job_id, tenant_id, principal_id, requested_account,
                    account, state, user_message_id, submitted_at, http_status, created_at
                ) VALUES (?,?,?,?,?,?,'SUBMITTED',?,?,200,?)""",
                (attempt_id, job_id, "t1", "p1", "auto", "acct1", USER_MESSAGE_ID, now_iso, now_iso),
            )
            job_row = conn.execute("SELECT * FROM chatgpt_jobs WHERE job_id=?", (job_id,)).fetchone()

        archive_path = self.runtime / "sse-done-raced-archive.md"
        def fake_save_reply(_conv, _label, text, archive_key=None):
            archive_path.write_text(text, encoding="utf-8")
            return str(archive_path)

        def fake_create(_prompt_path, **kwargs):
            out = kwargs["result_out"]
            out.clear()
            out.update({
                "terminal_cause": "SSE_DONE",
                "conversation_id": CONV_ID,
                "account": "acct1",
                "sse_reply_text": "Pong. Ready.",
                "outcomes": {"acct1": 200},
            })
            return 0

        api_mock = SimpleNamespace(save_reply=fake_save_reply)
        with patch.object(self.client, "_validate_create_account", return_value=["acct1"]), patch.object(
            self.client._cli, "load_rotation", return_value={}
        ), patch.object(
            self.client._cli, "create_chat_rotating", side_effect=fake_create
        ), patch.object(
            self.client._cli, "ChatGPTAPI", return_value=api_mock
        ):
            res = self.client._run_operation(job_row)

        self.assertTrue(res.get("_reconcile_pending"))
        with self.client._connect() as conn:
            rcpt = conn.execute("SELECT state FROM chatgpt_session_create_receipts WHERE job_id=?", (job_id,)).fetchone()
            snap = conn.execute("SELECT 1 FROM chatgpt_conversation_snapshots WHERE conversation_id=?", (CONV_ID,)).fetchone()
        self.assertEqual(rcpt["state"], "SUBMITTED")
        self.assertIsNone(snap)


class TestSessionCreate429HarvestDeferral(ClientTestCase):
    def setUp(self):
        super().setUp()
        self.client = self.make_client(enable_async_harvest=True)
        self.client._jitter_fn = lambda _low, _high: 2.0

    def insert_submitted_create_job(
        self,
        *,
        job_id="job-create-429",
        attempt_id="sca_11111111111111111111111111111111",
        account="acct1",
        conv_id=CONV_ID,
        phase="submitting",
        submitted_at=None,
    ):
        submitted_at = submitted_at or (
            datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        )
        prompts_dir = self.runtime / "prompts"
        prompts_dir.mkdir(parents=True, exist_ok=True)
        prompt_file = prompts_dir / f"{uuid.uuid4().hex}.txt"
        prompt_file.write_text(PROMPT, encoding="utf-8")
        with self.client._connect() as conn:
            conn.execute(
                """INSERT INTO chatgpt_jobs (
                    job_id, tenant_id, principal_id, operation,
                    idempotency_key, status, conversation_id,
                    requested_account, resolved_account, prompt_path,
                    created_at, started_at, submitted_at, harvest_after,
                    harvest_attempts, phase, outcome_unknown,
                    active_attempt_id
                ) VALUES (
                    ?, 't1', 'p1', 'session.create',
                    ?, 'running', ?, ?, ?, ?,
                    ?, ?, ?, ?, 0, ?, 0, NULL
                )""",
                (
                    job_id,
                    f"key-{job_id}",
                    conv_id,
                    account,
                    account,
                    str(prompt_file),
                    submitted_at,
                    submitted_at,
                    submitted_at,
                    submitted_at,
                    phase,
                ),
            )
            conn.execute(
                "INSERT INTO chatgpt_session_create_attempts(attempt_id, job_id, created_at) "
                "VALUES (?, ?, ?)",
                (attempt_id, job_id, submitted_at),
            )
            conn.execute(
                "UPDATE chatgpt_jobs SET active_attempt_id=? WHERE job_id=?",
                (attempt_id, job_id),
            )
            conn.execute(
                """INSERT INTO chatgpt_session_create_receipts (
                    attempt_id, job_id, tenant_id, principal_id,
                    requested_account, account, state, user_message_id,
                    submitted_at, http_status, created_at
                ) VALUES (?, ?, 't1', 'p1', ?, ?, 'SUBMITTED', ?, ?, 200, ?)""",
                (
                    attempt_id,
                    job_id,
                    account,
                    account,
                    USER_MESSAGE_ID,
                    submitted_at,
                    submitted_at,
                ),
            )
            row = conn.execute(
                "SELECT * FROM chatgpt_jobs WHERE job_id=?", (job_id,)
            ).fetchone()
        return row, prompt_file

    def test_reconcile_defers_immediately_when_account_in_harvest_cooldown(self):
        row, _prompt = self.insert_submitted_create_job(conv_id=None)
        self.client._harvest_account_cooldowns["acct1"] = time.time() + 90.0
        with patch.object(self.client._cli, "reconcile_session_create") as mock_reconcile:
            result = self.client._reconcile_session_create(
                row, conversation_id=CONV_ID
            )
            mock_reconcile.assert_not_called()

        self.assertTrue(result["_reconcile_pending"])
        self.assertNotIn("_harvest_pending", result)
        self.assertEqual(result["conversation_id"], CONV_ID)
        self.assertEqual(result["account"], "acct1")

    def test_reconcile_429_records_cooldown_and_defers_to_harvest(self):
        row, _prompt = self.insert_submitted_create_job(conv_id=None)
        err = WorkItemSubmitEvidenceError(
            "OUTCOME_UNKNOWN",
            "candidate conversation GET failed during session.create reconciliation",
            True,
            status=429,
        )
        err.retry_after = 24.0
        with patch.object(self.client._cli, "ChatGPTAPI"), patch.object(
            self.client._cli, "load_prompt_text", return_value=PROMPT
        ), patch.object(
            self.client._cli, "reconcile_session_create", side_effect=err
        ):
            result = self.client._reconcile_session_create(
                row, conversation_id=CONV_ID
            )

        self.assertTrue(result["_reconcile_pending"])
        self.assertEqual(result["conversation_id"], CONV_ID)
        self.assertEqual(result["account"], "acct1")
        self.assertGreater(
            self.client._harvest_account_cooldowns["acct1"],
            time.time(),
        )
        self.assertEqual(
            self.client._harvest_account_429_strikes["acct1"], 1
        )

    def test_reconcile_non_429_still_fails_closed_outcome_unknown(self):
        row, _prompt = self.insert_submitted_create_job(conv_id=None)
        err = WorkItemSubmitEvidenceError(
            "OUTCOME_UNKNOWN",
            "candidate conversation GET failed during session.create reconciliation",
            True,
            status=404,
        )
        with patch.object(self.client._cli, "ChatGPTAPI"), patch.object(
            self.client._cli, "load_prompt_text", return_value=PROMPT
        ), patch.object(
            self.client._cli, "reconcile_session_create", side_effect=err
        ):
            with self.assertRaises(Exception) as raised:
                self.client._reconcile_session_create(row, conversation_id=CONV_ID)
        self.assertEqual(getattr(raised.exception, "code", None), "OUTCOME_UNKNOWN")

    def test_harvest_one_finalizes_deferred_session_create(self):
        row, prompt_file = self.insert_submitted_create_job(
            phase="harvesting", conv_id=CONV_ID
        )
        archive_file = self.runtime / "reply-create.md"
        archive_file.write_text("verified reply", encoding="utf-8")
        with patch.object(self.client._cli, "ChatGPTAPI"), patch.object(
            self.client._cli, "load_prompt_text", return_value=PROMPT
        ), patch.object(
            self.client._cli,
            "reconcile_session_create",
            return_value={
                "conversation_id": CONV_ID,
                "account": "acct1",
                "response_chars": 14,
                "reply_state": "captured",
                "archive_path": str(archive_file),
                "archive_sha256": "a" * 64,
                "archive_size": 14,
            },
        ):
            self.client._harvest_one(row)

        with self.client._connect() as conn:
            job = conn.execute(
                "SELECT status, phase, conversation_id, resolved_account, prompt_path "
                "FROM chatgpt_jobs WHERE job_id=?",
                (row["job_id"],),
            ).fetchone()
            receipt = conn.execute(
                "SELECT state, conversation_id FROM chatgpt_session_create_receipts "
                "WHERE job_id=?",
                (row["job_id"],),
            ).fetchone()
        self.assertEqual(job["status"], "succeeded")
        self.assertEqual(job["phase"], "completed")
        self.assertEqual(job["conversation_id"], CONV_ID)
        self.assertEqual(job["resolved_account"], "acct1")
        self.assertIsNone(job["prompt_path"])
        self.assertFalse(prompt_file.exists())
        self.assertEqual(receipt["state"], "FINALIZED")
        self.assertEqual(receipt["conversation_id"], CONV_ID)

    def test_harvest_one_uses_receipt_peek_conv_id_when_job_conv_id_is_null(self):
        row, _prompt = self.insert_submitted_create_job(
            phase="harvesting", conv_id=None
        )
        with self.client._connect() as conn:
            conn.execute(
                "UPDATE chatgpt_session_create_receipts "
                "SET conversation_id=COALESCE(NULLIF(conversation_id,''),?) "
                "WHERE job_id=? AND state='SUBMITTED'",
                (CONV_ID, row["job_id"]),
            )
        archive_file = self.runtime / "reply-create-peek.md"
        archive_file.write_text("verified reply", encoding="utf-8")
        mock_reconcile = Mock(
            return_value={
                "conversation_id": CONV_ID,
                "account": "acct1",
                "response_chars": 14,
                "reply_state": "captured",
                "archive_path": str(archive_file),
                "archive_sha256": "b" * 64,
                "archive_size": 14,
            }
        )
        with patch.object(self.client._cli, "ChatGPTAPI"), patch.object(
            self.client._cli, "load_prompt_text", return_value=PROMPT
        ), patch.object(
            self.client._cli, "reconcile_session_create", mock_reconcile
        ):
            self.client._harvest_one(row)

        mock_reconcile.assert_called_once()
        self.assertEqual(mock_reconcile.call_args.kwargs.get("conversation_id"), CONV_ID)
        with self.client._connect() as conn:
            job = conn.execute(
                "SELECT status, conversation_id FROM chatgpt_jobs WHERE job_id=?",
                (row["job_id"],),
            ).fetchone()
        self.assertEqual(job["status"], "succeeded")
        self.assertEqual(job["conversation_id"], CONV_ID)

    def test_harvest_one_reschedules_when_session_create_hits_429_again(self):
        row, _prompt = self.insert_submitted_create_job(
            phase="harvesting", conv_id=CONV_ID
        )
        err = WorkItemSubmitEvidenceError(
            "OUTCOME_UNKNOWN",
            "candidate conversation GET failed during session.create reconciliation",
            True,
            status=429,
        )
        err.retry_after = 24.0
        with patch.object(self.client._cli, "ChatGPTAPI"), patch.object(
            self.client._cli, "load_prompt_text", return_value=PROMPT
        ), patch.object(
            self.client._cli, "reconcile_session_create", side_effect=err
        ):
            self.client._harvest_one(row)

        with self.client._connect() as conn:
            job = conn.execute(
                "SELECT status, phase, harvest_after FROM chatgpt_jobs WHERE job_id=?",
                (row["job_id"],),
            ).fetchone()
            receipt = conn.execute(
                "SELECT state FROM chatgpt_session_create_receipts WHERE job_id=?",
                (row["job_id"],),
            ).fetchone()
            reconciliation = conn.execute(
                "SELECT state, next_probe_at FROM chatgpt_job_reconciliations WHERE job_id=?",
                (row["job_id"],),
            ).fetchone()
        self.assertEqual(job["status"], "running")
        self.assertEqual(job["phase"], "RECONCILE_PENDING")
        self.assertEqual(receipt["state"], "SUBMITTED")
        self.assertEqual(reconciliation["state"], "pending")
        scheduled = datetime.fromisoformat(
            reconciliation["next_probe_at"].replace("Z", "+00:00")
        ).timestamp()
        self.assertGreaterEqual(
            scheduled, self.client._harvest_account_cooldowns["acct1"] - 1.0
        )

    def test_harvest_one_timeout_marks_session_create_and_receipt_outcome_unknown(self):
        old_submitted = (
            datetime.now(timezone.utc) - timedelta(seconds=1900)
        ).isoformat().replace("+00:00", "Z")
        row, _prompt = self.insert_submitted_create_job(
            phase="harvesting", conv_id=CONV_ID, submitted_at=old_submitted
        )

        self.client._harvest_one(row)

        with self.client._connect() as conn:
            job = conn.execute(
                "SELECT status, outcome_unknown, error_json FROM chatgpt_jobs WHERE job_id=?",
                (row["job_id"],),
            ).fetchone()
            receipt = conn.execute(
                "SELECT state FROM chatgpt_session_create_receipts WHERE job_id=?",
                (row["job_id"],),
            ).fetchone()
        self.assertEqual(job["status"], "failed")
        self.assertEqual(job["outcome_unknown"], 1)
        self.assertEqual(json.loads(job["error_json"])["code"], "OUTCOME_UNKNOWN")
        self.assertEqual(receipt["state"], "OUTCOME_UNKNOWN")

    def test_auto_create_avoids_accounts_in_harvest_cooldown(self):
        row, _prompt = self.insert_submitted_create_job(
            job_id="job-create-auto",
            attempt_id="sca_22222222222222222222222222222222",
            account="auto",
            conv_id=None,
        )
        self.client._harvest_account_cooldowns["acct1"] = time.time() + 120.0
        observed_pools = []

        def fake_create_chat_rotating(
            _prompt_path,
            *,
            result_out=None,
            work_item_context=None,
            account=None,
            primary_pool=None,
        ):
            observed_pools.append(list(primary_pool or []))
            result_out.update({
                "terminal_cause": "SUCCESS",
                "conversation_id": CONV_ID,
                "account": "acct2",
                "outcomes": {"acct2": 200},
                "attempts": [{"account": "acct2", "status": 200}],
            })
            return 0

        self.client._validate_create_account = Mock(
            return_value=["acct1", "acct2"]
        )
        with patch.object(
            self.client._cli, "create_chat_rotating", new=fake_create_chat_rotating
        ), patch.object(
            self.client,
            "_reconcile_session_create",
            return_value={"conversation_id": CONV_ID, "account": "acct2"},
        ):
            result = self.client._run_operation(row)

        self.assertEqual(observed_pools, [["acct2"]])
        self.assertEqual(result["account"], "acct2")

    def test_reconcile_extracts_retry_after_from_last_headers_and_attaches_429_status(self):
        api = SimpleNamespace(
            account="acct1",
            is_anon=False,
            last_failure_retry_after=None,
            last_headers={},
            req=Mock(),
            list_conversations=Mock(),
            harvest_mapping_checked=Mock(return_value=("verified reply", True)),
            save_reply=Mock(return_value="/tmp/archived-reply.txt"),
        )

        def get_429(*_args, **_kwargs):
            api.last_headers = {"retry-after": "24"}
            return 429, '{"detail":"Too many requests"}'

        api.req.side_effect = get_429

        with patch.object(chatgpt_send.time, "sleep") as sleep:
            with self.assertRaises(WorkItemSubmitEvidenceError) as raised:
                chatgpt_send.reconcile_session_create(
                    api,
                    "prompt.txt",
                    PROMPT,
                    USER_MESSAGE_ID,
                    SUBMITTED_AT,
                    conversation_id=CONV_ID,
                )

        self.assertEqual(raised.exception.code, "OUTCOME_UNKNOWN")
        self.assertEqual(raised.exception.status, 429)
        self.assertEqual(getattr(raised.exception, "retry_after", None), 24.0)
        self.assertEqual(
            [call.args[0] for call in sleep.call_args_list],
            [10.0, 10.0, 10.0],
        )


class TestHarvestAccountPacing(ClientTestCase):
    def setUp(self):
        super().setUp()
        acct2 = self.accounts / "acct2"
        acct2.mkdir(parents=True, exist_ok=True)
        (acct2 / "access_token.txt").write_text("test-token-2")
        (acct2 / "cookies.json").write_text(
            json.dumps([{"name": "session", "value": "test-2"}])
        )
        self.client = self.make_client(enable_async_harvest=False)
        original = self.client._cli.ChatGPTAPI
        self.addCleanup(
            setattr, self.client._cli, "ChatGPTAPI", original
        )
        self.client._jitter_fn = lambda _low, _high: 0.5
        self.client._harvest_account_min_interval_seconds = 4.5
        self.client._harvest_initial_delay_seconds = 4.0

    def insert_job(self, job_id: str, account: str = "acct1", *, attempts: int = 0, submitted_at: str | None = None):
        stamp = submitted_at or (
            datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        )
        with self.client._connect() as conn:
            conn.execute(
                """INSERT INTO chatgpt_jobs (
                    job_id, tenant_id, principal_id, operation,
                    idempotency_key, status, conversation_id,
                    requested_account, resolved_account, created_at,
                    started_at, submitted_at, harvest_after,
                    harvest_attempts, phase, outcome_unknown
                ) VALUES (
                    ?, 't1', 'p1', 'session.send',
                    ?, 'running', ?, 'auto', ?, ?,
                    ?, ?, ?, ?, 'harvesting', 0
                )""",
                (job_id, f"key-{job_id}", CONV_ID, account, stamp, stamp, stamp, stamp, attempts),
            )
            return conn.execute(
                "SELECT * FROM chatgpt_jobs WHERE job_id=?", (job_id,)
            ).fetchone()

    def saved_job(self, job_id: str):
        with self.client._connect() as conn:
            return conn.execute(
                "SELECT * FROM chatgpt_jobs WHERE job_id=?", (job_id,)
            ).fetchone()

    def test_same_account_second_job_is_paced_without_sleep_or_attempt_burn(self):
        row_a = self.insert_job("job-pace-a", "acct1", attempts=0)
        row_b = self.insert_job("job-pace-b", "acct1", attempts=3)
        api = SimpleNamespace(
            account="acct1",
            live_tail_once=Mock(return_value=(None, '{"mapping":{}}', 200, None)),
        )
        self.client._cli.ChatGPTAPI = Mock(return_value=api)

        self.client._harvest_one(row_a)
        last_get = self.client._harvest_account_last_get["acct1"]
        self.assertGreater(last_get, 0.0)
        self.assertEqual(api.live_tail_once.call_count, 1)

        started = time.monotonic()
        self.client._harvest_one(row_b)
        elapsed = time.monotonic() - started

        # Must not sleep, must not call upstream again, must not burn harvest_attempts.
        self.assertLess(elapsed, 0.5)
        self.assertEqual(api.live_tail_once.call_count, 1)
        saved_b = self.saved_job("job-pace-b")
        self.assertEqual(saved_b["harvest_attempts"], 3)
        scheduled_b = datetime.fromisoformat(
            saved_b["harvest_after"].replace("Z", "+00:00")
        ).timestamp()
        self.assertGreaterEqual(scheduled_b, last_get + 4.5)

    def test_different_account_is_not_blocked_by_other_account_pacing(self):
        row_a = self.insert_job("job-acct1", "acct1")
        row_b = self.insert_job("job-acct2", "acct2")
        with self.client._connect() as conn:
            conn.execute("UPDATE chatgpt_jobs SET base_asst_count=0 WHERE job_id='job-acct2'")
        row_b = self.saved_job("job-acct2")
        complete_raw = _mapping_body()
        apis = {
            "acct1": SimpleNamespace(
                account="acct1",
                live_tail_once=Mock(return_value=(None, '{"mapping":{}}', 200, None)),
            ),
            "acct2": SimpleNamespace(
                account="acct2",
                live_tail_once=Mock(return_value=(None, complete_raw, 200, None)),
            ),
        }
        self.client._cli.ChatGPTAPI = Mock(side_effect=lambda account="acct1": apis[account])

        self.client._harvest_one(row_a)
        self.client._harvest_one(row_b)

        apis["acct1"].live_tail_once.assert_called_once()
        apis["acct2"].live_tail_once.assert_called_once()
        self.assertEqual(self.saved_job("job-acct2")["status"], "succeeded")

    def test_pacing_and_initial_delay_env_configuration(self):
        import os

        del self.client._harvest_account_min_interval_seconds
        del self.client._harvest_initial_delay_seconds
        with patch.dict(
            os.environ,
            {
                "SO_MCP_HARVEST_ACCOUNT_MIN_INTERVAL_SEC": "5.5",
                "SO_MCP_HARVEST_INITIAL_DELAY_SEC": "6.0",
            },
            clear=False,
        ):
            self.assertEqual(self.client._get_harvest_account_min_interval_seconds(), 5.5)
            self.assertEqual(self.client._get_harvest_initial_delay_seconds(), 6.0)

        with patch.dict(
            os.environ,
            {
                "SO_MCP_HARVEST_ACCOUNT_MIN_INTERVAL_SEC": "not-a-number",
                "SO_MCP_HARVEST_INITIAL_DELAY_SEC": "nan",
            },
            clear=False,
        ):
            self.assertEqual(self.client._get_harvest_account_min_interval_seconds(), 8.0)
            self.assertEqual(self.client._get_harvest_initial_delay_seconds(), 8.0)

        with patch.dict(
            os.environ,
            {
                "SO_MCP_HARVEST_ACCOUNT_MIN_INTERVAL_SEC": "0",
                "SO_MCP_HARVEST_INITIAL_DELAY_SEC": "0",
            },
            clear=False,
        ):
            self.assertEqual(self.client._get_harvest_account_min_interval_seconds(), 0.0)
            self.assertEqual(self.client._get_harvest_initial_delay_seconds(), 0.0)

    def test_execute_job_applies_initial_delay_and_respects_account_pacing(self):
        self.insert_job("job-init", "acct1")
        with self.client._connect() as conn:
            conn.execute(
                "UPDATE chatgpt_jobs SET phase='running' WHERE job_id='job-init'"
            )
        row = {
            "job_id": "job-init",
            "operation": "session.send",
            "tenant_id": "t1",
            "principal_id": "p1",
            "requested_account": "auto",
            "conversation_id": CONV_ID,
            "prompt_path": "prompt.txt",
            "active_attempt_id": None,
        }
        self.client._claim_job = Mock(return_value=row)
        self.client._run_operation = Mock(return_value={
            "_harvest_pending": True,
            "conversation_id": CONV_ID,
            "account": "acct1",
        })
        before = time.time()
        self.client._execute_job("job-init")
        saved = self.saved_job("job-init")
        scheduled = datetime.fromisoformat(
            saved["harvest_after"].replace("Z", "+00:00")
        ).timestamp()
        self.assertEqual(saved["phase"], "harvesting")
        self.assertGreaterEqual(scheduled, before + 4.0)

    def test_concurrent_same_account_harvest_rechecks_pacing_under_lock(self):
        row_a = self.insert_job("job-conc-a", "acct1", attempts=0)
        row_b = self.insert_job("job-conc-b", "acct1", attempts=2)
        api = SimpleNamespace(account="acct1", live_tail_once=Mock())
        self.client._cli.ChatGPTAPI = Mock(return_value=api)
        entered = threading.Event()
        release = threading.Event()
        waiting = threading.Event()
        errors = []
        orig_lock = self.client._get_harvest_get_lock

        def live_tail_once(*_args, **_kwargs):
            entered.set()
            if not release.wait(timeout=5):
                raise TimeoutError("timed out")
            return None, '{"mapping":{}}', 200, None

        api.live_tail_once.side_effect = live_tail_once

        def tracked_lock(account):
            lock = orig_lock(account)
            if threading.current_thread().name == "pace-worker-b":
                waiting.set()
            return lock

        self.client._get_harvest_get_lock = tracked_lock

        def run_one(r):
            try:
                self.client._harvest_one(r)
            except BaseException as exc:
                errors.append(exc)

        t_a = threading.Thread(target=run_one, args=(row_a,), name="pace-worker-a")
        t_b = threading.Thread(target=run_one, args=(row_b,), name="pace-worker-b")
        t_a.start()
        self.assertTrue(entered.wait(timeout=5))
        t_b.start()
        self.assertTrue(waiting.wait(timeout=5))
        release.set()
        t_a.join(timeout=10)
        t_b.join(timeout=10)

        self.assertFalse(errors)
        api.live_tail_once.assert_called_once()
        saved_b = self.saved_job("job-conc-b")
        self.assertEqual(saved_b["harvest_attempts"], 2)
        self.assertGreater(
            datetime.fromisoformat(saved_b["harvest_after"].replace("Z", "+00:00")).timestamp(),
            time.time(),
        )

    def test_deadline_still_precedes_account_pacing(self):
        old = datetime.now(timezone.utc) - timedelta(seconds=1805)
        row = self.insert_job(
            "job-expired",
            "acct1",
            attempts=1,
            submitted_at=old.isoformat().replace("+00:00", "Z"),
        )
        self.client._record_harvest_account_get("acct1")
        with patch.object(self.client, "_notify_events_dispatcher") as notify:
            self.client._harvest_one(row)
            notify.assert_called_once()
        saved = self.saved_job("job-expired")
        self.assertEqual(saved["status"], "failed")
        self.assertEqual(saved["outcome_unknown"], 1)


if __name__ == "__main__":
    unittest.main()
