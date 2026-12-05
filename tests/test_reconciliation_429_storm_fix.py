# tests/test_reconciliation_429_storm_fix.py
import json
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import scripts.chatgpt_send as chatgpt_send
from tests.test_so_mcp_p2_speed import ClientTestCase
from src.session_ops.reconciliation import AccountReconcileLease


def api_stub():
    api = chatgpt_send.ChatGPTAPI.__new__(chatgpt_send.ChatGPTAPI)
    api.account = "acct1"
    api.is_anon = False
    api.last_failure_retry_after = None
    api.last_headers = {}
    api.req = Mock(return_value=(200, "{}"))
    return api


def reconcile(api, **kwargs):
    kwargs.setdefault("candidate_pacing_seconds", 0)
    return chatgpt_send.reconcile_session_create(
        api, Path("/tmp/p.txt"), "hello", str(uuid.uuid4()),
        "2026-12-01T12:00:00Z", retry_429=False, **kwargs,
    )


class ListConversations429Tests(ClientTestCase):
    def test_deadline_stops_pagination_and_clamps_request_timeouts(self):
        api = api_stub()
        api.req.return_value = (
            200, json.dumps({"items": [{"id": "a"}, {"id": "b"}], "has_more": True})
        )
        with patch.object(chatgpt_send.time, "monotonic",
                          side_effect=[10.0, 12.5]):
            _, status, _ = api.list_conversations(
                page_size=2, max_pages=10,
                timeout=15, total_timeout=25, connect_timeout=5, read_timeout=15,
                deadline_monotonic=12.0,
            )
        self.assertEqual(status, 0)
        self.assertEqual(api.req.call_count, 1)
        kwargs = api.req.call_args.kwargs
        for name in ("timeout", "total_timeout",
                     "connect_timeout", "read_timeout"):
            self.assertLessEqual(kwargs[name], 2.0)

    def test_candidate_get_clamps_timeouts_to_remaining_deadline(self):
        api = api_stub()
        candidate_id = str(uuid.uuid4())
        api.list_conversations = Mock(return_value=(
            [{"id": candidate_id}], 200, None
        ))
        api.req.return_value = (200, '{"mapping":{}}')

        with patch.object(chatgpt_send.time, "monotonic",
                          return_value=10.0):
            try:
                reconcile(api, max_probe_seconds=3.0)
            except chatgpt_send.WorkItemSubmitEvidenceError:
                pass

        self.assertEqual(api.req.call_count, 1)
        method = api.req.call_args.args[0]
        self.assertEqual(method, "GET")
        kwargs = api.req.call_args.kwargs
        for name in ("timeout", "total_timeout",
                     "connect_timeout", "read_timeout"):
            self.assertLessEqual(kwargs[name], 3.0)


class Reconcile429Tests(ClientTestCase):
    def test_list_429_fails_fast_preserving_retry_after(self):
        api = api_stub()

        def list_429(**kwargs):
            api.last_failure_retry_after = 17
            return [], 429, "rate limited"

        api.list_conversations = Mock(side_effect=list_429)
        with self.assertRaises(chatgpt_send.WorkItemSubmitEvidenceError) as cm:
            reconcile(api)
        self.assertEqual(cm.exception.code, "OUTCOME_UNKNOWN")
        self.assertEqual(cm.exception.status, 429)
        self.assertEqual(cm.exception.retry_after, 17)
        self.assertEqual(api.list_conversations.call_count, 1)

    def test_candidate_get_429_fails_fast(self):
        api = api_stub()
        candidate_id = str(uuid.uuid4())
        api.list_conversations = Mock(return_value=(
            [{"id": candidate_id}], 200, None
        ))

        def get_429(*args, **kwargs):
            api.last_failure_retry_after = 23
            return 429, '{"retry_after":23}'

        api.req.side_effect = get_429
        with self.assertRaises(chatgpt_send.WorkItemSubmitEvidenceError) as cm:
            reconcile(api)
        self.assertEqual(cm.exception.code, "OUTCOME_UNKNOWN")
        self.assertEqual(cm.exception.status, 429)
        self.assertEqual(cm.exception.retry_after, 23)
        self.assertEqual(api.req.call_count, 1)

    def test_probe_deadline_is_outcome_unknown(self):
        api = api_stub()
        api.list_conversations = Mock(return_value=([], 200, None))
        with patch.object(chatgpt_send.time, "monotonic",
                          side_effect=[0.0, 2.0]):
            with self.assertRaises(chatgpt_send.WorkItemSubmitEvidenceError) as cm:
                reconcile(api, max_probe_seconds=1)
        self.assertEqual(cm.exception.code, "OUTCOME_UNKNOWN")

    def test_candidate_pacing_only_between_candidates(self):
        api = api_stub()
        api.list_conversations = Mock(return_value=(
            [{"id": str(uuid.uuid4())}, {"id": str(uuid.uuid4())}],
            200, None,
        ))
        api.req.return_value = (200, '{"mapping":{}}')
        with patch.object(chatgpt_send.time, "sleep") as sleep:
            try:
                reconcile(api, candidate_pacing_seconds=0.25)
            except chatgpt_send.WorkItemSubmitEvidenceError:
                pass
        self.assertEqual(api.req.call_count, 2)
        sleep.assert_called_once_with(0.25)


class ReconciliationWorkerTests(ClientTestCase):
    def setUp(self):
        super().setUp()
        self.client = self.make_client(enable_async_harvest=False)

    def enqueue_row(self, state="pending",
                    next_probe_at="2000-01-01T00:00:00Z", attempts=0,
                    submitted_at="2026-12-01T12:00:00Z"):
        with patch.object(self.client._executor, "submit"), \
             patch.object(self.client, "_validate_create_account",
                          return_value=("acct1",)):
            admitted = self.client.enqueue(
                principal_id="p1", tenant_id="t1",
                operation="session.create",
                arguments={"account": "acct1", "prompt": "durable prompt"},
                idempotency_key="storm-" + uuid.uuid4().hex,
            )
        job_id = admitted["job_id"]
        user_message_id = str(uuid.uuid4())
        with self.client._connect() as conn:
            conn.execute(
                "UPDATE chatgpt_jobs SET status=?, phase=?, "
                "resolved_account='acct1' WHERE job_id=?",
                ("running", "RECONCILE_PENDING", job_id),
            )
            attempt_id = conn.execute(
                "SELECT active_attempt_id FROM chatgpt_jobs WHERE job_id=?",
                (job_id,),
            ).fetchone()[0]
            conn.execute(
                "UPDATE chatgpt_session_create_receipts "
                "SET state='POST_STARTED', account='acct1', "
                "user_message_id=? WHERE attempt_id=?",
                (user_message_id, attempt_id),
            )
            conn.execute(
                "UPDATE chatgpt_session_create_receipts "
                "SET state='SUBMITTED', submitted_at=?, http_status=200 "
                "WHERE attempt_id=?",
                (submitted_at, attempt_id),
            )
            conn.execute(
                "INSERT INTO chatgpt_job_reconciliations "
                "(job_id,account_id,user_message_id,submitted_at,http_status,"
                "state,next_probe_at,probe_attempts,updated_at) "
                "VALUES(?,?,?,?,200,?,?,?,?)",
                (job_id, "acct1", user_message_id, submitted_at,
                 state, next_probe_at, attempts, submitted_at),
            )
            conn.commit()
            row = dict(conn.execute(
                "SELECT * FROM chatgpt_job_reconciliations WHERE job_id=?",
                (job_id,),
            ).fetchone())
        row["operation"] = "session.create"
        return admitted, row

    def make_lease(self, account="acct1"):
        lease = AccountReconcileLease(
            self.client._connect, self.runtime, account
        )
        self.assertTrue(lease.acquire())
        return lease

    def test_existing_cooldown_does_not_probe_or_burn_attempt(self):
        _, row = self.enqueue_row()
        with patch.object(self.client, "_get_harvest_cooldown_until",
                          return_value=time.time() + 300), \
             patch.object(self.client, "_process_reconciliation_claim") as probe:
            self.client._run_reconciliation_account("acct1")
        probe.assert_not_called()
        with self.client._connect() as conn:
            attempts = conn.execute(
                "SELECT probe_attempts FROM chatgpt_job_reconciliations "
                "WHERE job_id=?", (row["job_id"],),
            ).fetchone()[0]
        self.assertEqual(attempts, 0)

    def test_expired_deferred_row_becomes_outcome_unknown(self):
        _, row = self.enqueue_row(
            submitted_at="2000-01-01T00:00:00Z"
        )
        lease = self.make_lease()
        try:
            with self.client._connect() as conn:
                conn.execute(
                    "UPDATE chatgpt_job_reconciliations SET state='leased', "
                    "lease_holder=?, lease_fencing_token=? WHERE job_id=?",
                    (lease.holder, lease.fencing_token, row["job_id"]),
                )
                conn.commit()
                row = dict(conn.execute(
                    "SELECT * FROM chatgpt_job_reconciliations WHERE job_id=?",
                    (row["job_id"],),
                ).fetchone())
            row["operation"] = "session.create"
            self.client._release_cooldown_deferred_reconciliation(
                lease, row
            )
            with self.client._connect() as conn:
                state = conn.execute(
                    "SELECT state FROM chatgpt_job_reconciliations "
                    "WHERE job_id=?", (row["job_id"],),
                ).fetchone()[0]
            self.assertEqual(state, "outcome_unknown")
        finally:
            lease.release()

    def test_later_next_probe_at_is_preserved(self):
        _, row = self.enqueue_row(
            next_probe_at="2999-01-01T00:00:00Z",
            submitted_at=datetime.now(timezone.utc).isoformat(),
        )
        lease = self.make_lease()
        try:
            with self.client._connect() as conn:
                conn.execute(
                    "UPDATE chatgpt_job_reconciliations SET state='leased', "
                    "lease_holder=?, lease_fencing_token=? WHERE job_id=?",
                    (lease.holder, lease.fencing_token, row["job_id"]),
                )
                conn.commit()
                row = dict(conn.execute(
                    "SELECT * FROM chatgpt_job_reconciliations WHERE job_id=?",
                    (row["job_id"],),
                ).fetchone())
            row["operation"] = "session.create"
            self.client._release_cooldown_deferred_reconciliation(
                lease, row
            )
            with self.client._connect() as conn:
                value = conn.execute(
                    "SELECT next_probe_at FROM chatgpt_job_reconciliations "
                    "WHERE job_id=?", (row["job_id"],),
                ).fetchone()[0]
            self.assertEqual(value, "2999-01-01T00:00:00Z")
        finally:
            lease.release()

    def test_post_429_defers_second_claimed_row_and_stale_fence_rejected(self):
        _, first = self.enqueue_row()
        _, second = self.enqueue_row()
        seen = []

        def process(lease, row, *args, **kwargs):
            seen.append(row["job_id"])
            if row["job_id"] == first["job_id"]:
                self.client._harvest_account_cooldowns["acct1"] = (
                    time.time() + 120
                )

        with patch.object(self.client, "_process_reconciliation_claim",
                          side_effect=process):
            self.client._run_reconciliation_account("acct1")
        self.assertIn(first["job_id"], seen)
        self.assertNotIn(second["job_id"], seen)
        with self.client._connect() as conn:
            attempts = conn.execute(
                "SELECT probe_attempts FROM chatgpt_job_reconciliations "
                "WHERE job_id=?", (second["job_id"],),
            ).fetchone()[0]
        self.assertEqual(attempts, 0)

        lease = self.make_lease()
        try:
            with self.client._connect() as conn:
                conn.execute(
                    "UPDATE chatgpt_job_reconciliations SET state='leased', "
                    "lease_holder=?, lease_fencing_token=? WHERE job_id=?",
                    (lease.holder, lease.fencing_token, second["job_id"]),
                )
                conn.commit()
                row = dict(conn.execute(
                    "SELECT * FROM chatgpt_job_reconciliations WHERE job_id=?",
                    (second["job_id"],),
                ).fetchone())
            row["operation"] = "session.create"
            stale_lease = Mock(
                account_id=lease.account_id,
                holder=lease.holder,
                fencing_token=lease.fencing_token - 1,
                valid=Mock(return_value=True),
            )
            self.client._release_cooldown_deferred_reconciliation(
                stale_lease, row
            )
            with self.client._connect() as conn:
                state = conn.execute(
                    "SELECT state FROM chatgpt_job_reconciliations "
                    "WHERE job_id=?", (second["job_id"],),
                ).fetchone()[0]
            self.assertEqual(state, "leased")
        finally:
            lease.release()

    def test_cleanup_orphaned_reconciliations_transitions_and_idempotency(self):
        cases = [
            ("succeeded", "pending", "completed"),
            ("failed", "pending", "outcome_unknown"),
            ("succeeded", "leased", "completed"),
            ("failed", "leased", "outcome_unknown"),
        ]
        job_ids = []
        for job_status, rec_state, expected in cases:
            admitted, _ = self.enqueue_row(state=rec_state)
            job_ids.append((admitted["job_id"], job_status, expected))
        _, active = self.enqueue_row(state="leased")
        active_id = active["job_id"]

        active_lease = self.make_lease("acct2")
        try:
            with self.client._connect() as conn:
                for job_id, job_status, _ in job_ids:
                    conn.execute(
                        "UPDATE chatgpt_jobs SET status=? WHERE job_id=?",
                        (job_status, job_id),
                    )
                    if job_status in ("succeeded", "failed"):
                        conn.execute(
                            "UPDATE chatgpt_job_reconciliations SET "
                            "lease_holder='expired', lease_fencing_token=1 "
                            "WHERE job_id=? AND state='leased'",
                            (job_id,),
                        )
                conn.execute(
                    "UPDATE chatgpt_jobs SET status='succeeded' WHERE job_id=?",
                    (active_id,),
                )
                conn.execute(
                    "UPDATE chatgpt_job_reconciliations SET account_id='acct2', "
                    "lease_holder=?, lease_fencing_token=?, state='leased' "
                    "WHERE job_id=?",
                    (active_lease.holder, active_lease.fencing_token, active_id),
                )
                before_jobs = conn.execute(
                    "SELECT job_id,status,phase,resolved_account "
                    "FROM chatgpt_jobs ORDER BY job_id"
                ).fetchall()
                conn.commit()

            self.assertEqual(self.client._cleanup_orphaned_reconciliations(), 4)
            with self.client._connect() as conn:
                states = {
                    r["job_id"]: r["state"] for r in conn.execute(
                        "SELECT job_id,state FROM chatgpt_job_reconciliations"
                    ).fetchall()
                }
                after_jobs = conn.execute(
                    "SELECT job_id,status,phase,resolved_account "
                    "FROM chatgpt_jobs ORDER BY job_id"
                ).fetchall()
            self.assertEqual(
                [states[job_id] for job_id, _, _ in job_ids],
                [expected for _, _, expected in job_ids],
            )
            self.assertEqual(states[active_id], "leased")
            self.assertEqual([tuple(r) for r in after_jobs],
                             [tuple(r) for r in before_jobs])
            self.assertEqual(self.client._cleanup_orphaned_reconciliations(), 0)
        finally:
            active_lease.release()

    def test_metrics_snapshot_joins_reconciliation_rows(self):
        self.enqueue_row()
        metrics = self.client._reconciliation_metrics_snapshot()
        self.assertGreaterEqual(metrics["outstanding"], 1)
        self.assertGreaterEqual(metrics["probe_attempts_total"], 0)

    def test_metrics_log_throttle_and_change_detection(self):
        metrics = self.client._reconciliation_metrics_snapshot()
        self.client._reconcile_metrics_last_at = None
        self.client._reconcile_metrics_last_key = None
        with patch("src.session_ops.chatgpt_direct_client.time.monotonic",
                   side_effect=[10.0, 20.0, 21.0, 82.0]), \
             patch("src.session_ops.chatgpt_direct_client.logger.info") as log:
            self.client._maybe_log_reconciliation_metrics(metrics)
            self.client._maybe_log_reconciliation_metrics(metrics)
            changed = dict(metrics, outstanding=metrics["outstanding"] + 1)
            self.client._maybe_log_reconciliation_metrics(changed)
            self.client._maybe_log_reconciliation_metrics(changed)
        self.assertEqual(log.call_count, 3)

    def test_reconcile_session_create_caller_omits_max_probe_seconds(self):
        from unittest.mock import create_autospec, patch

        admitted, _ = self.enqueue_row()
        job_id = admitted["job_id"]
        with self.client._connect() as conn:
            conn.execute(
                "UPDATE chatgpt_jobs SET prompt_path='/tmp/p.txt' WHERE job_id=?",
                (job_id,),
            )
            conn.commit()
            job = conn.execute(
                "SELECT * FROM chatgpt_jobs WHERE job_id=?", (job_id,)
            ).fetchone()
        api = Mock()
        reconcile = create_autospec(
            chatgpt_send.reconcile_session_create,
            side_effect=chatgpt_send.WorkItemSubmitEvidenceError(
                "OUTCOME_UNKNOWN", "test", True, status=404
            ),
        )
        with (
            patch.object(self.client._cli, "ChatGPTAPI", return_value=api),
            patch.object(self.client._cli, "load_prompt_text", return_value="test"),
            patch.object(self.client._cli, "reconcile_session_create", reconcile),
            self.assertRaises(Exception),
        ):
            self.client._reconcile_session_create(job)

        kwargs = reconcile.call_args.kwargs
        self.assertIs(kwargs["retry_429"], False)
        self.assertGreaterEqual(
            kwargs["candidate_pacing_seconds"], 4.5
        )
        # Unknown-ID scans use the longer request timeout. The account
        # flock is released before probing; lease_guard and the single-
        # candidate limit bound the actual reconciliation work.
        self.assertEqual(kwargs["max_probe_seconds"], 25.0)
        self.assertNotIn("max_probe_candidates", kwargs)
