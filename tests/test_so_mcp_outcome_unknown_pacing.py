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
