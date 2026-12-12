import hashlib
import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient
from src.session_ops.hardening import DEFAULT_SEND_OPERATION, SessionWriteGuard
from src.session_ops.mcp_server_pkg.projections import _project_job, _project_job_submission

_T0 = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
_EXP = "STALE_JOB_LEASE_EXPIRED"
_BLK = "OUTCOME_UNKNOWN_BLOCKED"

@pytest.fixture
def db(tmp_path):
    p, acc = tmp_path / "cso.sqlite3", tmp_path / "acc"
    acc.mkdir()
    ChatGPTDirectClient(p, repository_root=Path(__file__).resolve().parents[1], accounts_dir=acc, runtime_dir=tmp_path / "rt").stop()
    with sqlite3.connect(str(p)) as c:
        assert str(c.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
    return p

def _conn(p):
    c = sqlite3.connect(str(p), isolation_level=None, timeout=15.0)
    c.execute("PRAGMA busy_timeout=5000")
    return c

def send(wg, c, conv, *a, **kw):
    c.execute("INSERT OR IGNORE INTO chatgpt_session_owners VALUES(?,?,?,?,?)", (conv, "t1", "p1", "acct1", "2026-01-01T00:00:00Z"))
    return wg.acquire_send(c, "t1", "p1", conv, *a, **kw)

def _proj(c, jid):
    c.row_factory = sqlite3.Row
    r = c.execute("SELECT * FROM chatgpt_jobs WHERE job_id=?", (jid,)).fetchone()
    assert r is not None
    d = {k: r[k] for k in ("job_id", "operation", "status", "terminal_version", "conversation_id", "created_at", "started_at", "completed_at")}
    d.update(result=json.loads(r["result_json"]) if r["result_json"] else None, error=json.loads(r["error_json"]) if r["error_json"] else None, outcome_unknown=bool(r["outcome_unknown"]))
    return _project_job(d)

def test_default_operation_is_session_send(db):
    assert DEFAULT_SEND_OPERATION == "session.send"
    wg = SessionWriteGuard()
    with _conn(db) as c:
        assert send(wg, c, "c1", "j-op", "hello", "i-op").ok is True
        r = c.execute("SELECT job_id,operation,status,created_at,conversation_id FROM chatgpt_jobs WHERE job_id='j-op'").fetchone()
        assert r is not None and r[1] == "session.send"
        assert _project_job_submission({"job_id": r[0], "status": r[2], "created_at": r[3], "conversation_id": r[4]}, "session.send")["operation"] == "session.send"
        assert _proj(c, "j-op")["operation"] == "session.send"

def test_multithreaded_barrier_begin_immediate_mutual_exclusion(db):
    wg, n = SessionWriteGuard(), 6
    bar, lock, res = threading.Barrier(n), threading.Lock(), []
    def w(i: int):
        with _conn(db) as c:
            bar.wait(timeout=10.0)
            d = send(wg, c, "c-race", f"jr-{i}", "race", f"ir-{i}")
            with lock: res.append(d)
    ts = [threading.Thread(target=w, args=(i,)) for i in range(n)]
    for t in ts: t.start()
    for t in ts:
        t.join(timeout=15.0)
        assert not t.is_alive()
    oks, busys = [d for d in res if d.ok], [d for d in res if not d.ok]
    assert len(oks) == 1 and len(busys) == n - 1
    assert all(d.error_code == "SESSION_BUSY" and d.retryable is True for d in busys)
    with _conn(db) as c:
        assert c.execute("SELECT COUNT(*) FROM chatgpt_jobs WHERE conversation_id='c-race' AND status='queued'").fetchone()[0] == 1

def test_stale_running_lease_outcome_unknown_and_fail_closed(db):
    wg, t0 = SessionWriteGuard(stale_lease_seconds=60), _T0
    with _conn(db) as c:
        assert send(wg, c, "c-run", "jr1", "hi", "i1", now=t0).ok is True
        c.execute("UPDATE chatgpt_jobs SET status='running',started_at=? WHERE job_id='jr1'", (t0.strftime("%Y-%m-%dT%H:%M:%SZ"),))
        blk = send(wg, c, "c-run", "jr2", "next", "i2", now=t0 + timedelta(seconds=120))
        assert blk.ok is False and blk.error_code == _BLK
        assert blk.has_unresolved_outcome_unknown is True and blk.outcome_unknown_job_ids == ("jr1",)
        assert c.execute("SELECT json_valid(error_json),json_extract(error_json,'$.code') FROM chatgpt_jobs WHERE job_id='jr1'").fetchone() == (1, _EXP)
        pr = _proj(c, "jr1")
        assert pr["outcome_unknown"] is True and pr["error"] == {"code": _EXP, "retryable": False}
        ok = send(wg, c, "c-run", "jr2", "next", "i2", block_on_outcome_unknown=False, now=t0 + timedelta(seconds=125))
        assert ok.ok is True and ok.job_id == "jr2"

def test_stale_queued_lease_uses_created_at_not_started_at(db):
    wg, t0 = SessionWriteGuard(stale_lease_seconds=60), _T0
    with _conn(db) as c:
        assert send(wg, c, "c-q", "jq1", "p1", "iq1", now=t0).ok is True
        c.execute("UPDATE chatgpt_jobs SET started_at=? WHERE job_id='jq1'", ((t0 + timedelta(seconds=110)).strftime("%Y-%m-%dT%H:%M:%SZ"),))
        d = send(wg, c, "c-q", "jq2", "p2", "iq2", now=t0 + timedelta(seconds=120))
        assert d.ok is True and d.job_id == "jq2"
        assert c.execute("SELECT status,outcome_unknown,json_extract(error_json,'$.code') FROM chatgpt_jobs WHERE job_id='jq1'").fetchone() == ("failed", 0, _EXP)

def test_microsecond_and_offset_iso8601_timestamps_do_not_deadlock(db):
    wg, now = SessionWriteGuard(stale_lease_seconds=60), _T0
    with _conn(db) as c:
        assert send(wg, c, "c-ts", "jt1", "hi", "it1", now=now - timedelta(seconds=10)).ok is True
        c.execute("UPDATE chatgpt_jobs SET status='running',started_at='2026-06-01T11:59:50.123456Z' WHERE job_id='jt1'")
        assert send(wg, c, "c-ts", "jt2", "hi2", "it2", now=now).error_code == "SESSION_BUSY"
        c.execute("UPDATE chatgpt_jobs SET started_at='2026-06-01T20:58:00.654321+09:00' WHERE job_id='jt1'")
        assert send(wg, c, "c-ts", "jt2", "hi2", "it2", now=now).error_code == _BLK

def test_idempotent_replay_by_status_and_missing_payload_hash_fail_closed(db):
    wg = SessionWriteGuard()
    with _conn(db) as c:
        assert send(wg, c, "c-id", "jid1", "same", "k1").ok is True
        assert send(wg, c, "c-id", "jid-d", "same", "k1").idempotent_replay is True
        for st in ("running", "succeeded"):
            c.execute("UPDATE chatgpt_jobs SET status=? WHERE job_id='jid1'", (st,))
            assert send(wg, c, "c-id", "jid-d", "same", "k1").ok is True
        assert send(wg, c, "c-id", "jf1", "failme", "kf").ok is True
        assert wg.mark_job_failed(c, "jf1", "UPSTREAM_500", tenant_id="t2") is False
        assert wg.mark_job_failed(c, "jf1", "UPSTREAM_500", tenant_id="t1") is True
        assert _proj(c, "jf1")["error"] == {"code": "UPSTREAM_500", "retryable": False}
        rep = send(wg, c, "c-id", "jf2", "failme", "kf")
        assert rep.ok is False and rep.idempotent_replay is True and rep.error_code == "UPSTREAM_500"
        c.execute("UPDATE chatgpt_jobs SET payload_hash=NULL WHERE job_id='jid1'")
        assert send(wg, c, "c-id", "jid-d", "same", "k1").error_code == "CONFLICT"

def test_request_fingerprint_preserves_whitespace_and_all_arguments(db):
    wg = SessionWriteGuard()
    with _conn(db) as c:
        args = {"model": "gpt-test", "temperature": 0}
        assert send(wg, c, "c-fp", "jfp", "hello", "kfp", arguments=args).ok
        digest, = c.execute("SELECT payload_hash FROM chatgpt_jobs WHERE job_id='jfp'").fetchone()
        exp = hashlib.sha256(json.dumps({"operation": "session.send", "arguments": {**args, "prompt": "hello", "conversation_id": "c-fp", "account": "auto"}}, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        assert digest == exp and len(digest) == 64
        assert send(wg, c, "c-fp", "jfp2", " hello ", "kfp", arguments=args).error_code == "CONFLICT"
        assert send(wg, c, "c-fp", "jfp3", "hello", "kfp", arguments={**args, "temperature": 1}).error_code == "CONFLICT"

def test_conversation_owner_is_tenant_and_principal_scoped(db):
    wg = SessionWriteGuard()
    with _conn(db) as c:
        c.execute("INSERT INTO chatgpt_session_owners VALUES(?,?,?,?,?)", ("c-own", "t1", "p1", "acct1", "2026-01-01T00:00:00Z"))
        assert wg.acquire_send(c, "t2", "p1", "c-own", "j1", "x", "k1").error_code == "NOT_FOUND"
        assert wg.acquire_send(c, "t1", "p2", "c-own", "j2", "x", "k2").error_code == "NOT_FOUND"
        assert wg.acquire_send(c, "t1", "p1", "c-miss", "j3", "x", "k3").error_code == "NOT_FOUND"
        assert wg.acquire_send(c, "t1", "p1", "c-own", "j4", "x", "k4").ok

def test_idempotency_key_cross_operation_reuse_rejected(db):
    wg = SessionWriteGuard()
    with _conn(db) as c:
        c.execute("INSERT INTO chatgpt_jobs(job_id,tenant_id,principal_id,operation,idempotency_key,status,conversation_id,created_at,payload_hash) VALUES('j-cr','t1','p1','session.create','k-xop','succeeded',NULL,'2026-01-01T00:00:00Z','h1')")
        d = send(wg, c, "c-xop", "j-sd", "hi", "k-xop")
        assert d.ok is False and d.error_code == "CONFLICT" and d.job_id == "j-cr"
        assert c.execute("SELECT COUNT(*) FROM chatgpt_jobs WHERE idempotency_key='k-xop'").fetchone()[0] == 1

def test_owner_account_mismatch_and_contradiction_rejected(db):
    wg = SessionWriteGuard()
    with _conn(db) as c:
        for i, (ra, ag) in enumerate((("acct2", None), (None, "acct2"), ("acct1", "acct2"), ("auto", "acct1"))):
            assert send(wg, c, "c-acc", f"j{i}", "x", f"ka{i}", requested_account=ra, arguments={"account": ag} if ag else None).error_code == "CONFLICT"
        assert send(wg, c, "c-acc", "j5", "x", "ka5", requested_account="acct1", arguments={"account": "acct1"}).ok is True
        assert send(wg, c, "c-acc2", "j6", "x", "ka6", requested_account="auto").ok is True

def test_resolved_account_must_match_owner(db):
    wg = SessionWriteGuard()
    with _conn(db) as c:
        for i, (ra, rs) in enumerate((("auto", "acct2"), (None, "acct2"), ("auto", ""), ("acct1", "acct2"), ("acct1", "auto"), (None, "auto"))):
            assert send(wg, c, "c-res", f"jr{i}", "x", f"kr{i}", requested_account=ra, resolved_account=rs).error_code == "CONFLICT"
        assert c.execute("SELECT COUNT(*) FROM chatgpt_jobs WHERE conversation_id='c-res'").fetchone()[0] == 0
        assert send(wg, c, "c-res", "jr5", "x", "kr5", requested_account="auto", resolved_account="acct1").ok is True
        assert c.execute("SELECT resolved_account FROM chatgpt_jobs WHERE conversation_id='c-res'").fetchall() == [("acct1",)]
        for cid, own in (("c-e", ""), ("c-b", " "), ("c-a", "auto")):
            c.execute("INSERT INTO chatgpt_session_owners VALUES(?,?,?,?,?)", (cid, "t1", "p1", own, "2026-01-01T00:00:00Z"))
            for i, req in enumerate((None, "auto")):
                assert wg.acquire_send(c, "t1", "p1", cid, f"j{cid}{i}", "x", f"k{cid}{i}", requested_account=req).error_code == "CONFLICT"
