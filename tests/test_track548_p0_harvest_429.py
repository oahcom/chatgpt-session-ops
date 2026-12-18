from __future__ import annotations

import time
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests.test_so_mcp_p2_speed import ClientTestCase


class TestTrack548P0Harvest429(ClientTestCase):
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
