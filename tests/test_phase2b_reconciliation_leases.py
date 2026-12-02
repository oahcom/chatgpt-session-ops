import sqlite3
import multiprocessing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import scripts.chatgpt_send as sender

from src.session_ops.reconciliation import (
    AccountReconcileLease,
    ensure_schema,
    max_age_seconds,
    max_attempts,
)


def _connect(path):
    conn = sqlite3.connect(path, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def _database(tmp_path):
    path = tmp_path / "jobs.sqlite3"
    conn = _connect(path)
    conn.execute("CREATE TABLE chatgpt_jobs(job_id TEXT PRIMARY KEY)")
    ensure_schema(conn)
    ensure_schema(conn)
    conn.commit()
    conn.close()
    return path


def _child_hold_lease(path, runtime, acquired, release):
    lease = AccountReconcileLease(lambda: _connect(path), runtime, "acct-cross-process")
    ok = lease.acquire()
    acquired.set()
    if ok:
        release.wait(30)


def test_phase2b_schema_is_idempotent_and_has_due_and_account_indexes(tmp_path):
    path = _database(tmp_path)
    conn = _connect(path)
    names = {row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    assert "idx_job_reconcile_due" in names
    assert "idx_job_reconcile_account" in names
    assert {row["name"] for row in conn.execute("PRAGMA table_info(chatgpt_job_reconciliations)")} >= {
        "job_id", "account_id", "user_message_id", "submitted_at", "http_status",
        "state", "next_probe_at", "probe_attempts", "lease_holder",
        "lease_fencing_token", "last_error", "updated_at",
    }
    conn.close()


def test_account_lease_fences_and_retains_monotonic_token_after_release(tmp_path):
    path = _database(tmp_path)
    runtime = tmp_path / "runtime"
    first = AccountReconcileLease(lambda: _connect(path), runtime, "acct7")
    assert first.acquire()
    assert first.fencing_token == 1
    assert first.valid()
    competing = AccountReconcileLease(lambda: _connect(path), runtime, "acct7")
    assert competing.acquire() is False  # nonblocking flock: no DB lease/GET path
    first.release()
    second = AccountReconcileLease(lambda: _connect(path), runtime, "acct7")
    assert second.acquire()
    assert second.fencing_token == 2
    assert second.valid()
    second.release()
    conn = _connect(path)
    row = conn.execute("SELECT fencing_token,lease_holder FROM chatgpt_reconcile_leases WHERE account_id='acct7'").fetchone()
    assert row["fencing_token"] == 2
    conn.close()


def test_different_accounts_can_hold_leases_concurrently(tmp_path):
    path = _database(tmp_path)
    runtime = tmp_path / "runtime"
    a = AccountReconcileLease(lambda: _connect(path), runtime, "acct1")
    b = AccountReconcileLease(lambda: _connect(path), runtime, "acct2")
    assert a.acquire()
    assert b.acquire()
    assert a.fencing_token == b.fencing_token == 1
    b.release()
    a.release()


def test_cross_process_flock_contention_and_crash_expiry_recovery(tmp_path):
    path = _database(tmp_path)
    runtime = tmp_path / "runtime"
    ctx = multiprocessing.get_context("fork")
    acquired = ctx.Event()
    release = ctx.Event()
    child = ctx.Process(target=_child_hold_lease, args=(str(path), str(runtime), acquired, release))
    child.start()
    assert acquired.wait(5)
    blocked = AccountReconcileLease(lambda: _connect(path), runtime, "acct-cross-process")
    assert blocked.acquire() is False
    child.terminate()
    child.join(5)
    assert not child.is_alive()
    conn = _connect(path)
    conn.execute("UPDATE chatgpt_reconcile_leases SET expires_at='2000-01-01T00:00:00Z' WHERE account_id=?", ("acct-cross-process",))
    conn.commit()
    conn.close()
    recovered = AccountReconcileLease(lambda: _connect(path), runtime, "acct-cross-process")
    assert recovered.acquire()
    assert recovered.fencing_token == 2
    recovered.release()


def test_lease_renewal_extends_expiry_without_changing_fencing_token(tmp_path):
    path = _database(tmp_path)
    clock = [datetime(2026, 12, 1, tzinfo=timezone.utc)]
    now_fn = lambda: clock[0].isoformat(timespec="seconds").replace("+00:00", "Z")
    lease = AccountReconcileLease(lambda: _connect(path), tmp_path / "runtime", "acct-renew", now_fn=now_fn)
    assert lease.acquire()
    token = lease.fencing_token
    clock[0] += timedelta(seconds=20)
    assert lease.renew()
    clock[0] += timedelta(seconds=89)
    assert lease.valid()
    assert lease.fencing_token == token
    clock[0] += timedelta(seconds=2)
    assert not lease.valid()
    lease.release()


def test_reconciler_flock_contends_with_existing_submit_lock_before_db_lease(tmp_path):
    path = _database(tmp_path)
    runtime = tmp_path / "runtime"
    rotation = runtime / "account-rotation.json"
    account = "acct1"
    with mock.patch.object(sender, "ROTATION_FILE", str(rotation)):
        lease = AccountReconcileLease(
            lambda: _connect(path), runtime, account,
            lock_path=sender.account_submit_lock_path(account) + ".lock.flock",
        )
        with sender.account_submit_lock(account):
            assert lease.acquire() is False
            conn = _connect(path)
            assert conn.execute(
                "SELECT 1 FROM chatgpt_reconcile_leases WHERE account_id=?", (account,)
            ).fetchone() is None
            conn.close()
        assert lease.acquire() is True
        lease.release()


def test_exhaustion_configuration_defaults_and_invalid_values(monkeypatch):
    monkeypatch.delenv("SO_RECONCILE_MAX_ATTEMPTS", raising=False)
    monkeypatch.delenv("SO_RECONCILE_MAX_AGE_SECONDS", raising=False)
    assert max_attempts() == 140
    assert max_age_seconds() == 7200
    monkeypatch.setenv("SO_RECONCILE_MAX_ATTEMPTS", "0")
    monkeypatch.setenv("SO_RECONCILE_MAX_AGE_SECONDS", "-1")
    assert max_attempts() == 140
    assert max_age_seconds() == 7200


# Exercise the real SQLite job/receipt/reconciliation state machine, not only
# the lease primitive. ClientTestCase supplies a private DB and fake account.
import hashlib
import uuid
from unittest.mock import patch

from tests.test_so_mcp_p2_speed import ClientTestCase
from src.session_ops.chatgpt_direct_client import SessionOpsError


class TestPhase2BAtomicTerminalization(ClientTestCase):
    def setUp(self):
        super().setUp()
        self.client = self.make_client(enable_async_harvest=False)

    def accepted_create(self, *, finalized=False):
        with patch.object(self.client._executor, "submit"), patch.object(self.client, "_validate_create_account", return_value=("acct1",)):
            admitted = self.client.enqueue(
                principal_id="principal-phase2b", tenant_id="tenant-phase2b",
                operation="session.create", arguments={"account": "acct1", "prompt": "durable prompt"},
                idempotency_key="phase2b-atomic-" + uuid.uuid4().hex,
            )
        job_id = admitted["job_id"]
        with self.client._connect() as conn:
            job = conn.execute("SELECT * FROM chatgpt_jobs WHERE job_id=?", (job_id,)).fetchone()
            attempt_id = job["active_attempt_id"]
            receipt = conn.execute("SELECT * FROM chatgpt_session_create_receipts WHERE job_id=?", (job_id,)).fetchone()
            user_message_id = str(uuid.uuid4())
            submitted_at = "2026-12-01T12:00:00Z"
            conn.execute("UPDATE chatgpt_jobs SET status='running',phase='RECONCILE_PENDING',resolved_account='acct1' WHERE job_id=?", (job_id,))
            conn.execute(
                "UPDATE chatgpt_session_create_receipts SET state='POST_STARTED',account='acct1',user_message_id=? WHERE job_id=? AND attempt_id=?",
                (user_message_id, job_id, attempt_id),
            )
            conn.execute(
                "UPDATE chatgpt_session_create_receipts SET state='SUBMITTED',submitted_at=?,http_status=200 WHERE job_id=? AND attempt_id=?",
                (submitted_at, job_id, attempt_id),
            )
            conn.execute(
                "INSERT INTO chatgpt_job_reconciliations(job_id,account_id,user_message_id,submitted_at,http_status,state,next_probe_at,updated_at) VALUES(?,?,?,?,200,'pending',?,?)",
                (job_id, "acct1", user_message_id, submitted_at, submitted_at, submitted_at),
            )
            if finalized:
                archive = self.runtime / (uuid.uuid4().hex + ".json")
                archive.write_text('{"conversation_id":"00000000-0000-4000-8000-000000000099"}', encoding="utf-8")
                raw = archive.read_bytes()
                conn.execute(
                    "UPDATE chatgpt_session_create_receipts SET state='FINALIZED',conversation_id=?,archive_path=?,archive_sha256=?,archive_size=? WHERE job_id=? AND attempt_id=?",
                    ("00000000-0000-4000-8000-000000000099", str(archive), hashlib.sha256(raw).hexdigest(), len(raw), job_id, attempt_id),
                )
            conn.commit()
            job = dict(conn.execute("SELECT * FROM chatgpt_jobs WHERE job_id=?", (job_id,)).fetchone())
        lease = AccountReconcileLease(self.client._connect, self.runtime, "acct1")
        assert lease.acquire()
        with self.client._connect() as conn:
            conn.execute("UPDATE chatgpt_job_reconciliations SET state='leased',lease_holder=?,lease_fencing_token=? WHERE job_id=?",
                         (lease.holder, lease.fencing_token, job_id))
            conn.commit()
        return job, attempt_id, lease

    def test_session_create_success_atomically_finalizes_receipt_job_and_reconciliation(self):
        job, _attempt, lease = self.accepted_create()
        archive = self.runtime / "verified-archive.json"
        archive.write_text('{"verified":true}', encoding="utf-8")
        raw = archive.read_bytes()
        result = {
            "account": "acct1", "conversation_id": "00000000-0000-4000-8000-000000000099",
            "archive_path": str(archive), "archive_sha256": hashlib.sha256(raw).hexdigest(),
            "archive_size": len(raw), "response_chars": 16,
        }
        with patch.object(self.client._cli, "ChatGPTAPI"), patch.object(self.client._cli, "load_prompt_text", return_value="durable prompt"), patch.object(self.client._cli, "reconcile_session_create", return_value=result) as get:
            saved = self.client._reconcile_session_create(
                job, lease_guard=lambda: self.client._reconciliation_claim_valid(lease, job["job_id"]),
                reconcile_lease=lease, account_lock_held=True,
            )
        self.assertTrue(saved["_terminalized"])
        get.assert_called_once()
        with self.client._connect() as conn:
            state = conn.execute("SELECT j.status,j.conversation_id,r.state receipt_state,q.state reconcile_state,q.lease_holder FROM chatgpt_jobs j JOIN chatgpt_session_create_receipts r ON r.job_id=j.job_id JOIN chatgpt_job_reconciliations q ON q.job_id=j.job_id WHERE j.job_id=?", (job["job_id"],)).fetchone()
        self.assertEqual(tuple(state), ("succeeded", result["conversation_id"], "FINALIZED", "completed", None))
        lease.release()

    def test_finalized_receipt_crash_recovery_verifies_archive_without_get_or_post(self):
        job, _attempt, lease = self.accepted_create(finalized=True)
        with patch.object(self.client._cli, "reconcile_session_create") as get:
            saved = self.client._reconcile_session_create(
                job, lease_guard=lambda: self.client._reconciliation_claim_valid(lease, job["job_id"]),
                reconcile_lease=lease, account_lock_held=True,
            )
        get.assert_not_called()
        self.assertTrue(saved["_terminalized"])
        with self.client._connect() as conn:
            job_state, reconcile_state = conn.execute("SELECT j.status,q.state FROM chatgpt_jobs j JOIN chatgpt_job_reconciliations q ON q.job_id=j.job_id WHERE j.job_id=?", (job["job_id"],)).fetchone()
        self.assertEqual((job_state, reconcile_state), ("succeeded", "completed"))
        lease.release()

    def test_unknown_job_failure_and_reconciliation_transition_share_one_fenced_commit(self):
        job, _attempt, lease = self.accepted_create()
        self.client._record_job_failure_with_busy_retry(
            job["job_id"], "OUTCOME_UNKNOWN", unknown=True,
            pre_commit_guard=lambda: self.client._reconciliation_claim_valid(lease, job["job_id"]),
            reconciliation_lease=lease, reconciliation_attempts=140, reconciliation_error="InjectedPermanent404",
        )
        with self.client._connect() as conn:
            saved = conn.execute("SELECT j.status,j.outcome_unknown,json_extract(j.error_json,'$.code'),q.state,q.lease_holder,q.lease_fencing_token,q.probe_attempts FROM chatgpt_jobs j JOIN chatgpt_job_reconciliations q ON q.job_id=j.job_id WHERE j.job_id=?", (job["job_id"],)).fetchone()
        self.assertEqual(tuple(saved), ("failed", 1, "OUTCOME_UNKNOWN", "outcome_unknown", None, None, 140))
        lease.release()

    def test_stale_fencing_token_cannot_terminalize_job_or_reconciliation(self):
        job, _attempt, lease = self.accepted_create()
        with self.client._connect() as conn:
            conn.execute("UPDATE chatgpt_reconcile_leases SET fencing_token=fencing_token+1 WHERE account_id='acct1'")
            conn.commit()
        with self.assertRaises(SessionOpsError):
            self.client._record_job_failure_with_busy_retry(
                job["job_id"], "OUTCOME_UNKNOWN", unknown=True,
                reconciliation_lease=lease, reconciliation_attempts=1,
            )
        with self.client._connect() as conn:
            saved = conn.execute("SELECT j.status,q.state FROM chatgpt_jobs j JOIN chatgpt_job_reconciliations q ON q.job_id=j.job_id WHERE j.job_id=?", (job["job_id"],)).fetchone()
        self.assertEqual(tuple(saved), ("running", "leased"))
        lease.release()

    def test_429_clamps_pending_reconciliation_probe(self):
        job, _, lease = self.accepted_create()
        try:
            old_probe_at = "2020-01-01T00:00:00Z"
            with self.client._connect() as conn:
                conn.execute(
                    "UPDATE chatgpt_job_reconciliations "
                    "SET state='pending',next_probe_at=? WHERE job_id=?",
                    (old_probe_at, job["job_id"]),
                )
                conn.commit()

            with patch.object(self.client, "_jitter_fn", return_value=0.5):
                self.client._record_harvest_rate_limit("acct1", retry_after=120)

            with self.client._connect() as conn:
                row = conn.execute(
                    "SELECT state,next_probe_at FROM chatgpt_job_reconciliations "
                    "WHERE job_id=?",
                    (job["job_id"],),
                ).fetchone()

            self.assertEqual(row["state"], "pending")
            self.assertNotEqual(row["next_probe_at"], old_probe_at)

            from datetime import datetime

            old_epoch = datetime.fromisoformat(
                old_probe_at.replace("Z", "+00:00")
            ).timestamp()
            actual_epoch = datetime.fromisoformat(
                row["next_probe_at"].replace("Z", "+00:00")
            ).timestamp()
            self.assertGreater(actual_epoch, old_epoch)
        finally:
            lease.release()

    def test_harvest_pending_claim_reschedules_with_429_status(self):
        from unittest.mock import patch

        job, attempt_id, lease = self.accepted_create()
        row = self._claim_row(job["job_id"])

        # accepted_create() uses 2026-12-01T12:00:00Z; prevent wall-clock
        # age from turning this reschedule-specific test into exhaustion.
        with (
            patch("src.session_ops.chatgpt_direct_client.reconcile_max_attempts",
                  return_value=100),
            patch("src.session_ops.chatgpt_direct_client.reconcile_max_age_seconds",
                  return_value=10**9),
            patch.object(
                self.client, "_reconcile_session_create",
                return_value={"_harvest_pending": True},
            ),
            patch.object(
                self.client, "_reschedule_reconciliation",
                wraps=self.client._reschedule_reconciliation,
            ) as reschedule,
        ):
            self.client._process_reconciliation_claim(lease, row)

        assert reschedule.call_args.args[2] == "upstream cooldown"
        assert reschedule.call_args.kwargs["error_status"] == 429
        lease.release()

    def _claim_row(self, job_id):
        with self.client._connect() as conn:
            row = conn.execute(
                """
                SELECT r.*, j.operation
                FROM chatgpt_job_reconciliations r
                JOIN chatgpt_jobs j ON j.job_id=r.job_id
                WHERE r.job_id=?
                """,
                (job_id,),
            ).fetchone()
        assert row is not None
        return dict(row)

    def _assert_unknown_terminal(self, job_id):
        with self.client._connect() as conn:
            job = conn.execute(
                "SELECT status,outcome_unknown FROM chatgpt_jobs WHERE job_id=?",
                (job_id,),
            ).fetchone()
            reconciliation = conn.execute(
                "SELECT state,lease_holder FROM chatgpt_job_reconciliations "
                "WHERE job_id=?",
                (job_id,),
            ).fetchone()
        assert job["status"] == "failed"
        assert job["outcome_unknown"] == 1
        assert reconciliation["state"] == "outcome_unknown"
        assert reconciliation["lease_holder"] is None

    def test_harvest_pending_age_exhaustion_terminalizes_db(self):
        from unittest.mock import patch

        job, attempt_id, lease = self.accepted_create()
        row = self._claim_row(job["job_id"])
        with self.client._connect() as conn:
            conn.execute(
                "UPDATE chatgpt_job_reconciliations SET submitted_at=? WHERE job_id=?",
                ("2000-01-01T00:00:00Z", job["job_id"]),
            )
        row = self._claim_row(job["job_id"])

        with (
            patch("src.session_ops.chatgpt_direct_client.reconcile_max_attempts",
                  return_value=100),
            patch("src.session_ops.chatgpt_direct_client.reconcile_max_age_seconds",
                  return_value=1),
            patch.object(self.client, "_reconcile_session_create",
                         return_value={"_harvest_pending": True}),
        ):
            self.client._process_reconciliation_claim(lease, row)

        self._assert_unknown_terminal(job["job_id"])
        lease.release()

    def test_harvest_pending_attempt_limit_terminalizes_db(self):
        from unittest.mock import patch

        job, attempt_id, lease = self.accepted_create()
        with self.client._connect() as conn:
            conn.execute(
                "UPDATE chatgpt_job_reconciliations "
                "SET probe_attempts=2,submitted_at=? WHERE job_id=?",
                ("2026-12-02T00:00:00Z", job["job_id"]),
            )
        row = self._claim_row(job["job_id"])

        with (
            patch("src.session_ops.chatgpt_direct_client.reconcile_max_attempts",
                  return_value=3),
            patch("src.session_ops.chatgpt_direct_client.reconcile_max_age_seconds",
                  return_value=10**9),
            patch.object(self.client, "_reconcile_session_create",
                         return_value={"_harvest_pending": True}),
        ):
            self.client._process_reconciliation_claim(lease, row)

        self._assert_unknown_terminal(job["job_id"])
        lease.release()

    def test_harvest_pending_not_exhausted_reschedules_and_persists_attempt(self):
        from unittest.mock import patch

        job, attempt_id, lease = self.accepted_create()
        row = self._claim_row(job["job_id"])

        with (
            patch("src.session_ops.chatgpt_direct_client.reconcile_max_attempts",
                  return_value=10),
            patch("src.session_ops.chatgpt_direct_client.reconcile_max_age_seconds",
                  return_value=10**9),
            patch.object(
                self.client, "_reconcile_session_create",
                return_value={"_harvest_pending": True},
            ),
            patch.object(
                self.client, "_reschedule_reconciliation",
                wraps=self.client._reschedule_reconciliation,
            ) as reschedule,
        ):
            self.client._process_reconciliation_claim(lease, row)

        reschedule.assert_called_once()
        assert reschedule.call_args.args[2] == "upstream cooldown"
        assert reschedule.call_args.kwargs["error_status"] == 429
        assert reschedule.call_args.kwargs["attempts"] == 1

        with self.client._connect() as conn:
            saved = conn.execute(
                "SELECT state,probe_attempts FROM chatgpt_job_reconciliations "
                "WHERE job_id=?",
                (job["job_id"],),
            ).fetchone()
        assert saved["state"] == "pending"
        assert saved["probe_attempts"] == 1
        lease.release()

    def test_harvest_pending_invalid_lease_does_not_terminalize(self):
        from unittest.mock import patch

        job, attempt_id, lease = self.accepted_create()
        row = self._claim_row(job["job_id"])

        with (
            patch("src.session_ops.chatgpt_direct_client.reconcile_max_attempts",
                  return_value=1),
            patch("src.session_ops.chatgpt_direct_client.reconcile_max_age_seconds",
                  return_value=1),
            patch.object(
                self.client, "_reconciliation_claim_valid",
                side_effect=[True, False],
            ),
            patch.object(
                self.client, "_reconcile_session_create",
                return_value={"_harvest_pending": True},
            ),
            patch.object(
                self.client, "_record_job_failure_with_busy_retry",
            ) as terminalize,
        ):
            self.client._process_reconciliation_claim(lease, row)

        terminalize.assert_not_called()
        with self.client._connect() as conn:
            saved = conn.execute(
                "SELECT status,outcome_unknown FROM chatgpt_jobs WHERE job_id=?",
                (job["job_id"],),
            ).fetchone()
        assert saved["status"] == "running"
        assert saved["outcome_unknown"] == 0
        lease.release()
