from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import threading
from unittest.mock import patch

import pytest

import src.session_ops.chatgpt_direct_client as direct_client_module
from src.session_ops.chatgpt_direct_client import (
    _ACTIVE_DIRECT_CLIENTS,
    ChatGPTDirectClient,
    SessionOpsError,
)


@pytest.fixture(autouse=True)
def _stop_direct_clients_after_each_test():
    yield
    for client in list(_ACTIVE_DIRECT_CLIENTS):
        if hasattr(getattr(client, "_executor", None), "shutdown"):
            client.stop()
        else:
            client._closed = True
            client._release_process_lock()
            client._release_process_cli_owner()
            _ACTIVE_DIRECT_CLIENTS.discard(client)


def make_client(tmp_path):
    tmp_path.mkdir(parents=True, exist_ok=True)
    os.chmod(tmp_path, 0o700)
    accounts = tmp_path / "accounts"
    for account in ("acct1", "acct2", "acct4"):
        root = accounts / account
        root.mkdir(parents=True)
        (root / "cookies.json").write_text(
            json.dumps([{"name": "session", "value": "test-cookie", "domain": ".chatgpt.com"}]),
            encoding="utf-8",
        )
        (root / "access_token.txt").write_text("test-token", encoding="utf-8")
    client = ChatGPTDirectClient(
        tmp_path / "mcp.sqlite3",
        repository_root=Path(__file__).resolve().parents[1],
        accounts_dir=accounts,
        runtime_dir=tmp_path / "runtime",
    )
    with client._connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO chatgpt_account_health VALUES(?,?,?,?)",
            ("acct4", "operator_disabled", "disabled in test", "2026-01-01T00:00:00Z"),
        )
    return client


def test_process_lock_cleanup_does_not_hide_non_oserror_after_oserror(monkeypatch):
    class BrokenLock:
        closed = False
        did_close = False

        def fileno(self):
            return 123

        def close(self):
            self.did_close = True
            raise ValueError("invalid close state")

    monkeypatch.setattr(
        direct_client_module.fcntl, "flock",
        lambda *_args: (_ for _ in ()).throw(OSError("unlock failed")),
    )
    lock_file = BrokenLock()
    with pytest.raises(ValueError, match="invalid close state"):
        direct_client_module._release_process_lock_files((lock_file,), suppress_errors=True)
    assert lock_file.did_close is True


def test_session_create_not_submitted_same_key_retry_appends_attempt_and_receipt(tmp_path):
    client = make_client(tmp_path)
    args = {"account": "acct1", "prompt": "safe retry"}
    with patch.object(client._executor, "submit") as submit:
        first = client.enqueue(principal_id="p1", tenant_id="t1", operation="session.create", arguments=args, idempotency_key="same-key-not-submitted-retry")
        submit.reset_mock()
        with client._connect() as conn:
            old = conn.execute("SELECT attempt_id FROM chatgpt_session_create_receipts WHERE job_id=?", (first["job_id"],)).fetchone()["attempt_id"]
            conn.execute("UPDATE chatgpt_jobs SET status='failed',error_json=?,outcome_unknown=0 WHERE job_id=?", (json.dumps({"code": "NOT_SUBMITTED", "retryable": True}), first["job_id"]))
            conn.execute("UPDATE chatgpt_session_create_receipts SET state='NOT_SUBMITTED' WHERE attempt_id=?", (old,))
        committed_before_dispatch = []
        def observe_committed_retry(*_args):
            with client._connect() as observer:
                committed = observer.execute(
                    "SELECT active_attempt_id FROM chatgpt_jobs WHERE job_id=?", (first["job_id"],)
                ).fetchone()[0]
                assert committed != old
                assert observer.execute(
                    "SELECT state FROM chatgpt_session_create_receipts WHERE attempt_id=?", (committed,)
                ).fetchone()[0] == "PREPARED"
                committed_before_dispatch.append(committed)
        submit.side_effect = observe_committed_retry
        retry = client.enqueue(principal_id="p1", tenant_id="t1", operation="session.create", arguments=args, idempotency_key="same-key-not-submitted-retry")
    assert retry["job_id"] == first["job_id"] and retry["status"] == "queued"
    submit.assert_called_once()
    assert len(committed_before_dispatch) == 1
    with client._connect() as conn:
        rows = conn.execute("SELECT attempt_id,state FROM chatgpt_session_create_receipts WHERE job_id=? ORDER BY created_at,attempt_id", (first["job_id"],)).fetchall()
        job = conn.execute("SELECT active_attempt_id,prompt_path FROM chatgpt_jobs WHERE job_id=?", (first["job_id"],)).fetchone()
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
    by_attempt = {row["attempt_id"]: row["state"] for row in rows}
    assert len(rows) == 2 and by_attempt[old] == "NOT_SUBMITTED"
    assert job["active_attempt_id"] != old and by_attempt[job["active_attempt_id"]] == "PREPARED"
    assert job["prompt_path"]
    with pytest.raises(SessionOpsError) as stale_attempt:
        client.mark_session_create_post_started(first["job_id"], "acct1", "123e4567-e89b-42d3-a456-426614174099", allowed_accounts=("acct1",), attempt_id=old)
    assert stale_attempt.value.code == "CONFLICT"
    client.stop()


def test_session_create_not_submitted_retry_zero_row_pointer_update_rolls_back_attempt_and_receipt(tmp_path):
    client = make_client(tmp_path)
    args = {"account": "acct1", "prompt": "retry rollback"}
    with patch.object(client._executor, "submit"):
        first = client.enqueue(
            principal_id="p1", tenant_id="t1", operation="session.create",
            arguments=args, idempotency_key="same-key-zero-row-retry",
        )
        with client._connect() as conn:
            old_attempt = conn.execute(
                "SELECT active_attempt_id FROM chatgpt_jobs WHERE job_id=?", (first["job_id"],)
            ).fetchone()[0]
            conn.execute(
                "UPDATE chatgpt_jobs SET status='failed',error_json=?,outcome_unknown=0 WHERE job_id=?",
                (json.dumps({"code": "NOT_SUBMITTED", "retryable": True}), first["job_id"]),
            )
            conn.execute(
                "UPDATE chatgpt_session_create_receipts SET state='NOT_SUBMITTED' WHERE attempt_id=?",
                (old_attempt,),
            )
            conn.execute(
                "CREATE TRIGGER ignore_retry_active_pointer BEFORE UPDATE OF active_attempt_id ON chatgpt_jobs "
                "WHEN OLD.job_id='" + first["job_id"] + "' BEGIN SELECT RAISE(IGNORE); END"
            )
        with pytest.raises(SessionOpsError) as rejected:
            client.enqueue(
                principal_id="p1", tenant_id="t1", operation="session.create",
                arguments=args, idempotency_key="same-key-zero-row-retry",
            )
        assert rejected.value.code == "CONFLICT"
        with client._connect() as conn:
            job = conn.execute(
                "SELECT active_attempt_id,status,outcome_unknown FROM chatgpt_jobs WHERE job_id=?",
                (first["job_id"],),
            ).fetchone()
            assert job["active_attempt_id"] == old_attempt
            assert job["status"] == "failed" and job["outcome_unknown"] == 0
            assert conn.execute(
                "SELECT COUNT(*) FROM chatgpt_session_create_attempts WHERE job_id=?",
                (first["job_id"],),
            ).fetchone()[0] == 1
            assert conn.execute(
                "SELECT COUNT(*) FROM chatgpt_session_create_receipts WHERE job_id=?",
                (first["job_id"],),
            ).fetchone()[0] == 1
            assert conn.execute(
                "SELECT state FROM chatgpt_session_create_receipts WHERE attempt_id=?",
                (old_attempt,),
            ).fetchone()[0] == "NOT_SUBMITTED"
    client.stop()


@pytest.mark.parametrize("blocked_state", ["POST_STARTED", "OUTCOME_UNKNOWN"])
def test_session_create_post_started_or_unknown_same_key_never_appends_retry(tmp_path, blocked_state):
    client = make_client(tmp_path)
    args = {"account": "acct1", "prompt": "never duplicate post"}
    with patch.object(client._executor, "submit"):
        first = client.enqueue(principal_id="p1", tenant_id="t1", operation="session.create", arguments=args, idempotency_key=f"no-replay-{blocked_state}")
        with client._connect() as conn:
            conn.execute("UPDATE chatgpt_jobs SET status='failed',outcome_unknown=1,error_json=? WHERE job_id=?", (json.dumps({"code": "OUTCOME_UNKNOWN", "retryable": False}), first["job_id"]))
            if blocked_state == "OUTCOME_UNKNOWN":
                conn.execute("UPDATE chatgpt_session_create_receipts SET state='POST_STARTED' WHERE job_id=?", (first["job_id"],))
            conn.execute("UPDATE chatgpt_session_create_receipts SET state=? WHERE job_id=?", (blocked_state, first["job_id"]))
        replay = client.enqueue(principal_id="p1", tenant_id="t1", operation="session.create", arguments=args, idempotency_key=f"no-replay-{blocked_state}")
    assert replay["job_id"] == first["job_id"] and replay["status"] == "failed"
    with client._connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM chatgpt_session_create_attempts WHERE job_id=?", (first["job_id"],)).fetchone()[0] == 1
    with patch.object(client, "_run_operation", side_effect=AssertionError("duplicate upstream POST")) as run_operation:
        client._execute_job(first["job_id"])
    run_operation.assert_not_called()
    client.stop()


def test_session_create_attempt_schema_enforces_job_binding_and_append_only_history(tmp_path):
    client = make_client(tmp_path)
    with patch.object(client._executor, "submit"):
        one = client.enqueue(principal_id="p1", tenant_id="t1", operation="session.create", arguments={"account": "acct1"}, idempotency_key="attempt-schema-one")
        two = client.enqueue(principal_id="p1", tenant_id="t1", operation="session.create", arguments={"account": "acct1"}, idempotency_key="attempt-schema-two")
    with client._connect() as conn:
        a1 = conn.execute("SELECT active_attempt_id FROM chatgpt_jobs WHERE job_id=?", (one["job_id"],)).fetchone()[0]
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE chatgpt_jobs SET active_attempt_id=? WHERE job_id=?", (a1, two["job_id"]))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE chatgpt_session_create_attempts SET created_at='changed' WHERE attempt_id=?", (a1,))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM chatgpt_session_create_attempts WHERE attempt_id=?", (a1,))
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
    client.stop()


def test_session_create_v0_migration_preserves_legacy_receipt_and_sets_active_attempt(tmp_path):
    db_path = tmp_path / "mcp.sqlite3"
    tmp_path.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("CREATE TABLE chatgpt_jobs(job_id TEXT PRIMARY KEY,tenant_id TEXT NOT NULL,principal_id TEXT NOT NULL,operation TEXT NOT NULL,idempotency_key TEXT NOT NULL,status TEXT NOT NULL,conversation_id TEXT,requested_account TEXT,resolved_account TEXT,prompt_path TEXT,created_at TEXT NOT NULL,started_at TEXT,completed_at TEXT,result_json TEXT,error_json TEXT,outcome_unknown INTEGER NOT NULL DEFAULT 0,payload_hash TEXT,UNIQUE(tenant_id,principal_id,operation,idempotency_key))")
        conn.execute("CREATE TABLE chatgpt_session_create_receipts(job_id TEXT PRIMARY KEY NOT NULL REFERENCES chatgpt_jobs(job_id) ON DELETE RESTRICT,tenant_id TEXT NOT NULL,principal_id TEXT NOT NULL,requested_account TEXT NOT NULL,account TEXT,state TEXT NOT NULL CHECK(state IN ('PREPARED','POST_STARTED','SUBMITTED','FINALIZED','OUTCOME_UNKNOWN','NOT_SUBMITTED')),user_message_id TEXT,submitted_at TEXT,http_status INTEGER,conversation_id TEXT,archive_path TEXT,archive_sha256 TEXT,archive_size INTEGER,created_at TEXT NOT NULL,CHECK(state!='FINALIZED' OR (conversation_id IS NOT NULL AND archive_path IS NOT NULL AND archive_sha256 IS NOT NULL AND archive_size IS NOT NULL AND archive_size>0)))")
        legacy_sql = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='chatgpt_session_create_receipts'").fetchone()[0]
        assert "job_id TEXT PRIMARY KEY" in legacy_sql
        assert conn.execute("PRAGMA table_info(chatgpt_session_create_receipts)").fetchall()[0][5] == 1
        conn.execute("INSERT INTO chatgpt_jobs(job_id,tenant_id,principal_id,operation,idempotency_key,status,requested_account,created_at) VALUES('cgj_legacy','t1','p1','session.create','legacy-key','failed','acct1','2026-01-01T00:00:00Z')")
        conn.execute("INSERT INTO chatgpt_jobs(job_id,tenant_id,principal_id,operation,idempotency_key,status,requested_account,created_at) VALUES('cgj_no_receipt','t1','p1','session.create','no-receipt-key','failed','acct1','2026-01-02T00:00:00Z')")
        conn.execute("INSERT INTO chatgpt_session_create_receipts VALUES('cgj_legacy','t1','p1','acct1',NULL,'NOT_SUBMITTED',NULL,NULL,NULL,NULL,NULL,NULL,NULL,'2026-01-01T00:00:00Z')")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO chatgpt_session_create_receipts VALUES('cgj_legacy','t1','p1','acct1',NULL,'NOT_SUBMITTED',NULL,NULL,NULL,NULL,NULL,NULL,NULL,'2026-01-01T00:00:01Z')")
    client = make_client(tmp_path)
    with client._connect() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
        job = conn.execute("SELECT active_attempt_id FROM chatgpt_jobs WHERE job_id='cgj_legacy'").fetchone()
        receipt = conn.execute("SELECT job_id,tenant_id,principal_id,requested_account,account,state,user_message_id,submitted_at,http_status,conversation_id,archive_path,archive_sha256,archive_size,created_at FROM chatgpt_session_create_receipts WHERE attempt_id=?", (job["active_attempt_id"],)).fetchone()
        assert conn.execute("SELECT COUNT(*) FROM chatgpt_session_create_attempts WHERE job_id='cgj_legacy'").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM chatgpt_session_create_attempts WHERE job_id='cgj_no_receipt'").fetchone()[0] == 0
        assert conn.execute("SELECT active_attempt_id FROM chatgpt_jobs WHERE job_id='cgj_no_receipt'").fetchone()[0] is None
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert tuple(receipt) == ("cgj_legacy", "t1", "p1", "acct1", None, "NOT_SUBMITTED", None, None, None, None, None, None, None, "2026-01-01T00:00:00Z")
    first_attempt = job["active_attempt_id"]
    client._initialize_database(None)
    with client._connect() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
        assert conn.execute("SELECT active_attempt_id FROM chatgpt_jobs WHERE job_id='cgj_legacy'").fetchone()[0] == first_attempt
        assert conn.execute("SELECT COUNT(*) FROM chatgpt_session_create_attempts WHERE job_id='cgj_legacy'").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM chatgpt_session_create_receipts WHERE job_id='cgj_legacy'").fetchone()[0] == 1
    client.stop()


def test_session_create_v0_migration_interruption_rolls_back_schema_and_history(tmp_path):
    db_path = tmp_path / "mcp.sqlite3"
    tmp_path.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("CREATE TABLE chatgpt_jobs(job_id TEXT PRIMARY KEY,tenant_id TEXT NOT NULL,principal_id TEXT NOT NULL,operation TEXT NOT NULL,idempotency_key TEXT NOT NULL,status TEXT NOT NULL,conversation_id TEXT,requested_account TEXT,resolved_account TEXT,prompt_path TEXT,created_at TEXT NOT NULL,started_at TEXT,completed_at TEXT,result_json TEXT,error_json TEXT,outcome_unknown INTEGER NOT NULL DEFAULT 0,payload_hash TEXT,UNIQUE(tenant_id,principal_id,operation,idempotency_key))")
        conn.execute("CREATE TABLE chatgpt_session_create_receipts(job_id TEXT PRIMARY KEY NOT NULL REFERENCES chatgpt_jobs(job_id) ON DELETE RESTRICT,tenant_id TEXT NOT NULL,principal_id TEXT NOT NULL,requested_account TEXT NOT NULL,account TEXT,state TEXT NOT NULL CHECK(state IN ('PREPARED','POST_STARTED','SUBMITTED','FINALIZED','OUTCOME_UNKNOWN','NOT_SUBMITTED')),user_message_id TEXT,submitted_at TEXT,http_status INTEGER,conversation_id TEXT,archive_path TEXT,archive_sha256 TEXT,archive_size INTEGER,created_at TEXT NOT NULL,CHECK(state!='FINALIZED' OR (conversation_id IS NOT NULL AND archive_path IS NOT NULL AND archive_sha256 IS NOT NULL AND archive_size IS NOT NULL AND archive_size>0)))")
        conn.execute("INSERT INTO chatgpt_jobs(job_id,tenant_id,principal_id,operation,idempotency_key,status,requested_account,created_at) VALUES('cgj_interrupted','t1','p1','session.create','interrupted-key','failed','acct1','2026-01-01T00:00:00Z')")
        conn.execute("INSERT INTO chatgpt_session_create_receipts VALUES('cgj_interrupted','t1','p1','acct1',NULL,'NOT_SUBMITTED',NULL,NULL,NULL,NULL,NULL,NULL,NULL,'2026-01-01T00:00:00Z')")
        conn.execute("CREATE TRIGGER fail_v0_migration BEFORE UPDATE ON chatgpt_jobs WHEN NEW.job_id='cgj_interrupted' BEGIN SELECT RAISE(ABORT,'injected migration interruption'); END")
    client = object.__new__(ChatGPTDirectClient)
    client.database_path = db_path
    client._db_lock = threading.RLock()
    with pytest.raises(sqlite3.IntegrityError, match="injected migration interruption"):
        client._initialize_database(None)
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
        table_names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "chatgpt_session_create_attempts" not in table_names
        assert "chatgpt_session_create_receipts_v0" not in table_names
        legacy_sql = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='chatgpt_session_create_receipts'").fetchone()[0]
        assert "job_id TEXT PRIMARY KEY" in legacy_sql
        assert conn.execute("SELECT COUNT(*) FROM chatgpt_session_create_receipts WHERE job_id='cgj_interrupted'").fetchone()[0] == 1
        assert "active_attempt_id" not in {row[1] for row in conn.execute("PRAGMA table_info(chatgpt_jobs)")}
