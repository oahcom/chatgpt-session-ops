import sqlite3
from pathlib import Path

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


def test_exhaustion_configuration_defaults_and_invalid_values(monkeypatch):
    monkeypatch.delenv("SO_RECONCILE_MAX_ATTEMPTS", raising=False)
    monkeypatch.delenv("SO_RECONCILE_MAX_AGE_SECONDS", raising=False)
    assert max_attempts() == 140
    assert max_age_seconds() == 7200
    monkeypatch.setenv("SO_RECONCILE_MAX_ATTEMPTS", "0")
    monkeypatch.setenv("SO_RECONCILE_MAX_AGE_SECONDS", "-1")
    assert max_attempts() == 140
    assert max_age_seconds() == 7200
