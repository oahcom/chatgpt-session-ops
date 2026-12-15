from __future__ import annotations

import time
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests.test_so_mcp_p2_speed import ClientTestCase


class _HttpError(Exception):
    def __init__(self, status: int, message: str = "http error"):
        super().__init__(message)
        self.status = status


class TestTrack548P0Reconcile401AndHarvest429(ClientTestCase):
    def setUp(self):
        super().setUp()
        self.client = self.make_client(enable_async_harvest=False)
        self.client._jitter_fn = lambda low, _high: low

    @staticmethod
    def _iso(epoch: float) -> str:
        return (
            datetime.fromtimestamp(epoch, tz=timezone.utc)
            .isoformat(timespec="seconds")
            .replace("+00:00", "Z")
        )

    def _set_account_health(self, account: str, state: str, reason: str = "test") -> None:
        now = self._iso(time.time())
        with self.client._connect() as conn:
            conn.execute(
                "INSERT INTO chatgpt_account_health(account,state,reason,updated_at) "
                "VALUES(?,?,?,?) "
                "ON CONFLICT(account) DO UPDATE SET state=excluded.state,"
                "reason=excluded.reason,updated_at=excluded.updated_at",
                (account, state, reason, now),
            )

    def _insert_reconcile_create_job(
        self,
        job_id: str,
        *,
        account: str,
        status: str = "running",
        phase: str = "RECONCILE_PENDING",
        with_reconcile_row: bool = True,
    ) -> str:
        attempt_id = f"att_{job_id.replace('-', '_')}"
        past = self._iso(time.time() - 60)
        prompt_path = self.runtime / f"{job_id}.prompt"
        prompt_path.write_text("track548 prompt", encoding="utf-8")
        user_message_id = f"00000000-0000-4000-8000-{abs(hash(job_id)) % 10**12:012d}"
        with self.client._connect() as conn:
            conn.execute(
                """
                INSERT INTO chatgpt_jobs (
                    job_id, tenant_id, principal_id, operation,
                    idempotency_key, status, conversation_id,
                    requested_account, resolved_account, prompt_path,
                    created_at, started_at, submitted_at, phase,
                    active_attempt_id, outcome_unknown
                ) VALUES (
                    ?, 't1', 'p1', 'session.create',
                    ?, ?, NULL, ?, ?, ?,
                    ?, ?, ?, ?, NULL, 0
                )
                """,
                (
                    job_id,
                    f"key-{job_id}",
                    status,
                    account,
                    account,
                    str(prompt_path),
                    past,
                    past,
                    past,
                    phase,
                ),
            )
            conn.execute(
                "INSERT INTO chatgpt_session_create_attempts(attempt_id,job_id,created_at) VALUES(?,?,?)",
                (attempt_id, job_id, past),
            )
            conn.execute(
                "UPDATE chatgpt_jobs SET active_attempt_id=? WHERE job_id=?",
                (attempt_id, job_id),
            )
            conn.execute(
                """
                INSERT INTO chatgpt_session_create_receipts (
                    attempt_id, job_id, tenant_id, principal_id,
                    requested_account, account, state, user_message_id,
                    submitted_at, http_status, created_at
                ) VALUES (
                    ?, ?, 't1', 'p1', ?, ?, 'SUBMITTED', ?, ?, 200, ?
                )
                """,
                (attempt_id, job_id, account, account, user_message_id, past, past),
            )
            if with_reconcile_row:
                conn.execute(
                    """
                    INSERT INTO chatgpt_job_reconciliations (
                        job_id, account_id, user_message_id, submitted_at,
                        http_status, state, next_probe_at, updated_at
                    ) VALUES (?, ?, ?, ?, 200, 'pending', ?, ?)
                    """,
                    (job_id, account, user_message_id, past, past, past),
                )
        return attempt_id

    def _insert_harvest_send_job(
        self,
        job_id: str,
        *,
        account: str = "acct1",
        elapsed_seconds: float = 30.0,
        harvest_attempts: int = 1,
        rate_limit_deferrals: int = 0,
        base_asst_count: int = 0,
    ):
        submitted_ts = self._iso(time.time() - elapsed_seconds)
        now_ts = self._iso(time.time() - 1.0)
        with self.client._connect() as conn:
            conn.execute(
                """
                INSERT INTO chatgpt_jobs (
                    job_id, tenant_id, principal_id, operation,
                    idempotency_key, status, conversation_id,
                    requested_account, resolved_account, created_at,
                    started_at, submitted_at, harvest_after,
                    harvest_attempts, rate_limit_deferrals,
                    base_asst_count, phase, outcome_unknown
                ) VALUES (
                    ?, 't1', 'p1', 'session.send',
                    ?, 'running', '00000000-0000-4000-8000-000000000548',
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, 'harvesting', 0
                )
                """,
                (
                    job_id,
                    f"key-{job_id}",
                    account,
                    account,
                    submitted_ts,
                    submitted_ts,
                    submitted_ts,
                    now_ts,
                    harvest_attempts,
                    rate_limit_deferrals,
                    base_asst_count,
                ),
            )
            return conn.execute(
                "SELECT * FROM chatgpt_jobs WHERE job_id=?",
                (job_id,),
            ).fetchone()

    def _fetch_job(self, job_id: str):
        with self.client._connect() as conn:
            return conn.execute(
                "SELECT * FROM chatgpt_jobs WHERE job_id=?",
                (job_id,),
            ).fetchone()

    # --- P0-1 Tests ---

    def test_dispatch_due_reconciliations_filters_auth_unavailable_and_operator_disabled(self):
        self._set_account_health("acct1", "healthy")
        self._set_account_health("acct2", "auth_unavailable", "HTTP 401")
        self._set_account_health("acct3", "operator_disabled", "operator disabled")

        self._insert_reconcile_create_job("job-healthy", account="acct1")
        self._insert_reconcile_create_job("job-auth-unavail", account="acct2")
        self._insert_reconcile_create_job("job-op-disabled", account="acct3")

        dispatched_accounts: list[str] = []

        class _RecordingExecutor:
            def submit(self, fn, account):
                dispatched_accounts.append(account)
                return SimpleNamespace()

        with patch.object(
            self.client, "_get_harvest_executor", return_value=_RecordingExecutor()
        ):
            submitted = self.client._dispatch_due_reconciliations()

        self.assertEqual(submitted, 1)
        self.assertEqual(dispatched_accounts, ["acct1"])

    def test_execute_job_skips_session_create_reconcile_when_account_auth_blocked(self):
        for state, job_id, account in (
            ("auth_unavailable", "job-exec-auth-unavail", "acct2"),
            ("operator_disabled", "job-exec-op-disabled", "acct3"),
        ):
            self._set_account_health(account, state, f"blocked:{state}")
            attempt_id = self._insert_reconcile_create_job(
                job_id,
                account=account,
                status="queued",
                phase="queued",
                with_reconcile_row=False,
            )
            reconcile_mock = Mock(side_effect=AssertionError("must not call upstream GET"))
            with patch.object(self.client._cli, "reconcile_session_create", reconcile_mock):
                self.client._execute_job(job_id)

            reconcile_mock.assert_not_called()
            job = self._fetch_job(job_id)
            self.assertEqual(job["status"], "failed")
            self.assertEqual(job["phase"], "completed")
            self.assertEqual(job["outcome_unknown"], 1)
            with self.client._connect() as conn:
                receipt = conn.execute(
                    "SELECT state FROM chatgpt_session_create_receipts WHERE job_id=? AND attempt_id=?",
                    (job_id, attempt_id),
                ).fetchone()
            self.assertEqual(receipt["state"], "OUTCOME_UNKNOWN")

    def test_reconcile_session_create_401_short_circuits_and_converges_sibling_rows(self):
        self._set_account_health("acct1", "healthy")
        self._set_account_health("acct2", "healthy")

        acct1_jobs = [f"job-401-sib-{idx}" for idx in range(4)]
        for job_id in acct1_jobs:
            self._insert_reconcile_create_job(job_id, account="acct1")
        self._insert_reconcile_create_job("job-acct2-untouched", account="acct2")

        api = SimpleNamespace(session=None)
        reconcile_mock = Mock(side_effect=_HttpError(401, "unauthorized"))

        with patch.object(self.client._cli, "ChatGPTAPI", return_value=api), patch.object(
            self.client._cli, "load_prompt_text", return_value="track548 prompt"
        ), patch.object(
            self.client._cli, "reconcile_session_create", reconcile_mock
        ):
            self.client._run_reconciliation_account("acct1")

        # Only the first row should ever hit upstream; all sibling rows short-circuit.
        self.assertEqual(reconcile_mock.call_count, 1)

        with self.client._connect() as conn:
            health = conn.execute(
                "SELECT state FROM chatgpt_account_health WHERE account='acct1'"
            ).fetchone()
            self.assertIsNotNone(health)
            self.assertEqual(health["state"], "auth_unavailable")

            for job_id in acct1_jobs:
                job = conn.execute(
                    "SELECT status, phase, outcome_unknown FROM chatgpt_jobs WHERE job_id=?",
                    (job_id,),
                ).fetchone()
                rec = conn.execute(
                    "SELECT state, lease_holder, lease_fencing_token "
                    "FROM chatgpt_job_reconciliations WHERE job_id=?",
                    (job_id,),
                ).fetchone()
                receipt = conn.execute(
                    "SELECT state FROM chatgpt_session_create_receipts WHERE job_id=?",
                    (job_id,),
                ).fetchone()
                self.assertEqual(job["status"], "failed", msg=job_id)
                self.assertEqual(job["phase"], "completed", msg=job_id)
                self.assertEqual(job["outcome_unknown"], 1, msg=job_id)
                self.assertEqual(rec["state"], "outcome_unknown", msg=job_id)
                self.assertIsNone(rec["lease_holder"], msg=job_id)
                self.assertIsNone(rec["lease_fencing_token"], msg=job_id)
                self.assertEqual(receipt["state"], "OUTCOME_UNKNOWN", msg=job_id)

            # Other account must remain untouched.
            other_job = conn.execute(
                "SELECT status, phase FROM chatgpt_jobs WHERE job_id='job-acct2-untouched'"
            ).fetchone()
            other_rec = conn.execute(
                "SELECT state FROM chatgpt_job_reconciliations WHERE job_id='job-acct2-untouched'"
            ).fetchone()
            self.assertEqual(other_job["status"], "running")
            self.assertEqual(other_job["phase"], "RECONCILE_PENDING")
            self.assertEqual(other_rec["state"], "pending")

        # Restart dispatch must not replay any acct1 rows.
        dispatched: list[str] = []
        with patch.object(
            self.client,
            "_get_harvest_executor",
            return_value=SimpleNamespace(submit=lambda _fn, acct: dispatched.append(acct)),
        ):
            self.client._dispatch_due_reconciliations()
        self.assertEqual(dispatched, ["acct2"])

    # --- P0-2 Tests ---

    def test_harvest_429_cooldown_compensates_soft_deadline_and_recovers(self):
        self.client._harvest_max_seconds = 1800.0
        self.client._harvest_account_min_interval_seconds = 0.0
        # Job already past raw 1800s wall-clock due to prior 429 deferrals.
        self._insert_harvest_send_job(
            "job-429-comp",
            elapsed_seconds=1950.0,
            harvest_attempts=3,
            rate_limit_deferrals=5,
        )
        api = SimpleNamespace(
            account="acct1",
            last_failure_retry_after=120.0,
            live_tail_once=Mock(
                side_effect=[
                    (None, "", 429, None),
                    (None, '{"ok": true}', 200, None),
                ]
            ),
        )
        reply_ts = self._iso(time.time())

        with patch.object(self.client._cli, "ChatGPTAPI", return_value=api), patch.object(
            self.client,
            "_extract_completed_assistant_replies_with_times",
            return_value=([(reply_ts, "recovered after 429 cooldown")], True),
        ), patch.object(
            self.client,
            "_normalize_raw_conversation",
            return_value=([{"role": "assistant", "text": "recovered after 429 cooldown"}], True),
        ):
            # First probe hits 429 at elapsed=1950s (>1800s raw soft_deadline),
            # but 429 cooldown compensation keeps it alive instead of timing out.
            self.client._harvest_one(self._fetch_job("job-429-comp"))
            mid = self._fetch_job("job-429-comp")
            self.assertEqual(mid["status"], "running")
            self.assertEqual(mid["rate_limit_deferrals"], 6)

            # Clear cooldown window to simulate waiting through cooldown, then complete.
            self.client._harvest_account_cooldowns.pop("acct1", None)
            with self.client._connect() as conn:
                conn.execute("DELETE FROM chatgpt_account_cooldowns WHERE account='acct1'")

            self.client._harvest_one(self._fetch_job("job-429-comp"))

        done = self._fetch_job("job-429-comp")
        self.assertEqual(done["status"], "succeeded")
        self.assertEqual(done["phase"], "completed")
        self.assertNotIn("job-429-comp", self.client._harvest_job_cooldown_seconds)

    def test_harvest_429_compensation_is_capped_and_enforces_real_timeout_fallback(self):
        self.client._harvest_max_seconds = 1800.0
        self.client._harvest_account_min_interval_seconds = 0.0

        # 1) Even with huge 429 deferral count, compensation caps at +1800s (total 3600s).
        #    At elapsed=3700s, real timeout fallback MUST terminate the job.
        self._insert_harvest_send_job(
            "job-429-capped-timeout",
            elapsed_seconds=3700.0,
            harvest_attempts=5,
            rate_limit_deferrals=50,
        )
        api_429 = SimpleNamespace(
            account="acct1",
            last_failure_retry_after=120.0,
            live_tail_once=Mock(return_value=(None, "", 429, None)),
        )
        with patch.object(self.client._cli, "ChatGPTAPI", return_value=api_429):
            self.client._harvest_one(self._fetch_job("job-429-capped-timeout"))
        timed_out = self._fetch_job("job-429-capped-timeout")
        self.assertEqual(timed_out["status"], "failed")
        self.assertEqual(timed_out["phase"], "completed")
        self.assertEqual(timed_out["outcome_unknown"], 1)

        # 2) Without any 429 deferrals, raw 1800s soft deadline still applies unchanged.
        self._insert_harvest_send_job(
            "job-no-429-timeout",
            account="acct2",
            elapsed_seconds=1810.0,
            harvest_attempts=5,
            rate_limit_deferrals=0,
        )
        api_200 = SimpleNamespace(
            account="acct2",
            last_failure_retry_after=None,
            live_tail_once=Mock(return_value=(None, "{}", 200, None)),
        )
        with patch.object(self.client._cli, "ChatGPTAPI", return_value=api_200), patch.object(
            self.client,
            "_extract_completed_assistant_replies_with_times",
            return_value=([], False),
        ):
            self.client._harvest_one(self._fetch_job("job-no-429-timeout"))
        no_429_done = self._fetch_job("job-no-429-timeout")
        self.assertEqual(no_429_done["status"], "failed")
        self.assertEqual(no_429_done["phase"], "completed")
        self.assertEqual(no_429_done["outcome_unknown"], 1)

    def test_rate_limited_account_elevates_min_get_interval_and_post_cooldown_backoff(self):
        self.client._ensure_harvest_rate_limit_state()
        self.client._harvest_account_min_interval_seconds = 8.0

        self.assertEqual(
            self.client._get_effective_harvest_min_interval_seconds("acct1"), 8.0
        )
        self.client._harvest_account_429_strikes["acct1"] = 1
        self.assertEqual(
            self.client._get_effective_harvest_min_interval_seconds("acct1"), 16.0
        )
        self.client._harvest_account_429_strikes["acct1"] = 2
        self.assertEqual(
            self.client._get_effective_harvest_min_interval_seconds("acct1"), 32.0
        )
        self.client._harvest_account_429_strikes["acct1"] = 3
        self.assertEqual(
            self.client._get_effective_harvest_min_interval_seconds("acct1"), 60.0
        )

        # After cooldown recovery with active 429 strikes, an incomplete 200 must
        # schedule harvest_after at least effective_min_interval (32s for 2 strikes),
        # not the short 4-6s early polling backoff.
        self.client._harvest_account_429_strikes["acct1"] = 2
        self.client._harvest_account_429_generations["acct1"] = 2
        self.client._harvest_account_last_429["acct1"] = time.time()
        self.client._harvest_account_clean_streaks["acct1"] = 0
        self._insert_harvest_send_job(
            "job-post-429-backoff",
            account="acct1",
            elapsed_seconds=10.0,
            harvest_attempts=0,
        )
        api = SimpleNamespace(
            account="acct1",
            last_failure_retry_after=None,
            live_tail_once=Mock(return_value=(None, "{}", 200, None)),
        )
        before = time.time()
        with patch.object(self.client._cli, "ChatGPTAPI", return_value=api), patch.object(
            self.client,
            "_extract_completed_assistant_replies_with_times",
            return_value=([], False),
        ):
            self.client._harvest_one(self._fetch_job("job-post-429-backoff"))

        row = self._fetch_job("job-post-429-backoff")
        next_epoch = datetime.fromisoformat(
            row["harvest_after"].replace("Z", "+00:00")
        ).timestamp()
        self.assertGreaterEqual(next_epoch - before, 30.0)


if __name__ == "__main__":
    unittest.main()
