import hashlib
import json
import sqlite3
import threading
from datetime import datetime, timedelta as td, timezone
from pathlib import Path
import pytest
from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient
from src.session_ops.hardening import DEFAULT_SEND_OPERATION, SessionWriteGuard as WG
from src.session_ops.mcp_server_pkg.projections import _project_job, _project_job_submission

_T0 = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
_EXP, _BLK, _CF, _TS0 = "STALE_JOB_LEASE_EXPIRED", "OUTCOME_UNKNOWN_BLOCKED", "CONFLICT", "2026-01-01T00:00:00Z"
_T = "chatgpt_jobs"
_s = lambda n: _T0 + td(seconds=n)

@pytest.fixture
def db(tmp_path):
    p, acc = tmp_path / "cso.sqlite3", tmp_path / "acc"
    acc.mkdir()
    ChatGPTDirectClient(p, repository_root=Path(__file__).resolve().parents[1], accounts_dir=acc, runtime_dir=tmp_path / "rt").stop()
    with sqlite3.connect(str(p)) as c:
        assert str(c.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
    return p

def _c(p):
    c = sqlite3.connect(str(p), isolation_level=None, timeout=15.0)
    c.execute("PRAGMA busy_timeout=5000")
    return c

def _own(c, cid, acct="acct1"):
    c.execute("INSERT OR IGNORE INTO chatgpt_session_owners VALUES(?,?,?,?,?)", (cid, "t1", "p1", acct, _TS0))

def send(wg, c, conv, *a, **kw):
    _own(c, conv)
    return wg.acquire_send(c, "t1", "p1", conv, *a, **kw)

def _u(c, jid, sql, *a):
    c.execute(f"UPDATE {_T} SET {sql} WHERE job_id=?", (*a, jid))

def _q1(c, cols, where, *a):
    return c.execute(f"SELECT {cols} FROM {_T} WHERE {where}", a).fetchone()

def _proj(c, jid):
    c.row_factory = sqlite3.Row
    r = _q1(c, "*", "job_id=?", jid)
    assert r is not None
    d = {k: r[k] for k in ("job_id", "operation", "status", "terminal_version", "conversation_id", "created_at", "started_at", "completed_at")}
    d.update(result=json.loads(r["result_json"]) if r["result_json"] else None, error=json.loads(r["error_json"]) if r["error_json"] else None, outcome_unknown=bool(r["outcome_unknown"]))
    return _project_job(d)

def test_default_operation_is_session_send(db):
    assert DEFAULT_SEND_OPERATION == "session.send"
    with _c(db) as c:
        assert send(WG(), c, "c1", "j-op", "hello", "i-op").ok
        r = _q1(c, "job_id,operation,status,created_at,conversation_id", "job_id='j-op'")
        assert r is not None and r[1] == "session.send"
        assert _project_job_submission({"job_id": r[0], "status": r[2], "created_at": r[3], "conversation_id": r[4]}, "session.send")["operation"] == "session.send"
        assert _proj(c, "j-op")["operation"] == "session.send"

def test_multithreaded_barrier_begin_immediate_mutual_exclusion(db):
    wg, n = WG(), 6
    bar, lock, res = threading.Barrier(n), threading.Lock(), []
    def w(i: int):
        with _c(db) as c:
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
    assert all(d.error_code == "SESSION_BUSY" and d.retryable for d in busys)
    with _c(db) as c:
        assert _q1(c, "COUNT(*)", "conversation_id='c-race' AND status='queued'")[0] == 1

def test_stale_running_lease_outcome_unknown_and_fail_closed(db):
    wg = WG(stale_lease_seconds=60)
    with _c(db) as c:
        assert send(wg, c, "c-run", "jr1", "hi", "i1", now=_T0).ok
        _u(c, "jr1", "status='running',started_at=?", _T0.strftime("%Y-%m-%dT%H:%M:%SZ"))
        blk = send(wg, c, "c-run", "jr2", "next", "i2", now=_s(120))
        assert not blk.ok and blk.error_code == _BLK and blk.has_unresolved_outcome_unknown and blk.outcome_unknown_job_ids == ("jr1",)
        assert _q1(c, "json_valid(error_json),json_extract(error_json,'$.code')", "job_id='jr1'") == (1, _EXP)
        pr = _proj(c, "jr1")
        assert pr["outcome_unknown"] is True and pr["error"] == {"code": _EXP, "retryable": False}
        ok = send(wg, c, "c-run", "jr2", "next", "i2", block_on_outcome_unknown=False, now=_s(125))
        assert ok.ok and ok.job_id == "jr2"
        for i, bad_ts in enumerate(("", "not-a-date")):
            cid, j1 = f"c-bad{i}", f"jb{i}"
            assert send(wg, c, cid, j1, "hi", f"ib{i}", now=_T0).ok
            _u(c, j1, "status='running',started_at=?", bad_ts)
            b = send(wg, c, cid, f"jb{i}n", "next", f"ib{i}n", now=_s(120))
            assert not b.ok and b.error_code == _BLK and b.outcome_unknown_job_ids == (j1,)

def test_stale_queued_lease_and_iso8601_timestamps(db):
    wg = WG(stale_lease_seconds=60)
    with _c(db) as c:
        assert send(wg, c, "c-q", "jq1", "p1", "iq1", now=_T0).ok
        _u(c, "jq1", "started_at=?", _s(110).strftime("%Y-%m-%dT%H:%M:%SZ"))
        d = send(wg, c, "c-q", "jq2", "p2", "iq2", now=_s(120))
        assert d.ok and d.job_id == "jq2"
        assert _q1(c, "status,outcome_unknown,json_extract(error_json,'$.code')", "job_id='jq1'") == ("failed", 0, _EXP)
        assert send(wg, c, "c-ts", "jt1", "hi", "it1", now=_s(-10)).ok
        _u(c, "jt1", "status='running',started_at='2026-06-01T11:59:50.123456Z'")
        assert send(wg, c, "c-ts", "jt2", "hi2", "it2", now=_T0).error_code == "SESSION_BUSY"
        _u(c, "jt1", "started_at='2026-06-01T20:58:00.654321+09:00'")
        assert send(wg, c, "c-ts", "jt2", "hi2", "it2", now=_T0).error_code == _BLK

def test_idempotent_replay_by_status_and_missing_payload_hash_fail_closed(db):
    wg = WG()
    with _c(db) as c:
        assert send(wg, c, "c-id", "jid1", "same", "k1").ok
        assert send(wg, c, "c-id", "jid-d", "same", "k1").idempotent_replay
        for st in ("running", "succeeded"):
            _u(c, "jid1", "status=?", st)
            assert send(wg, c, "c-id", "jid-d", "same", "k1").ok
        assert send(wg, c, "c-id", "jf1", "failme", "kf").ok
        assert not wg.mark_job_failed(c, "jf1", "UPSTREAM_500", tenant_id="t2")
        assert wg.mark_job_failed(c, "jf1", "UPSTREAM_500", tenant_id="t1")
        assert _proj(c, "jf1")["error"] == {"code": "UPSTREAM_500", "retryable": False}
        rep = send(wg, c, "c-id", "jf2", "failme", "kf")
        assert not rep.ok and rep.idempotent_replay and rep.error_code == "UPSTREAM_500"
        _u(c, "jid1", "payload_hash=NULL")
        assert send(wg, c, "c-id", "jid-d", "same", "k1").error_code == _CF

def test_request_fingerprint_and_prompt_argument_validation(db):
    wg = WG()
    with _c(db) as c:
        args = {"model": "gpt-test", "temperature": 0}
        assert send(wg, c, "c-fp", "jfp", "hello", "kfp", arguments=args).ok
        digest, = _q1(c, "payload_hash", "job_id='jfp'")
        exp = hashlib.sha256(json.dumps({"operation": "session.send", "arguments": {**args, "prompt": "hello", "conversation_id": "c-fp", "account": "auto"}}, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        assert digest == exp and len(digest) == 64
        assert send(wg, c, "c-fp", "jfp-n", "hello", "kfp", arguments={**args, "account": None}).idempotent_replay
        assert send(wg, c, "c-fp", "jfp2", " hello ", "kfp", arguments=args).error_code == _CF
        assert send(wg, c, "c-fp", "jfp3", "hello", "kfp", arguments={**args, "temperature": 1}).error_code == _CF
        for bad_a in ({"prompt": "other"}, {"conversation_id": "other"}):
            assert send(wg, c, "c-fp", "jfp4", "hello", "kfp-b", arguments=bad_a).error_code == _CF
        for bad_p in (None, "", "   "):
            with pytest.raises(ValueError):
                send(wg, c, "c-fp", "jfp5", bad_p, "kfp-p")

def test_owner_cross_operation_and_duplicate_job_id(db):
    wg = WG(stale_lease_seconds=60)
    with _c(db) as c:
        _own(c, "c-own")
        assert wg.acquire_send(c, "t2", "p1", "c-own", "j1", "x", "k1").error_code == "NOT_FOUND"
        assert wg.acquire_send(c, "t1", "p2", "c-own", "j2", "x", "k2").error_code == "NOT_FOUND"
        assert wg.acquire_send(c, "t1", "p1", "c-miss", "j3", "x", "k3").error_code == "NOT_FOUND"
        assert wg.acquire_send(c, "t1", "p1", "c-own", "j4", "x", "k4").ok
        c.execute(f"INSERT INTO {_T}(job_id,tenant_id,principal_id,operation,idempotency_key,status,conversation_id,created_at,payload_hash) VALUES('j-cr','t1','p1','session.create','k-xop','succeeded',NULL,?,'h1')", (_TS0,))
        d = send(wg, c, "c-xop", "j-sd", "hi", "k-xop")
        assert not d.ok and d.error_code == _CF and d.job_id == "j-cr"
        assert _q1(c, "COUNT(*)", "idempotency_key='k-xop'")[0] == 1
        assert send(wg, c, "c-dup", "j-stale", "hi", "k-st", now=_T0).ok
        dup = send(wg, c, "c-dup", "j4", "hi", "k-dup", now=_s(120))
        assert not dup.ok and dup.error_code == _CF
        assert _q1(c, "status", "job_id='j-stale'")[0] == "failed"

def test_owner_and_resolved_account_validation(db):
    wg = WG()
    with _c(db) as c:
        for i, (ra, ag) in enumerate((("acct2", None), (None, "acct2"), ("acct1", "acct2"), ("auto", "acct1"))):
            assert send(wg, c, "c-acc", f"j{i}", "x", f"ka{i}", requested_account=ra, arguments={"account": ag} if ag else None).error_code == _CF
        assert send(wg, c, "c-acc", "j5", "x", "ka5", requested_account="acct1", arguments={"account": "acct1"}).ok
        assert send(wg, c, "c-acc2", "j6", "x", "ka6", requested_account="auto").ok
        for i, (ra, rs) in enumerate((("auto", "acct2"), (None, "acct2"), ("auto", ""), ("acct1", "acct2"), ("acct1", "auto"), (None, "auto"))):
            assert send(wg, c, "c-res", f"jr{i}", "x", f"kr{i}", requested_account=ra, resolved_account=rs).error_code == _CF
        assert _q1(c, "COUNT(*)", "conversation_id='c-res'")[0] == 0
        assert send(wg, c, "c-res", "jr5", "x", "kr5", requested_account="auto", resolved_account="acct1").ok
        assert c.execute(f"SELECT resolved_account FROM {_T} WHERE conversation_id='c-res'").fetchall() == [("acct1",)]
        for cid, own in (("c-e", ""), ("c-b", " "), ("c-a", "auto")):
            _own(c, cid, own)
            for i, req in enumerate((None, "auto")):
                assert wg.acquire_send(c, "t1", "p1", cid, f"j{cid}{i}", "x", f"k{cid}{i}", requested_account=req).error_code == _CF
