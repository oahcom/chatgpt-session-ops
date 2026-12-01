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
    account = "acct-submit-shared"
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
