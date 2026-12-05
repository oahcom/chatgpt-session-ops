from __future__ import annotations

import fcntl
import json
import os
import time
import unittest
import uuid
from datetime import datetime, timezone
from unittest.mock import patch

from src.session_ops.chatgpt_direct_client import SessionOpsError
from src.session_ops.reconciliation import AccountReconcileLease
from tests.test_so_mcp_p2_speed import ClientTestCase


class BoundedScanAndCooldownTests(ClientTestCase):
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
                idempotency_key="bounded-scan-" + uuid.uuid4().hex,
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
                SET status='running',phase='RECONCILE_PENDING',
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
                SET state='POST_STARTED',account='acct1',user_message_id=?
                WHERE job_id=? AND attempt_id=?
                """,
                (user_message_id, job_id, attempt_id),
            )
            conn.execute(
                """
                UPDATE chatgpt_session_create_receipts
                SET state='SUBMITTED',submitted_at=?,http_status=200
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

    def test_unknown_conv_id_bounded_scan_lease_guard_and_flock_release(self):
        job, rec = self.enqueue_row()
        lease = self.make_lease()
        candidate_ids = [str(uuid.uuid4()), str(uuid.uuid4())]
        scan_state = {
            "candidates": candidate_ids,
            "cursor": 1,
            "matches": [],
            "captured_at": time.time(),
        }

        try:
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

            first_row = dict(rec)
            first_row.update(
                {
                    "scan_state_json": None,
                    "lease_holder": lease.holder,
                    "lease_fencing_token": lease.fencing_token,
                }
            )
            with patch.object(
                self.client, "_reconcile_session_create",
                return_value={
                    "_scan_pending": True,
                    "account": "acct1",
                    "scan_state": scan_state,
                },
            ):
                before = time.time()
                self.client._process_reconciliation_claim(lease, first_row)

            with self.client._connect() as conn:
                saved = conn.execute(
                    """
                    SELECT state,scan_state_json,next_probe_at,probe_attempts
                    FROM chatgpt_job_reconciliations WHERE job_id=?
                    """,
                    (job["job_id"],),
                ).fetchone()
            self.assertEqual(saved["state"], "pending")
            self.assertEqual(json.loads(saved["scan_state_json"]), scan_state)
            self.assertEqual(saved["probe_attempts"], 1)
            due = datetime.fromisoformat(
                saved["next_probe_at"].replace("Z", "+00:00")
            ).timestamp()
            self.assertGreaterEqual(due, before + 4.5)

        finally:
            lease.release()

        from scripts.chatgpt_send import (
            WorkItemSubmitEvidenceError,
            reconcile_session_create,
        )

        user_message_id = str(uuid.uuid4())
        submitted_at = (
            datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        )

        class FakeAPI:
            account = "acct1"
            is_anon = False
            last_failure_retry_after = None
            last_headers = {}

            def __init__(self):
                self.list_calls = 0
                self.get_calls = 0

            def list_conversations(self, **kwargs):
                self.list_calls += 1
                return ([{"id": str(uuid.uuid4()), "updated": submitted_at}], 200, None)

            def req(self, *args, **kwargs):
                self.get_calls += 1
                return 500, ""

        api = FakeAPI()
        with self.assertRaises(WorkItemSubmitEvidenceError):
            reconcile_session_create(
                api, "prompt.txt", "durable prompt",
                user_message_id, submitted_at,
                lease_guard=lambda: False,
            )
        self.assertEqual((api.list_calls, api.get_calls), (0, 0))

        api = FakeAPI()
        guard_values = iter((True, False))
        with self.assertRaises(WorkItemSubmitEvidenceError):
            reconcile_session_create(
                api, "prompt.txt", "durable prompt",
                user_message_id, submitted_at,
                lease_guard=lambda: next(guard_values, False),
            )
        self.assertEqual((api.list_calls, api.get_calls), (1, 0))

        lock_path = (
            self.client._cli.account_submit_lock_path("acct1")
            + ".lock.flock"
        )
        os.makedirs(os.path.dirname(lock_path), exist_ok=True)
        flock_job, _ = self.enqueue_row()
        with self.client._connect() as conn:
            conn.execute(
                """
                UPDATE chatgpt_job_reconciliations
                SET next_probe_at='2000-01-01T00:00:00Z'
                WHERE job_id=?
                """,
                (flock_job["job_id"],),
            )
            conn.commit()

        acquired = []

        def inspect_flock(_lease, _row):
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    acquired.append(False)
                else:
                    acquired.append(True)
                    fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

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
                side_effect=inspect_flock,
            ),
        ):
            self.client._run_reconciliation_account("acct1")
        self.assertTrue(acquired)
        self.assertTrue(all(acquired))

    def test_http_200_incomplete_reply_preserves_newer_429_cooldown(self):
        from scripts.chatgpt_send import WorkItemSubmitEvidenceError

        effective_conv_id = str(uuid.uuid4())
        job, _ = self.enqueue_row()

        with self.client._connect() as conn:
            receipt = conn.execute(
                """
                SELECT attempt_id FROM chatgpt_session_create_receipts
                WHERE job_id=?
                """,
                (job["job_id"],),
            ).fetchone()
            conn.execute(
                """
                UPDATE chatgpt_session_create_receipts SET conversation_id=?
                WHERE job_id=? AND attempt_id=?
                """,
                (effective_conv_id, job["job_id"], receipt["attempt_id"]),
            )
            conn.commit()
            row = conn.execute(
                """
                SELECT j.*,r.attempt_id AS active_attempt_id
                FROM chatgpt_jobs j
                JOIN chatgpt_session_create_receipts r ON r.job_id=j.job_id
                WHERE j.job_id=?
                """,
                (job["job_id"],),
            ).fetchone()

        self.client._harvest_account_429_generations["acct1"] = 10
        self.client._harvest_account_429_strikes["acct1"] = 3
        newer = {}

        def concurrent_429(*args, **kwargs):
            newer["until"], _ = self.client._record_harvest_rate_limit("acct1")
            raise WorkItemSubmitEvidenceError(
                "OUTCOME_UNKNOWN",
                "incomplete assistant reply",
                True,
                status=200,
            )

        with (
            patch.object(self.client._cli, "ChatGPTAPI"),
            patch.object(
                self.client._cli, "load_prompt_text",
                return_value="test prompt",
            ),
            patch.object(
                self.client._cli, "reconcile_session_create",
                side_effect=concurrent_429,
            ),
            self.assertLogs(
                "src.session_ops.chatgpt_direct_client", level="WARNING"
            ),
        ):
            with self.assertRaises(SessionOpsError) as raised:
                self.client._reconcile_session_create(
                    row, conversation_id=None, account_lock_held=True
                )

        self.assertEqual(raised.exception.status, 200)
        with self.client._connect() as conn:
            saved = conn.execute(
                """
                SELECT cooldown_until FROM chatgpt_account_cooldowns
                WHERE account='acct1'
                """
            ).fetchone()
        self.assertIsNotNone(saved["cooldown_until"])
        saved_epoch = datetime.fromisoformat(
            saved["cooldown_until"].replace("Z", "+00:00")
        ).timestamp()
        self.assertGreaterEqual(saved_epoch, newer["until"] - 1.0)

    # Round 2 regression 1: SQLite cooldown is authoritative after restart.
    def test_restart_without_memory_cooldown_clears_sqlite_and_checks_generation(self):
        future = self.client._format_harvest_after(time.time() + 3600)
        with self.client._connect() as conn:
            conn.execute(
                """
                INSERT INTO chatgpt_account_cooldowns(account,cooldown_until,updated_at)
                VALUES('acct1',?,?)
                ON CONFLICT(account) DO UPDATE SET
                    cooldown_until=excluded.cooldown_until,
                    updated_at=excluded.updated_at
                """,
                (future, "2099-01-01T00:00:00Z"),
            )
            conn.commit()

        self.assertNotIn("acct1", self.client._harvest_account_cooldowns)
        self.assertTrue(
            self.client._clear_harvest_rate_limit_strikes(
                "acct1", expected_generation=0
            )
        )
        with self.client._connect() as conn:
            cleared = conn.execute(
                """
                SELECT cooldown_until FROM chatgpt_account_cooldowns
                WHERE account='acct1'
                """
            ).fetchone()
        self.assertIsNone(cleared["cooldown_until"])
        self.assertEqual(self.client._get_harvest_cooldown_until("acct1"), 0.0)

        # A stale generation must not clear a subsequently persisted cooldown.
        future_again = self.client._format_harvest_after(time.time() + 3600)
        with self.client._connect() as conn:
            conn.execute(
                """
                UPDATE chatgpt_account_cooldowns SET cooldown_until=?
                WHERE account='acct1'
                """,
                (future_again,),
            )
            conn.commit()

        self.client._harvest_account_429_generations["acct1"] = 2
        self.assertFalse(
            self.client._clear_harvest_rate_limit_strikes(
                "acct1", expected_generation=1
            )
        )
        with self.client._connect() as conn:
            unchanged = conn.execute(
                """
                SELECT cooldown_until FROM chatgpt_account_cooldowns
                WHERE account='acct1'
                """
            ).fetchone()
        self.assertEqual(unchanged["cooldown_until"], future_again)

    # Round 2 regression 2: the front-door worker must not publish false success.
    def test_execute_job_defers_nonlease_scan_pending_instead_of_succeeding(self):
        self.client.enable_async_harvest = True
        conv_id = str(uuid.uuid4())
        user_message_id = str(uuid.uuid4())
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
                idempotency_key="nonlease-scan-" + uuid.uuid4().hex,
            )
        job_id = admitted["job_id"]

        def create_chat(_prompt_path, **kwargs):
            context = kwargs["work_item_context"]
            context["before_post"]("acct1", user_message_id)
            context["on_submitted"](
                "acct1", user_message_id, 200, {}
            )
            kwargs["result_out"].update(
                {
                    "conversation_id": conv_id,
                    "account": "acct1",
                    "terminal_cause": "SUCCESS",
                    "outcomes": {},
                }
            )
            return 0

        scan_state = {
            "candidates": [str(uuid.uuid4()), str(uuid.uuid4())],
            "cursor": 1,
            "matches": [],
            "captured_at": time.time(),
        }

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
                self.client._cli, "load_prompt_text",
                return_value="durable prompt",
            ),
            patch.object(
                self.client._cli, "ChatGPTAPI",
                return_value=object(),
            ),
            patch.object(
                self.client._cli, "reconcile_session_create",
                return_value={
                    "_scan_pending": True,
                    "account": "acct1",
                    "scan_state": scan_state,
                },
            ),
        ):
            self.client._execute_job(job_id)

        with self.client._connect() as conn:
            saved_job = conn.execute(
                """
                SELECT status,phase FROM chatgpt_jobs WHERE job_id=?
                """,
                (job_id,),
            ).fetchone()
            saved_rec = conn.execute(
                """
                SELECT state,scan_state_json
                FROM chatgpt_job_reconciliations WHERE job_id=?
                """,
                (job_id,),
            ).fetchone()

        self.assertEqual(saved_job["status"], "running")
        self.assertEqual(saved_job["phase"], "RECONCILE_PENDING")
        self.assertNotEqual(saved_job["status"], "succeeded")
        self.assertIsNotNone(saved_rec)
        self.assertEqual(saved_rec["state"], "pending")
        self.assertEqual(json.loads(saved_rec["scan_state_json"]), scan_state)

    # Round 2 regression 3: exhausted snapshots must refresh list_conversations.
    def test_exhausted_scan_refreshes_conversation_list_and_finds_new_candidate(self):
        from scripts import chatgpt_send as sender

        user_id = str(uuid.uuid4())
        c1, c2, c3 = (str(uuid.uuid4()) for _ in range(3))
        assistant_id = str(uuid.uuid4())
        submitted_at = (
            datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        )
        listed = [
            [{"id": c1, "updated": submitted_at},
             {"id": c2, "updated": submitted_at}],
            [{"id": c1, "updated": submitted_at},
             {"id": c2, "updated": submitted_at},
             {"id": c3, "updated": submitted_at}],
        ]

        class FakeAPI:
            account = "acct1"
            is_anon = False
            last_failure_retry_after = None
            last_headers = {}
            _require_secure_reply_archive = False

            def __init__(self):
                self.list_calls = 0
                self.last_user_message_id = None

            def list_conversations(self, **kwargs):
                index = min(self.list_calls, len(listed) - 1)
                self.list_calls += 1
                return listed[index], 200, None

            def req(self, method, url, **kwargs):
                candidate = url.rsplit("/", 1)[-1]
                mapping = {"mapping": {}}
                if candidate == c3:
                    mapping["mapping"] = {
                        "user-node": {
                            "message": {
                                "id": user_id,
                                "author": {"role": "user"},
                                "content": {
                                    "content_type": "text",
                                    "parts": ["durable prompt"],
                                },
                            }
                        },
                        "assistant-node": {
                            "message": {
                                "id": assistant_id,
                                "author": {"role": "assistant"},
                                "content": {
                                    "content_type": "text",
                                    "parts": ["assistant reply"],
                                },
                                "status": "finished_successfully",
                                "end_turn": True,
                                "recipient": "all",
                            }
                        },
                    }
                return 200, json.dumps(mapping)

            def harvest_mapping_checked(self, _body):
                return "assistant reply", True

            def save_reply(self, *_args, **_kwargs):
                return "/tmp/fake-reply-archive"

        api = FakeAPI()
        digest = {
            "chars": len("assistant reply"),
            "sha256": __import__("hashlib").sha256(
                b"assistant reply"
            ).hexdigest(),
        }
        initial = sender.reconcile_session_create
        with (
            patch.object(sender, "reply_digest", return_value=digest),
            patch.object(
                sender, "_verify_work_item_mapping",
                return_value=assistant_id,
            ),
            patch.object(
                sender, "_read_work_item_reply_archive",
                return_value={
                    "archive_path": "/tmp/fake-reply-archive",
                    "archive_sha256": "a" * 64,
                    "archive_size": 1,
                },
            ),
        ):
            first = initial(
                api, "prompt.txt", "durable prompt", user_id, submitted_at,
                max_probe_candidates=1,
            )
            self.assertTrue(first["_scan_pending"])
            state = first["scan_state"]
            self.assertEqual(state["cursor"], 1)

            with self.assertRaises(sender.WorkItemSubmitEvidenceError) as raised:
                initial(
                    api, "prompt.txt", "durable prompt", user_id, submitted_at,
                    max_probe_candidates=1, scan_state=state,
                )
            self.assertEqual(raised.exception.status, 200)
            self.assertEqual(api.list_calls, 1)

            # Exercise the durable reschedule boundary: HTTP 200 non-convergence
            # must discard the exhausted snapshot before the next attempt.
            job, rec = self.enqueue_row()
            lease = self.make_lease()
            try:
                with self.client._connect() as conn:
                    conn.execute(
                        """
                        UPDATE chatgpt_job_reconciliations
                        SET state='leased',lease_holder=?,lease_fencing_token=?,
                            scan_state_json=?
                        WHERE job_id=?
                        """,
                        (
                            lease.holder, lease.fencing_token,
                            json.dumps(state), job["job_id"],
                        ),
                    )
                    conn.commit()
                    durable_row = dict(
                        conn.execute(
                            "SELECT * FROM chatgpt_job_reconciliations WHERE job_id=?",
                            (job["job_id"],),
                        ).fetchone()
                    )

                self.client._reschedule_reconciliation(
                    lease, durable_row, "HTTP 200: no unique match",
                    attempts=1, error_status=200,
                )
                with self.client._connect() as conn:
                    cleared = conn.execute(
                        """
                        SELECT scan_state_json,state
                        FROM chatgpt_job_reconciliations WHERE job_id=?
                        """,
                        (job["job_id"],),
                    ).fetchone()
                self.assertIsNone(cleared["scan_state_json"])
                self.assertEqual(cleared["state"], "pending")
            finally:
                lease.release()

            # The third pass has no old scan_state; it must relist and see c3.
            result = initial(
                api, "prompt.txt", "durable prompt", user_id, submitted_at,
            )
        self.assertEqual(api.list_calls, 2)
        self.assertEqual(result["conversation_id"], c3)

    # Round 2 regression 4a: scan-pending consumes one probe attempt.
    def test_scan_pending_increments_probe_attempts_before_rescheduling(self):
        job, rec = self.enqueue_row(attempts=0)
        lease = self.make_lease()
        scan_state = {
            "candidates": [str(uuid.uuid4()), str(uuid.uuid4())],
            "cursor": 1,
            "matches": [],
            "captured_at": time.time(),
        }
        try:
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
            rec.update(
                {
                    "operation": "session.create",
                    "lease_holder": lease.holder,
                    "lease_fencing_token": lease.fencing_token,
                    "probe_attempts": 0,
                }
            )
            with patch.object(
                self.client, "_reconcile_session_create",
                return_value={
                    "_scan_pending": True,
                    "account": "acct1",
                    "scan_state": scan_state,
                },
            ):
                self.client._process_reconciliation_claim(lease, rec)

            with self.client._connect() as conn:
                saved = conn.execute(
                    """
                    SELECT state,probe_attempts,scan_state_json
                    FROM chatgpt_job_reconciliations WHERE job_id=?
                    """,
                    (job["job_id"],),
                ).fetchone()
            self.assertEqual(saved["state"], "pending")
            self.assertEqual(saved["probe_attempts"], 1)
            self.assertEqual(json.loads(saved["scan_state_json"]), scan_state)
        finally:
            lease.release()

    # Round 2 regression 4b: expired scan is terminal and clears its snapshot.
    def test_expired_scan_pending_becomes_outcome_unknown_and_clears_snapshot(self):
        job, rec = self.enqueue_row(attempts=0)
        lease = self.make_lease()
        old_submitted_at = "2000-01-01T00:00:00Z"
        scan_state = {
            "candidates": [str(uuid.uuid4()), str(uuid.uuid4())],
            "cursor": 1,
            "matches": [],
            "captured_at": time.time(),
        }
        try:
            with self.client._connect() as conn:
                conn.execute(
                    """
                    UPDATE chatgpt_jobs SET submitted_at=? WHERE job_id=?
                    """,
                    (old_submitted_at, job["job_id"]),
                )
                conn.execute(
                    """
                    UPDATE chatgpt_job_reconciliations
                    SET submitted_at=?,state='leased',lease_holder=?,
                        lease_fencing_token=?,scan_state_json=?
                    WHERE job_id=?
                    """,
                    (
                        old_submitted_at, lease.holder, lease.fencing_token,
                        json.dumps(scan_state), job["job_id"],
                    ),
                )
                conn.commit()
                row = dict(
                    conn.execute(
                        "SELECT * FROM chatgpt_job_reconciliations WHERE job_id=?",
                        (job["job_id"],),
                    ).fetchone()
                )
            row["operation"] = "session.create"

            with (
                patch.object(
                    self.client, "_reconcile_session_create",
                    return_value={
                        "_scan_pending": True,
                        "account": "acct1",
                        "scan_state": scan_state,
                    },
                ),
                patch(
                    "src.session_ops.direct_client_pkg.reconciliation_engine.reconcile_max_age_seconds",
                    return_value=1.0,
                ),
            ):
                self.client._process_reconciliation_claim(lease, row)

            with self.client._connect() as conn:
                saved_job = conn.execute(
                    "SELECT status,outcome_unknown FROM chatgpt_jobs WHERE job_id=?",
                    (job["job_id"],),
                ).fetchone()
                saved_rec = conn.execute(
                    """
                    SELECT state,scan_state_json
                    FROM chatgpt_job_reconciliations WHERE job_id=?
                    """,
                    (job["job_id"],),
                ).fetchone()

            self.assertEqual(saved_job["status"], "failed")
            self.assertEqual(saved_job["outcome_unknown"], 1)
            self.assertEqual(saved_rec["state"], "outcome_unknown")
            self.assertIsNone(saved_rec["scan_state_json"])
        finally:
            lease.release()

    def test_cleanup_orphaned_reconciliations_clears_scan_state(self):
        succeeded_job, _ = self.enqueue_row()
        failed_job, _ = self.enqueue_row()
        scan_state_json = json.dumps({
            "candidates": [str(uuid.uuid4())],
            "cursor": 0,
            "matches": [],
            "captured_at": time.time(),
        })

        with self.client._connect() as conn:
            conn.execute(
                "UPDATE chatgpt_jobs SET status='succeeded',phase='completed' "
                "WHERE job_id=?",
                (succeeded_job["job_id"],),
            )
            conn.execute(
                "UPDATE chatgpt_job_reconciliations "
                "SET state='pending',scan_state_json=? WHERE job_id=?",
                (scan_state_json, succeeded_job["job_id"]),
            )
            conn.execute(
                "UPDATE chatgpt_jobs SET status='failed',phase='completed',"
                "outcome_unknown=1 WHERE job_id=?",
                (failed_job["job_id"],),
            )
            conn.execute(
                "UPDATE chatgpt_job_reconciliations "
                "SET state='leased',lease_holder='stale',"
                "lease_fencing_token=1,scan_state_json=? WHERE job_id=?",
                (scan_state_json, failed_job["job_id"]),
            )
            conn.commit()

        self.assertEqual(
            self.client._cleanup_orphaned_reconciliations(), 2
        )
        with self.client._connect() as conn:
            rows = {
                row["job_id"]: row
                for row in conn.execute(
                    "SELECT job_id,state,scan_state_json "
                    "FROM chatgpt_job_reconciliations "
                    "WHERE job_id IN (?,?)",
                    (succeeded_job["job_id"], failed_job["job_id"]),
                ).fetchall()
            }
        self.assertEqual(rows[succeeded_job["job_id"]]["state"], "completed")
        self.assertEqual(rows[failed_job["job_id"]]["state"], "outcome_unknown")
        self.assertIsNone(rows[succeeded_job["job_id"]]["scan_state_json"])
        self.assertIsNone(rows[failed_job["job_id"]]["scan_state_json"])

    def test_ttl_refresh_preserves_checked_ids_and_matches_without_reprobing(self):
        from scripts import chatgpt_send as sender

        user_id = str(uuid.uuid4())
        c0, c1, c2, c3 = (str(uuid.uuid4()) for _ in range(4))
        prior_id = str(uuid.uuid4())
        submitted_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        prior_match = {"id": prior_id, "reply": "previous reply"}

        class FakeAPI:
            account = "acct1"
            is_anon = False
            last_failure_retry_after = None
            last_headers = {}
            _require_secure_reply_archive = False

            def __init__(self):
                self.list_calls = 0
                self.probed = []
                self.last_user_message_id = None

            def list_conversations(self, **kwargs):
                self.list_calls += 1
                return [{"id": cid} for cid in (c0, c1, c2, c3)], 200, None

            def req(self, method, url, **kwargs):
                candidate = url.rsplit("/", 1)[-1]
                self.probed.append(candidate)
                return 200, json.dumps({"mapping": {}})

            def harvest_mapping_checked(self, _body):
                return "assistant reply", True

            def save_reply(self, *_args, **_kwargs):
                return "/tmp/fake-reply-archive"

        api = FakeAPI()
        state = {
            "captured_at": time.time() - sender.SCAN_STATE_TTL_SECONDS - 10,
            "candidates": [c1, c2],
            "cursor": 1,
            "checked_ids": [c0],
            "matches": [prior_match],
        }
        with (
            patch.object(sender, "reply_digest", return_value="digest"),
            patch.object(sender, "_verify_work_item_mapping", return_value=False),
            patch.object(sender, "_read_work_item_reply_archive", return_value=None),
        ):
            result = sender.reconcile_session_create(
                api, "prompt.txt", "durable prompt", user_id, submitted_at,
                max_probe_candidates=1, scan_state=state,
            )

        self.assertEqual(api.list_calls, 1)
        self.assertNotIn(c0, api.probed)
        self.assertNotIn(c1, api.probed)
        self.assertEqual(api.probed, [c2])
        self.assertTrue(result["_scan_pending"])
        refreshed = result["scan_state"]
        self.assertEqual(refreshed["candidates"], [c2, c3])
        self.assertEqual(refreshed["cursor"], 1)
        self.assertTrue({c0, c1, c2}.issubset(set(refreshed["checked_ids"])))
        self.assertIn(prior_match, refreshed["matches"])

    def test_scan_pending_honors_facade_max_attempts_and_max_age(self):
        cases = (
            (1, "2026-12-05T00:00:00Z", "attempts"),
            (0, "2000-01-01T00:00:00Z", "age"),
        )
        for attempts, submitted_at, limit in cases:
            with self.subTest(limit=limit):
                job, rec = self.enqueue_row(attempts=attempts)
                lease = self.make_lease()
                scan_state = {
                    "candidates": [str(uuid.uuid4()), str(uuid.uuid4())],
                    "cursor": 1,
                    "matches": [],
                    "captured_at": time.time(),
                }
                try:
                    with self.client._connect() as conn:
                        conn.execute(
                            "UPDATE chatgpt_jobs SET submitted_at=? WHERE job_id=?",
                            (submitted_at, job["job_id"]),
                        )
                        conn.execute(
                            "UPDATE chatgpt_job_reconciliations "
                            "SET submitted_at=?,state='leased',lease_holder=?,"
                            "lease_fencing_token=?,probe_attempts=?,scan_state_json=? "
                            "WHERE job_id=?",
                            (
                                submitted_at, lease.holder, lease.fencing_token,
                                attempts, json.dumps(scan_state), job["job_id"],
                            ),
                        )
                        conn.commit()
                        row = dict(conn.execute(
                            "SELECT * FROM chatgpt_job_reconciliations WHERE job_id=?",
                            (job["job_id"],),
                        ).fetchone())
                    row["operation"] = "session.create"
                    limit_patch = (
                        patch(
                            "src.session_ops.chatgpt_direct_client.reconcile_max_attempts",
                            return_value=2,
                        )
                        if limit == "attempts"
                        else patch(
                            "src.session_ops.chatgpt_direct_client.reconcile_max_age_seconds",
                            return_value=1.0,
                        )
                    )
                    with (
                        patch.object(
                            self.client, "_reconcile_session_create",
                            return_value={
                                "_scan_pending": True,
                                "account": "acct1",
                                "scan_state": scan_state,
                            },
                        ),
                        limit_patch,
                    ):
                        self.client._process_reconciliation_claim(lease, row)

                    with self.client._connect() as conn:
                        saved_job = conn.execute(
                            "SELECT status,outcome_unknown FROM chatgpt_jobs WHERE job_id=?",
                            (job["job_id"],),
                        ).fetchone()
                        saved_rec = conn.execute(
                            "SELECT state,scan_state_json FROM chatgpt_job_reconciliations WHERE job_id=?",
                            (job["job_id"],),
                        ).fetchone()
                    self.assertEqual(saved_job["status"], "failed")
                    self.assertEqual(saved_job["outcome_unknown"], 1)
                    self.assertEqual(saved_rec["state"], "outcome_unknown")
                    self.assertIsNone(saved_rec["scan_state_json"])
                finally:
                    lease.release()


if __name__ == "__main__":
    unittest.main()
