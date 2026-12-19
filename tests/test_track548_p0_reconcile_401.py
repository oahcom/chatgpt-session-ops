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


class TestTrack548P0Reconcile401(ClientTestCase):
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

if __name__ == "__main__":
    unittest.main()
