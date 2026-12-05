import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import scripts.chatgpt_send as cli
from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient, SessionOpsError


class _SlowSSEResponse:
    """Fake HTTP 200 SSE response that blocks on read until gate is released."""

    def __init__(self, chunks, gate, read_started):
        self.status = 200
        self.headers = {"Content-Type": "text/event-stream"}
        self._chunks = list(chunks)
        self._gate = gate
        self._read_started = read_started
        self.closed = False

    def read(self, _n=-1):
        self._read_started.set()
        self._gate.wait(timeout=5.0)
        if not self._chunks:
            return b""
        return self._chunks.pop(0)

    def close(self):
        self.closed = True


class TestDeferredSSEDrainAndLockRelease(unittest.TestCase):
    def _make_client(self, td):
        base = Path(td)
        db = base / "test.sqlite3"
        accounts = base / "accounts"
        runtime = base / "runtime"
        accounts.mkdir(mode=0o700, exist_ok=True)
        runtime.mkdir(mode=0o700, exist_ok=True)
        os.chmod(base, 0o700)
        return ChatGPTDirectClient(
            db,
            repository_root=Path(__file__).resolve().parents[1],
            accounts_dir=accounts,
            runtime_dir=runtime,
        )

    def _seed_create_job(self, client, job_id, attempt_id, idem_key, *, prompt_path=None, receipt_state="PREPARED", account=None, user_mid=None):
        with client._connect() as conn:
            conn.execute(
                "INSERT INTO chatgpt_jobs(job_id,tenant_id,principal_id,operation,idempotency_key,requested_account,status,phase,prompt_path,created_at) "
                "VALUES(?,?,?,'session.create',?,'acct1','running','running',?,'2026-12-05T00:00:00Z')",
                (job_id, "t1", "p1", idem_key, prompt_path),
            )
            conn.execute(
                "INSERT INTO chatgpt_session_create_attempts(attempt_id,job_id,created_at) "
                "VALUES(?,?,'2026-12-05T00:00:00Z')",
                (attempt_id, job_id),
            )
            conn.execute(
                "INSERT INTO chatgpt_session_create_receipts(attempt_id,job_id,tenant_id,principal_id,requested_account,account,user_message_id,state,created_at) "
                "VALUES(?,?,?,?,'acct1',?,?,?,'2026-12-05T00:00:00Z')",
                (attempt_id, job_id, "t1", "p1", account, user_mid, receipt_state),
            )
            conn.execute("UPDATE chatgpt_jobs SET active_attempt_id=? WHERE job_id=?", (attempt_id, job_id))

    def test_api_req_defers_sse_drain_and_closes_resp_on_drain(self):
        api = cli.ChatGPTAPI.__new__(cli.ChatGPTAPI)
        api.is_anon = False
        api.cookie = "c"
        api.token = "t"
        api.account = "acct1"
        api.proxy = ""
        api.fast_submit = False

        conv_id = "6b143f15-6b84-83e8-8f85-25afc78b1222"
        msg_id = "11111111-2222-4333-8444-555555555555"
        sse_payload = (
            f'data: {json.dumps({"conversation_id": conv_id, "message": {"id": msg_id, "author": {"role": "assistant"}, "content": {"content_type": "text", "parts": ["Pong. Ready."]}}})}\n\n'
            "data: [DONE]\n\n"
        ).encode("utf-8")

        gate = threading.Event()
        read_started = threading.Event()
        fake_resp = _SlowSSEResponse([sse_payload], gate, read_started)

        class _FakeOpener:
            def open(self, _rq, timeout=None):
                return fake_resp

        api._opener = _FakeOpener()
        headers_seen = []
        status, body = api.req(
            "POST",
            cli.API_BASE + "/backend-api/conversation",
            {"action": "next"},
            on_response_headers=lambda st, _h: headers_seen.append(st),
            return_after_headers=True,
            defer_sse_drain=True,
        )
        self.assertEqual(status, 200)
        self.assertEqual(body, "")
        self.assertEqual(headers_seen, [200])
        self.assertFalse(read_started.is_set())
        self.assertFalse(fake_resp.closed)
        drain = api._pending_sse_drain
        self.assertIsNotNone(drain)

        gate.set()
        text = drain.drain()
        self.assertTrue(fake_resp.closed)
        self.assertIn("[DONE]", text)
        self.assertEqual(cli._extract_conversation_id_from_sse(text), conv_id)
        self.assertEqual(cli._extract_assistant_message_id_from_sse(text), msg_id)

    def test_deferred_drain_close_is_idempotent_without_drain(self):
        api = cli.ChatGPTAPI.__new__(cli.ChatGPTAPI)
        gate = threading.Event()
        read_started = threading.Event()
        fake_resp = _SlowSSEResponse([], gate, read_started)
        drain = cli._DeferredSSEDrain(api, fake_resp, [], None, time.monotonic() + 5.0)
        drain.close()
        self.assertTrue(fake_resp.closed)
        self.assertEqual(drain.drain(), "")

    def test_session_create_releases_acct_lock_before_draining_sse(self):
        with tempfile.TemporaryDirectory() as td:
            client = self._make_client(td)
            try:
                job_id = "cgj_33333333-4444-4555-8666-777777777777"
                attempt_id = "att_3"
                conv_id = "6b143f15-6b84-83e8-8f85-25afc78b1222"
                msg_id = "11111111-2222-4333-8444-555555555555"
                user_mid = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
                prompt_file = Path(td) / "prompt.txt"
                prompt_file.write_text("ping", encoding="utf-8")

                self._seed_create_job(client, job_id, attempt_id, "idem-1", prompt_path=str(prompt_file))

                lock_held = {"value": False}
                lock_held_during_drain = []

                class _TrackLock:
                    def __enter__(self):
                        lock_held["value"] = True
                        return self

                    def __exit__(self, *args):
                        lock_held["value"] = False
                        return False

                class _FakeDrain:
                    def __init__(self):
                        self.closed = False

                    def drain(self):
                        lock_held_during_drain.append(lock_held["value"])
                        self.closed = True
                        return (
                            f'data: {json.dumps({"conversation_id": conv_id, "message": {"id": msg_id, "author": {"role": "assistant"}, "content": {"content_type": "text", "parts": ["Pong. Ready."]}}})}\n\n'
                            "data: [DONE]\n\n"
                        )

                    def close(self):
                        self.closed = True

                fake_drain = _FakeDrain()

                def _fake_create_rotating(pfile, **kwargs):
                    self.assertTrue(lock_held["value"])
                    wic = kwargs["work_item_context"]
                    self.assertTrue(wic.get("defer_sse_drain"))
                    wic["before_post"]("acct1", user_mid)
                    wic["on_submitted"]("acct1", user_mid, 200, {})
                    res = kwargs["result_out"]
                    res["terminal_cause"] = "SSE_DEFERRED"
                    res["account"] = "acct1"
                    res["sse_drain"] = fake_drain
                    return 0

                archive_file = Path(td) / "reply.md"
                archive_file.write_text("Pong. Ready.", encoding="utf-8")
                fake_api = mock.MagicMock()
                fake_api.save_reply.return_value = str(archive_file)
                fake_api_cls = mock.MagicMock(return_value=fake_api)
                fake_api_cls.extract_reply_sse_checked = staticmethod(cli.ChatGPTAPI.extract_reply_sse_checked)

                row = {
                    "job_id": job_id,
                    "tenant_id": "t1",
                    "principal_id": "p1",
                    "operation": "session.create",
                    "requested_account": "acct1",
                    "prompt_path": str(prompt_file),
                    "active_attempt_id": attempt_id,
                }
                with mock.patch.object(client, "_validate_create_account", return_value=["acct1"]), \
                     mock.patch.object(client, "_get_account_submit_lock", return_value=_TrackLock()), \
                     mock.patch.object(client._cli, "load_rotation", return_value={}), \
                     mock.patch.object(client._cli, "create_chat_rotating", side_effect=_fake_create_rotating), \
                     mock.patch.object(client._cli, "ChatGPTAPI", fake_api_cls):
                    out = client._run_operation(row)

                self.assertEqual(lock_held_during_drain, [False])
                self.assertFalse(lock_held["value"])
                self.assertTrue(fake_drain.closed)
                self.assertEqual(out["reply_source"], "sse_done")
                self.assertEqual(out["conversation_id"], conv_id)
            finally:
                client.stop()

    def test_mark_session_create_submitted_supports_initial_probe_delay(self):
        with tempfile.TemporaryDirectory() as td:
            client = self._make_client(td)
            try:
                job_id = "cgj_11111111-2222-4333-8444-555555555555"
                attempt_id = "att_1"
                msg_id = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
                self._seed_create_job(
                    client, job_id, attempt_id, "idem-2",
                    receipt_state="POST_STARTED", account="acct1", user_mid=msg_id,
                )
                client.mark_session_create_submitted(
                    job_id, "acct1", msg_id, 200, attempt_id=attempt_id, initial_probe_delay_seconds=25.0
                )
                with client._connect() as conn:
                    rec = conn.execute(
                        "SELECT submitted_at, next_probe_at FROM chatgpt_job_reconciliations WHERE job_id=?",
                        (job_id,),
                    ).fetchone()
                self.assertIsNotNone(rec)
                self.assertGreater(rec["next_probe_at"], rec["submitted_at"])
            finally:
                client.stop()

    def test_session_send_lock_timeout_becomes_retryable_dependency_unavailable(self):
        with tempfile.TemporaryDirectory() as td:
            client = self._make_client(td)
            try:
                conv_id = "6b143f15-6b84-83e8-8f85-25afc78b1222"
                with client._connect() as conn:
                    conn.execute(
                        "INSERT INTO chatgpt_session_owners(conversation_id,tenant_id,principal_id,account,created_at) "
                        "VALUES(?,?,?,?,?)",
                        (conv_id, "t1", "p1", "acct1", "2026-12-05T00:00:00Z"),
                    )

                class _TimeoutLock:
                    def __enter__(self):
                        raise cli.LockTimeout("busy")

                    def __exit__(self, *args):
                        return False

                row = {
                    "job_id": "cgj_22222222-3333-4444-8555-666666666666",
                    "tenant_id": "t1",
                    "principal_id": "p1",
                    "operation": "session.send",
                    "requested_account": "acct1",
                    "conversation_id": conv_id,
                    "prompt_path": str(Path(td) / "p.txt"),
                    "active_attempt_id": "att_2",
                }
                Path(row["prompt_path"]).write_text("hello", encoding="utf-8")
                with mock.patch.object(client, "_active_accounts", return_value=["acct1"]), \
                     mock.patch.object(client, "_load_rotation_state", return_value={}), \
                     mock.patch.object(client._cli, "is_unavailable", return_value=False), \
                     mock.patch.object(client._cli, "ChatGPTAPI", return_value=mock.MagicMock(account="acct1")), \
                     mock.patch.object(client, "_get_account_submit_lock", return_value=_TimeoutLock()):
                    with self.assertRaises(SessionOpsError) as ctx:
                        client._run_operation(row)
                self.assertEqual(ctx.exception.code, "DEPENDENCY_UNAVAILABLE")
                self.assertTrue(ctx.exception.retryable)
            finally:
                client.stop()


if __name__ == "__main__":
    unittest.main()
