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
from tests._so_mcp_outcome_unknown_helpers import (
    ASSISTANT_MESSAGE_ID,
    CONV_ID,
    PROMPT,
    SUBMITTED_AT,
    USER_MESSAGE_ID,
    _mapping_body,
)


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
        api, result = self.run_session_send(cooldown_until=time.time() + 120.0, history_status=200)
        api.live_tail_once.assert_not_called()
        self.assertTrue(getattr(api, "_skip_pre_post_tail", False) and result["_harvest_pending"])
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


