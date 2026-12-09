
import hashlib
import json
import sqlite3
import threading
from pathlib import Path
from datetime import datetime, timedelta, timezone

import pytest

from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient
from src.session_ops.hardening import DEFAULT_SEND_OPERATION, SessionWriteGuard
from src.session_ops.mcp_server_pkg.projections import _project_job, _project_job_submission

@pytest.fixture
def db(tmp_path):
    db_path = tmp_path / "cso_prod.sqlite3"
    accounts = tmp_path / "accounts"
    accounts.mkdir()
    client = ChatGPTDirectClient(
        db_path, repository_root=Path(__file__).resolve().parents[1],
        accounts_dir=accounts, runtime_dir=tmp_path / "runtime",
    )
    client.stop()
    with sqlite3.connect(str(db_path)) as c:
        assert str(c.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
    return db_path

def _conn(db_path):
    c = sqlite3.connect(str(db_path), isolation_level=None, timeout=15.0)
    c.execute("PRAGMA busy_timeout = 5000")
    return c

def _acquire(wg, conn, tenant_id, principal_id, conv, *args, **kwargs):
    conn.execute(
        "INSERT OR IGNORE INTO chatgpt_session_owners VALUES(?,?,?,?,?)",
        (conv, tenant_id, principal_id, "acct1", "2026-01-01T00:00:00Z"),
    )
    return wg.acquire_send(conn, tenant_id, principal_id, conv, *args, **kwargs)

def send(wg, conn, conv, *args, **kwargs):
    return _acquire(wg, conn, "t1", "p1", conv, *args, **kwargs)

def _project_row(conn, job_id):
    conn.row_factory = sqlite3.Row
    r = conn.execute("SELECT * FROM chatgpt_jobs WHERE job_id = ?", (job_id,)).fetchone()
    assert r is not None
    return _project_job({
        "job_id": r["job_id"], "operation": r["operation"], "status": r["status"],
        "terminal_version": r["terminal_version"], "conversation_id": r["conversation_id"],
        "created_at": r["created_at"], "started_at": r["started_at"], "completed_at": r["completed_at"],
        "result": json.loads(r["result_json"]) if r["result_json"] else None,
        "error": json.loads(r["error_json"]) if r["error_json"] else None,
        "outcome_unknown": bool(r["outcome_unknown"]),
    })

def test_default_operation_is_session_send(db):
    assert DEFAULT_SEND_OPERATION == "session.send"
    wg = SessionWriteGuard()
    with _conn(db) as c:
        dec = send(wg, c, "conv-1", "job-op-1", "hello", "idem-op-1")
        assert dec.ok is True
        r = c.execute("SELECT job_id, operation, status, created_at, conversation_id FROM chatgpt_jobs WHERE job_id = 'job-op-1'").fetchone()
        assert r is not None and r[1] == "session.send"
        assert _project_job_submission({"job_id": r[0], "status": r[2], "created_at": r[3], "conversation_id": r[4]}, "session.send")["operation"] == "session.send"
        assert _project_row(c, "job-op-1")["operation"] == "session.send"

def test_multithreaded_barrier_begin_immediate_mutual_exclusion(db):
    wg = SessionWriteGuard()
    n = 6
    barrier, lock, results = threading.Barrier(n), threading.Lock(), []

    def worker(i: int):
        with _conn(db) as c:
            barrier.wait(timeout=10.0)
            dec = send(wg, c, "conv-race", f"job-r-{i}", "race", f"idem-r-{i}")
            with lock:
                results.append(dec)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15.0)
        assert not t.is_alive()

    oks, busys = [d for d in results if d.ok], [d for d in results if not d.ok]
    assert len(oks) == 1 and len(busys) == n - 1
    assert all(d.error_code == "SESSION_BUSY" and d.retryable is True for d in busys)
    with _conn(db) as c:
        assert c.execute("SELECT COUNT(*) FROM chatgpt_jobs WHERE conversation_id = 'conv-race' AND status = 'queued'").fetchone()[0] == 1

def test_stale_running_lease_outcome_unknown_error_json_and_fail_closed(db):
    wg = SessionWriteGuard(stale_lease_seconds=60)
    t0 = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    with _conn(db) as c:
        assert send(wg, c, "conv-run", "job-run-1", "hi", "idem-1", now=t0).ok is True
        c.execute("UPDATE chatgpt_jobs SET status = 'running', started_at = ? WHERE job_id = 'job-run-1'", (t0.strftime("%Y-%m-%dT%H:%M:%SZ"),))

        blocked = send(wg, c, "conv-run", "job-run-2", "next", "idem-2", now=t0 + timedelta(seconds=120))
        assert blocked.ok is False and blocked.error_code == "OUTCOME_UNKNOWN_BLOCKED"
        assert blocked.has_unresolved_outcome_unknown is True and blocked.outcome_unknown_job_ids == ("job-run-1",)

        valid, code = c.execute("SELECT json_valid(error_json), json_extract(error_json, '$.code') FROM chatgpt_jobs WHERE job_id = 'job-run-1'").fetchone()
        assert (valid, code) == (1, "STALE_JOB_LEASE_EXPIRED")
        proj = _project_row(c, "job-run-1")
        assert proj["outcome_unknown"] is True and proj["error"] == {"code": "STALE_JOB_LEASE_EXPIRED", "retryable": False}

        allowed = send(wg, c, "conv-run", "job-run-2", "next", "idem-2", block_on_outcome_unknown=False, now=t0 + timedelta(seconds=125))
        assert allowed.ok is True and allowed.job_id == "job-run-2"

def test_stale_queued_lease_uses_created_at_not_started_at(db):
    wg = SessionWriteGuard(stale_lease_seconds=60)
    t0 = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    with _conn(db) as c:
        assert send(wg, c, "conv-q", "job-q-1", "p1", "idem-q1", now=t0).ok is True
        c.execute("UPDATE chatgpt_jobs SET started_at = ? WHERE job_id = 'job-q-1'", ((t0 + timedelta(seconds=110)).strftime("%Y-%m-%dT%H:%M:%SZ"),))
        dec = send(wg, c, "conv-q", "job-q-2", "p2", "idem-q2", now=t0 + timedelta(seconds=120))
        assert dec.ok is True and dec.job_id == "job-q-2"
        row = c.execute("SELECT status, outcome_unknown, json_extract(error_json, '$.code') FROM chatgpt_jobs WHERE job_id = 'job-q-1'").fetchone()
        assert row == ("failed", 0, "STALE_JOB_LEASE_EXPIRED")

def test_microsecond_and_offset_iso8601_timestamps_do_not_deadlock(db):
    wg = SessionWriteGuard(stale_lease_seconds=60)
    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    with _conn(db) as c:
        assert send(wg, c, "conv-ts", "job-ts-1", "hi", "idem-ts-1", now=now - timedelta(seconds=10)).ok is True
        c.execute("UPDATE chatgpt_jobs SET status = 'running', started_at = '2026-06-01T11:59:50.123456Z' WHERE job_id = 'job-ts-1'")
        assert send(wg, c, "conv-ts", "job-ts-2", "hi2", "idem-ts-2", now=now).error_code == "SESSION_BUSY"
        c.execute("UPDATE chatgpt_jobs SET started_at = '2026-06-01T20:58:00.654321+09:00' WHERE job_id = 'job-ts-1'")
        assert send(wg, c, "conv-ts", "job-ts-2", "hi2", "idem-ts-2", now=now).error_code == "OUTCOME_UNKNOWN_BLOCKED"

def test_idempotent_replay_by_status_and_missing_payload_hash_fail_closed(db):
    wg = SessionWriteGuard()
    with _conn(db) as c:
        assert send(wg, c, "conv-id", "job-id-1", "same", "key-1").ok is True
        assert send(wg, c, "conv-id", "job-id-dup", "same", "key-1").idempotent_replay is True
        c.execute("UPDATE chatgpt_jobs SET status = 'running' WHERE job_id = 'job-id-1'")
        assert send(wg, c, "conv-id", "job-id-dup", "same", "key-1").ok is True
        c.execute("UPDATE chatgpt_jobs SET status = 'succeeded' WHERE job_id = 'job-id-1'")
        assert send(wg, c, "conv-id", "job-id-dup", "same", "key-1").ok is True

        assert send(wg, c, "conv-id", "job-id-fail", "failme", "key-fail").ok is True
        assert wg.mark_job_failed(c, "job-id-fail", "UPSTREAM_500", tenant_id="t2") is False
        assert wg.mark_job_failed(c, "job-id-fail", "UPSTREAM_500", tenant_id="t1") is True
        assert _project_row(c, "job-id-fail")["error"] == {"code": "UPSTREAM_500", "retryable": False}
        rep = send(wg, c, "conv-id", "job-id-fail2", "failme", "key-fail")
        assert rep.ok is False and rep.idempotent_replay is True and rep.error_code == "UPSTREAM_500"

        c.execute("UPDATE chatgpt_jobs SET payload_hash = NULL WHERE job_id = 'job-id-1'")
        assert send(wg, c, "conv-id", "job-id-dup", "same", "key-1").error_code == "IDEMPOTENCY_KEY_CONFLICT"

def test_request_fingerprint_preserves_whitespace_and_all_arguments(db):
    wg = SessionWriteGuard()
    with _conn(db) as c:
        args = {"model": "gpt-test", "temperature": 0}
        first = send(wg, c, "conv-fp", "job-fp", "hello", "key-fp", arguments=args)
        assert first.ok
        digest, = c.execute("SELECT payload_hash FROM chatgpt_jobs WHERE job_id='job-fp'").fetchone()
        expected = hashlib.sha256(json.dumps(
            {"operation": "session.send", "arguments": {**args, "prompt": "hello", "conversation_id": "conv-fp", "account": "auto"}},
            ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        ).encode()).hexdigest()
        assert digest == expected and len(digest) == 64
        assert send(wg, c, "conv-fp", "job-fp2", " hello ", "key-fp", arguments=args).error_code == "IDEMPOTENCY_KEY_CONFLICT"
        assert send(wg, c, "conv-fp", "job-fp3", "hello", "key-fp", arguments={**args, "temperature": 1}).error_code == "IDEMPOTENCY_KEY_CONFLICT"

def test_conversation_owner_is_tenant_and_principal_scoped(db):
    wg = SessionWriteGuard()
    with _conn(db) as c:
        c.execute("INSERT INTO chatgpt_session_owners VALUES(?,?,?,?,?)", ("conv-owned", "t1", "p1", "acct1", "2026-01-01T00:00:00Z"))
        assert wg.acquire_send(c, "t2", "p1", "conv-owned", "job-cross-tenant", "x", "key-1").error_code == "NOT_FOUND"
        assert wg.acquire_send(c, "t1", "p2", "conv-owned", "job-wrong-principal", "x", "key-2").error_code == "NOT_FOUND"
        assert wg.acquire_send(c, "t1", "p1", "conv-missing", "job-missing-owner", "x", "key-3").error_code == "NOT_FOUND"
        assert wg.acquire_send(c, "t1", "p1", "conv-owned", "job-owned", "x", "key-4").ok
