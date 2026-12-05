from __future__ import annotations

import time
import threading
import unittest
import uuid
from datetime import datetime, timezone
from unittest.mock import patch

from src.session_ops.reconciliation import (
    AccountReconcileLease,
    canonical_conversation_id,
    reconciliation_candidate_pacing_seconds,
    reconciliation_claim_order_by,
    reconciliation_retry_delay,
)
from tests.test_so_mcp_p2_speed import ClientTestCase


class ReconciliationPolicyTests(unittest.TestCase):
    def test_claim_order_prioritizes_known_ids_and_low_attempts(self):
        order = reconciliation_claim_order_by()
        self.assertIn("j.conversation_id", order)
        self.assertIn("r.probe_attempts", order)
        self.assertLess(
            order.index("j.conversation_id"),
            order.index("r.probe_attempts"),
        )
        self.assertLess(
            order.index("r.probe_attempts"),
            order.index("r.next_probe_at"),
        )

    def test_normal_retry_preserves_full_jitter(self):
        self.assertEqual(
            reconciliation_retry_delay(1, jitter_fn=lambda low, high: low),
            0.0,
        )
        self.assertEqual(
            reconciliation_retry_delay(1, jitter_fn=lambda low, high: high),
            2.0,
        )
        self.assertEqual(
            reconciliation_retry_delay(20, jitter_fn=lambda low, high: high),
            120.0,
        )

    def test_429_retry_has_nonzero_exponential_lower_bound(self):
        delays = [
            reconciliation_retry_delay(
                attempt,
                error_status=429,
                jitter_fn=lambda low, high: low,
            )
            for attempt in range(1, 8)
        ]
        self.assertEqual(delays, [60, 120, 240, 480, 900, 900, 900])

    def test_429_positive_jitter_is_bounded(self):
        self.assertEqual(
            reconciliation_retry_delay(
                1, error_status=429, jitter_fn=lambda low, high: high
            ),
            65.0,
        )
        self.assertEqual(
            reconciliation_retry_delay(
                5, error_status=429, jitter_fn=lambda low, high: high
            ),
            900.0,
        )

    def test_candidate_pacing_never_below_account_safety_floor(self):
        for value in (0.0, 0.25, 2.0, 4.49):
            self.assertGreaterEqual(
                reconciliation_candidate_pacing_seconds(value), 4.5
            )
        self.assertEqual(reconciliation_candidate_pacing_seconds(8.0), 8.0)
        self.assertEqual(
            reconciliation_candidate_pacing_seconds(120.0), 60.0
        )

    def test_canonical_conversation_id_skips_dirty_and_rejects_whitespace(self):
        valid = str(uuid.uuid4())
        self.assertEqual(
            canonical_conversation_id("dirty", " " + valid, valid.upper()),
            valid,
        )
        self.assertIsNone(canonical_conversation_id(" " + valid))
        self.assertIsNone(canonical_conversation_id(valid + " "))
        self.assertIsNone(canonical_conversation_id("not-a-uuid"))

    def test_unknown_probe_default_timeout_is_25_seconds(self):
        from src.session_ops.reconciliation import (
            DEFAULT_UNKNOWN_PROBE_SECONDS,
            reconciliation_unknown_probe_seconds,
        )

        self.assertEqual(DEFAULT_UNKNOWN_PROBE_SECONDS, 25.0)

        with patch.dict(
            "os.environ",
            {},
            clear=True,
        ):
            self.assertEqual(
                reconciliation_unknown_probe_seconds(),
                25.0,
            )

    def test_unknown_probe_timeout_environment_override(self):
        from src.session_ops.reconciliation import (
            reconciliation_unknown_probe_seconds,
        )

        with patch.dict(
            "os.environ",
            {"SO_RECONCILE_UNKNOWN_PROBE_SECONDS": "30"},
        ):
            self.assertEqual(
                reconciliation_unknown_probe_seconds(),
                30.0,
            )


class ReconciliationCoreTests(ClientTestCase):
    def setUp(self):
        super().setUp()
        self.client = self.make_client(enable_async_harvest=False)

    def enqueue_row(self, *, conversation_id=None, attempts=0):
        with (
            patch.object(
                self.client, "_validate_create_account",
                return_value=("acct1",),
            ),
            patch.object(self.client._executor, "submit"),
        ):
            admitted = self.client.enqueue(
                principal_id="p1",
                tenant_id="t1",
                operation="session.create",
                arguments={"account": "acct1", "prompt": "durable prompt"},
                idempotency_key="reconcile-core-" + uuid.uuid4().hex,
            )

        job_id = admitted["job_id"]
        user_message_id = str(uuid.uuid4())
        submitted_at = (
            datetime.now(timezone.utc)
            .isoformat(timespec="seconds")
            .replace("+00:00", "Z")
        )

        with self.client._connect() as conn:
            conn.execute(
                """
                UPDATE chatgpt_jobs
                SET status='running', phase='RECONCILE_PENDING',
                    resolved_account='acct1',
                    prompt_path='/tmp/reconcile-test-prompt',
                    conversation_id=?
                WHERE job_id=?
                """,
                (conversation_id, job_id),
            )
            attempt_id = conn.execute(
                "SELECT active_attempt_id FROM chatgpt_jobs WHERE job_id=?",
                (job_id,),
            ).fetchone()[0]
            conn.execute(
                """
                UPDATE chatgpt_session_create_receipts
                SET state='POST_STARTED', account='acct1',
                    user_message_id=?
                WHERE job_id=? AND attempt_id=?
                """,
                (user_message_id, job_id, attempt_id),
            )
            conn.execute(
                """
                UPDATE chatgpt_session_create_receipts
                SET state='SUBMITTED', submitted_at=?, http_status=200
                WHERE job_id=? AND attempt_id=?
                """,
                (submitted_at, job_id, attempt_id),
            )
            conn.execute(
                """
                INSERT INTO chatgpt_job_reconciliations
                (job_id,account_id,user_message_id,submitted_at,http_status,
                 state,next_probe_at,probe_attempts,updated_at)
                VALUES(?,?,?, ?,200,'pending',?,?,?)
                """,
                (
                    job_id, "acct1", user_message_id, submitted_at,
                    "2000-01-01T00:00:00Z", attempts, submitted_at,
                ),
            )
            conn.commit()
            job = dict(
                conn.execute(
                    "SELECT * FROM chatgpt_jobs WHERE job_id=?", (job_id,)
                ).fetchone()
            )
            rec = dict(
                conn.execute(
                    "SELECT * FROM chatgpt_job_reconciliations WHERE job_id=?",
                    (job_id,),
                ).fetchone()
            )
        rec["operation"] = "session.create"
        return job, rec

    def make_lease(self):
        lease = AccountReconcileLease(
            self.client._connect, self.runtime, "acct1", lease_seconds=90
        )
        self.assertTrue(lease.acquire())
        return lease

    def test_success_identity_survives_defer_and_background_claim(self):
        expected = str(uuid.uuid4())
        job, rec = self.enqueue_row()

        with self.client._db_lock, self.client._connect() as conn:
            self.client._persist_session_create_receipt_conversation_id(
                conn,
                job_id=job["job_id"],
                attempt_id=job["active_attempt_id"],
                conversation_id=expected,
            )

        with self.client._connect() as conn:
            receipt = conn.execute(
                """
                SELECT conversation_id FROM chatgpt_session_create_receipts
                WHERE job_id=? AND attempt_id=?
                """,
                (job["job_id"], job["active_attempt_id"]),
            ).fetchone()
        self.assertEqual(receipt["conversation_id"], expected)

        self.client._defer_session_create_reconciliation(
            job,
            {
                "account": "acct1",
                "user_message_id": rec["user_message_id"],
                "submitted_at": rec["submitted_at"],
            },
            next_probe_at=time.time() + 120,
            conversation_id=expected,
        )

        with self.client._connect() as conn:
            saved_job = conn.execute(
                "SELECT conversation_id FROM chatgpt_jobs WHERE job_id=?",
                (job["job_id"],),
            ).fetchone()
            saved_receipt = conn.execute(
                """
                SELECT conversation_id FROM chatgpt_session_create_receipts
                WHERE job_id=? AND attempt_id=?
                """,
                (job["job_id"], job["active_attempt_id"]),
            ).fetchone()
        self.assertEqual(saved_job["conversation_id"], expected)
        self.assertEqual(saved_receipt["conversation_id"], expected)

        lease = self.make_lease()
        try:
            with self.client._connect() as conn:
                conn.execute(
                    """
                    UPDATE chatgpt_job_reconciliations
                    SET state='leased',lease_holder=?,lease_fencing_token=?
                    WHERE job_id=? AND state='pending'
                    """,
                    (lease.holder, lease.fencing_token, job["job_id"]),
                )
                conn.commit()

            captured = {}

            def reconcile_stub(*args, **kwargs):
                captured.update(kwargs)
                return {
                    "_cooldown_deferred": True,
                    "conversation_id": expected,
                    "account": "acct1",
                }

            with (
                patch.object(
                    self.client, "_reconcile_session_create",
                    side_effect=reconcile_stub,
                ),
                patch.object(
                    self.client, "_release_cooldown_deferred_reconciliation"
                ),
            ):
                self.client._process_reconciliation_claim(lease, rec)

            self.assertEqual(captured["conversation_id"], expected)
        finally:
            lease.release()

    def test_known_conv_id_low_attempt_job_is_claimed_first(self):
        old_job, _ = self.enqueue_row(conversation_id=None, attempts=20)
        expected = str(uuid.uuid4())
        new_job, _ = self.enqueue_row(
            conversation_id=expected, attempts=0
        )
        self.client._record_harvest_rate_limit("acct1")

        with self.client._connect() as conn:
            rows = conn.execute(
                """
                SELECT job_id,next_probe_at
                FROM chatgpt_job_reconciliations
                WHERE job_id IN (?,?)
                """,
                (old_job["job_id"], new_job["job_id"]),
            ).fetchall()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["next_probe_at"], rows[1]["next_probe_at"])

        self.client._harvest_account_cooldowns.pop("acct1", None)
        seen = []

        with (
            patch(
                "src.session_ops.direct_client_pkg.reconciliation_engine._now",
                return_value="2099-01-01T00:00:00Z",
            ),
            patch.object(
                self.client, "_get_harvest_cooldown_until",
                return_value=0.0,
            ),
            patch.object(
                self.client, "_process_reconciliation_claim",
                side_effect=lambda _lease, row: seen.append(row["job_id"]),
            ),
        ):
            self.client._run_reconciliation_account("acct1")

        self.assertGreaterEqual(len(seen), 2)
        self.assertEqual(seen[:2], [new_job["job_id"], old_job["job_id"]])

    def test_unknown_conv_id_repeated_429_uses_exponential_backoff(self):
        job, _ = self.enqueue_row(conversation_id=None)
        lease = self.make_lease()
        base_time = 1_800_000_000.0
        observed = []

        try:
            for attempts, minimum in ((1, 60), (2, 120), (3, 240)):
                with self.client._connect() as conn:
                    conn.execute(
                        """
                        UPDATE chatgpt_job_reconciliations
                        SET state='leased',lease_holder=?,lease_fencing_token=?
                        WHERE job_id=?
                        """,
                        (lease.holder, lease.fencing_token, job["job_id"]),
                    )
                    conn.commit()
                    row = dict(
                        conn.execute(
                            "SELECT * FROM chatgpt_job_reconciliations "
                            "WHERE job_id=?",
                            (job["job_id"],),
                        ).fetchone()
                    )

                with (
                    patch(
                        "src.session_ops.chatgpt_direct_client.time.time",
                        return_value=base_time,
                    ),
                    patch.object(
                        self.client, "_get_harvest_cooldown_until",
                        return_value=base_time + 10,
                    ),
                    patch.object(
                        self.client, "_jitter_fn",
                        side_effect=lambda low, high: 0.0,
                    ),
                ):
                    self.client._reschedule_reconciliation(
                        lease, row, "HTTP 429",
                        attempts=attempts, error_status=429,
                    )

                with self.client._connect() as conn:
                    saved = conn.execute(
                        """
                        SELECT next_probe_at,probe_attempts
                        FROM chatgpt_job_reconciliations WHERE job_id=?
                        """,
                        (job["job_id"],),
                    ).fetchone()

                due = datetime.fromisoformat(
                    saved["next_probe_at"].replace("Z", "+00:00")
                ).timestamp()
                delay = due - base_time
                observed.append(delay)
                self.assertGreaterEqual(delay, minimum)
                self.assertEqual(saved["probe_attempts"], attempts)

            self.assertEqual(observed, [60.0, 120.0, 240.0])
        finally:
            lease.release()

    def test_run_operation_syncs_receipt_and_job_and_fair_claim_reserves_unknown_slot(self):
        self.client.max_queue_size = 32
        known_success_id = str(uuid.uuid4())
        known_pending_id = str(uuid.uuid4())

        def prepare_running_job():
            job, _ = self.enqueue_row()
            with self.client._connect() as conn:
                conn.execute(
                    """
                    UPDATE chatgpt_session_create_receipts
                    SET conversation_id=''
                    WHERE job_id=?
                    """,
                    (job["job_id"],),
                )
                conn.commit()
                row = dict(
                    conn.execute(
                        "SELECT * FROM chatgpt_jobs WHERE job_id=?",
                        (job["job_id"],),
                    ).fetchone()
                )
            row["active_attempt_id"] = job["active_attempt_id"]
            return row

        for cause, expected_id in (
            ("SUCCESS", known_success_id),
            ("RECONCILE_PENDING", known_pending_id),
        ):
            with self.subTest(terminal_cause=cause):
                row = prepare_running_job()

                def create_chat(_prompt_path, **kwargs):
                    kwargs["result_out"].update(
                        {
                            "conversation_id": expected_id,
                            "account": "acct1",
                            "terminal_cause": cause,
                            "outcomes": {},
                        }
                    )
                    return 0

                with (
                    patch.object(
                        self.client, "_validate_create_account",
                        return_value=("acct1",),
                    ),
                    patch.object(
                        self.client._cli, "load_rotation",
                        return_value={"last": {"conv_id": None}},
                    ),
                    patch.object(
                        self.client._cli, "create_chat_rotating",
                        side_effect=create_chat,
                    ),
                    patch.object(
                        self.client, "_reconcile_session_create",
                        return_value={
                            "conversation_id": expected_id, "account": "acct1"
                        },
                    ),
                ):
                    result = self.client._run_operation(row)

                self.assertEqual(
                    result.get("_reconcile_pending", False),
                    cause == "RECONCILE_PENDING",
                )
                with self.client._connect() as conn:
                    saved_job = conn.execute(
                        "SELECT conversation_id FROM chatgpt_jobs WHERE job_id=?",
                        (row["job_id"],),
                    ).fetchone()
                    saved_receipt = conn.execute(
                        """
                        SELECT conversation_id FROM chatgpt_session_create_receipts
                        WHERE job_id=? AND attempt_id=?
                        """,
                        (row["job_id"], row["active_attempt_id"]),
                    ).fetchone()
                self.assertEqual(saved_job["conversation_id"], expected_id)
                self.assertEqual(saved_receipt["conversation_id"], "")

        for index in range(8):
            self.enqueue_row(
                conversation_id=str(uuid.uuid4()), attempts=index
            )
        unknown_job, _ = self.enqueue_row(conversation_id=None)

        with self.client._connect() as conn:
            conn.execute(
                """
                UPDATE chatgpt_job_reconciliations
                SET next_probe_at='2000-01-01T00:00:00Z',state='pending'
                """
            )
            conn.commit()

        claimed = []
        with (
            patch(
                "src.session_ops.direct_client_pkg.reconciliation_engine._now",
                return_value="2099-01-01T00:00:00Z",
            ),
            patch.object(
                self.client, "_get_harvest_cooldown_until",
                return_value=0.0,
            ),
            patch.object(
                self.client, "_process_reconciliation_claim",
                side_effect=lambda _lease, row: claimed.append(row["job_id"]),
            ),
            patch.object(
                self.client,
                "_sleep_fn",
                create=True,
            ) as sleep_mock,
        ):
            self.client._run_reconciliation_account("acct1")

        self.assertEqual(len(claimed), 8)
        self.assertIn(unknown_job["job_id"], claimed)
        sleep_mock.assert_not_called()

    def test_ensure_schema_preserves_outer_transaction(self):
        from src.session_ops.reconciliation import ensure_schema

        conn = self.client._connect()
        try:
            conn.execute("BEGIN")

            ensure_schema(conn)

            self.assertTrue(conn.in_transaction)

            columns = {
                row[1]
                for row in conn.execute(
                    "PRAGMA table_info(chatgpt_job_reconciliations)"
                ).fetchall()
            }
            self.assertIn("scan_state_json", columns)

            conn.rollback()
            self.assertFalse(conn.in_transaction)
        finally:
            conn.close()

    def test_released_lease_cannot_be_renewed_and_keeps_fence(self):
        lease = self.make_lease()
        token = lease.fencing_token

        lease.release()

        self.assertFalse(lease.renew())
        self.assertFalse(lease.valid())

        with self.client._connect() as conn:
            row = conn.execute(
                """
                SELECT lease_holder,fencing_token,expires_at
                FROM chatgpt_reconcile_leases
                WHERE account_id=?
                """,
                ("acct1",),
            ).fetchone()

        self.assertIsNotNone(row)
        self.assertEqual(row["lease_holder"], lease.holder)
        self.assertEqual(row["fencing_token"], token)
        self.assertEqual(
            row["expires_at"],
            "1970-01-01T00:00:00Z",
        )

        next_lease = AccountReconcileLease(
            self.client._connect,
            self.runtime,
            "acct1",
            lease_seconds=90,
        )
        try:
            self.assertTrue(next_lease.acquire())
            self.assertGreater(next_lease.fencing_token, token)
        finally:
            next_lease.release()

    def test_unknown_jobs_are_paced_across_account_batch(self):
        first, _ = self.enqueue_row(conversation_id=None)
        second, _ = self.enqueue_row(conversation_id=None)

        with self.client._connect() as conn:
            conn.execute(
                """
                UPDATE chatgpt_job_reconciliations
                SET next_probe_at='2000-01-01T00:00:00Z',
                    state='pending'
                """
            )
            conn.commit()

        processed = []
        sleeps = []

        def process(_lease, row):
            processed.append(row["job_id"])

        def sleep(seconds):
            sleeps.append(seconds)
            time.sleep(seconds)

        with (
            patch(
                "src.session_ops.direct_client_pkg.reconciliation_engine._now",
                return_value="2099-01-01T00:00:00Z",
            ),
            patch(
                "src.session_ops.direct_client_pkg.reconciliation_engine.reconciliation_candidate_pacing_seconds",
                return_value=0.02,
            ),
            patch.object(
                self.client,
                "_get_harvest_cooldown_until",
                return_value=0.0,
            ),
            patch.object(
                self.client,
                "_process_reconciliation_claim",
                side_effect=process,
            ),
            patch.object(
                self.client,
                "_sleep_fn",
                side_effect=sleep,
                create=True,
            ),
        ):
            self.client._run_reconciliation_account("acct1")

        self.assertEqual(len(processed), 2)
        self.assertIn(first["job_id"], processed)
        self.assertIn(second["job_id"], processed)
        self.assertTrue(sleeps)
        # The pacing deadline includes loop overhead, so the sum of
        # requested sleep slices can be slightly below the nominal duration.
        self.assertGreaterEqual(sum(sleeps), 0.015)

    def test_reconciliation_stops_after_shutdown_during_pacing(self):
        self.enqueue_row(conversation_id=None)
        self.enqueue_row(conversation_id=None)

        with self.client._connect() as conn:
            conn.execute(
                """
                UPDATE chatgpt_job_reconciliations
                SET next_probe_at='2000-01-01T00:00:00Z',
                    state='pending'
                """
            )
            conn.commit()

        processed = []

        def process(_lease, row):
            processed.append(row["job_id"])
            if len(processed) == 1:
                self.client._closed = True

        try:
            with (
                patch(
                    "src.session_ops.direct_client_pkg.reconciliation_engine._now",
                    return_value="2099-01-01T00:00:00Z",
                ),
                patch.object(
                    self.client,
                    "_get_harvest_cooldown_until",
                    return_value=0.0,
                ),
                patch.object(
                    self.client,
                    "_process_reconciliation_claim",
                    side_effect=process,
                ),
                patch.object(
                    self.client,
                    "_sleep_fn",
                    side_effect=lambda _seconds: None,
                    create=True,
                ),
            ):
                self.client._run_reconciliation_account("acct1")

            self.assertEqual(len(processed), 1)
        finally:
            self.client._closed = False

    def test_release_cannot_be_resurrected_by_blocked_renew(self):
        """release() must tombstone after an in-flight renew completes."""
        lease = self.make_lease()

        renew_entered_transaction = threading.Event()
        allow_renew_transaction = threading.Event()
        release_started = threading.Event()
        release_finished = threading.Event()

        renew_results = []
        errors = []

        original_connect = lease.connect

        class BlockingRenewConnection:
            def __init__(self, wrapped):
                self.wrapped = wrapped

            def execute(self, sql, parameters=()):
                if (
                    sql.strip().upper() == "BEGIN IMMEDIATE"
                    and threading.current_thread().name == "controlled-renew"
                ):
                    renew_entered_transaction.set()
                    if not allow_renew_transaction.wait(timeout=5.0):
                        raise TimeoutError(
                            "controlled renew was not released"
                        )

                return self.wrapped.execute(sql, parameters)

            def __getattr__(self, name):
                return getattr(self.wrapped, name)

        lease.connect = lambda: BlockingRenewConnection(
            original_connect()
        )

        def run_renew():
            try:
                renew_results.append(lease.renew())
            except BaseException as exc:
                errors.append(exc)

        def run_release():
            release_started.set()
            try:
                lease.release()
            except BaseException as exc:
                errors.append(exc)
            finally:
                release_finished.set()

        renew_thread = threading.Thread(
            target=run_renew,
            name="controlled-renew",
        )
        release_thread = threading.Thread(
            target=run_release,
            name="controlled-release",
        )

        try:
            renew_thread.start()

            self.assertTrue(
                renew_entered_transaction.wait(timeout=5.0),
                "renew did not reach its controlled write transaction",
            )

            # renew is now blocked while holding the lease state lock.
            self.assertFalse(
                lease._state_lock.acquire(blocking=False),
                "renew did not hold the state lock",
            )

            release_thread.start()

            self.assertTrue(
                release_started.wait(timeout=5.0),
                "release thread did not start",
            )

            # release must wait for renew, not race past its SQLite write.
            self.assertFalse(
                release_finished.wait(timeout=0.05),
                "release unexpectedly finished while renew was blocked",
            )

        finally:
            # Always unblock renew, including when an assertion fails.
            allow_renew_transaction.set()

            renew_thread.join(timeout=5.0)

            if renew_thread.is_alive():
                errors.append(
                    AssertionError("renew thread did not terminate")
                )

            if release_thread.ident is not None:
                release_thread.join(timeout=5.0)

            if release_thread.ident is not None and release_thread.is_alive():
                errors.append(
                    AssertionError("release thread did not terminate")
                )

        self.assertEqual(errors, [])
        self.assertEqual(renew_results, [True])
        self.assertTrue(release_finished.is_set())

        # The final database state must be the release tombstone,
        # never the expiration written by the earlier renewal.
        with self.client._connect() as conn:
            row = conn.execute(
                """
                SELECT lease_holder,fencing_token,expires_at
                FROM chatgpt_reconcile_leases
                WHERE account_id=?
                """,
                ("acct1",),
            ).fetchone()

        self.assertIsNotNone(row)
        self.assertEqual(row["lease_holder"], lease.holder)
        self.assertEqual(row["fencing_token"], lease.fencing_token)
        self.assertEqual(
            row["expires_at"],
            "1970-01-01T00:00:00Z",
        )

        self.assertFalse(lease.valid())
        self.assertFalse(lease.renew())


if __name__ == "__main__":
    unittest.main()
