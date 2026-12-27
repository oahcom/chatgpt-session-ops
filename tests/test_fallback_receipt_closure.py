"""Tests for closing gemini_first -> chatgpt fallback receipts and Gemini isolation (#718)."""
from __future__ import annotations
import hashlib, json, sqlite3, threading
from pathlib import Path
from types import SimpleNamespace as NS
from src.session_ops.direct_client_pkg.gemini_dispatch import GeminiDispatchMixin, sync_chatgpt_fallback_receipt as sync_fb
from src.session_ops.direct_client_pkg.gemini_schema import ensure_channel_dispatch_schema
from src.session_ops.direct_client_pkg.harvest_memory import HarvestMemoryMixin
from src.session_ops.direct_client_pkg.job_execution import JobExecutionMixin
from src.session_ops.direct_client_pkg.reconciliation_engine import ReconciliationEngineMixin
from src.session_ops.direct_client_pkg.session_create_reconciliation import SessionCreateReconciliationMixin
from tests.test_gemini_two_phase_orchestration import _Conn, _DDL

_T, _S = "2026-12-27T00:00:00Z", "a" * 64
_EX = (
    "ALTER TABLE chatgpt_jobs ADD requested_account;ALTER TABLE chatgpt_jobs ADD active_attempt_id;"
    "ALTER TABLE chatgpt_jobs ADD user_message_id;"
    "CREATE TABLE chatgpt_session_create_receipts(job_id,attempt_id,state,submitted_at,http_status,user_message_id);"
    "CREATE TABLE chatgpt_work_item_submit_receipts(job_id PRIMARY KEY,state,submitted_at,http_status,user_message_id);"
    "CREATE TABLE chatgpt_job_reconciliations(job_id PRIMARY KEY,account_id,state,lease_holder,lease_fencing_token,updated_at);"
)
class _C(GeminiDispatchMixin, JobExecutionMixin, HarvestMemoryMixin, ReconciliationEngineMixin, SessionCreateReconciliationMixin):
    def __init__(self, tmp: Path, wr: bool = True):
        self.runtime_dir, self.prompt_dir = tmp / "r", tmp / "p"
        self.runtime_dir.mkdir(parents=True); self.prompt_dir.mkdir(parents=True, mode=0o700)
        self.db_path, self._db_lock, self.memory_adapter_command = tmp / "d.db", threading.Lock(), None
        with self._connect() as c:
            c.executescript(_DDL + _EX)
            if wr: ensure_channel_dispatch_schema(c)
    def _connect(self):
        c = sqlite3.connect(self.db_path, timeout=10, factory=_Conn); c.row_factory = sqlite3.Row; return c
    def _set_session_send_attempt_state(self, j, s):
        with self._connect() as c: c.execute("UPDATE chatgpt_session_send_attempts SET state=?,updated_at=? WHERE job_id=?", (s, _T, j))
    def _get_harvest_effective_deadlines(self, r, m, account_in_cooldown=False): return m, m, 0.0
    def _get_harvest_get_lock(self, a): return threading.Lock()
    def _write_reply_archive(self, j, s):
        p = self.runtime_dir / f"{j}.txt"; b = s.encode(); p.write_bytes(b); return str(p), hashlib.sha256(b).hexdigest()
    def jr(self, j, op="session.create", conv=None, ph="submitting", pp=None, acct="acct1", seq=2, prov="chatgpt", fb="gemini", st="PREPARED", bid=None, url=None, rid=None):
        with self._connect() as c:
            if not c.execute("SELECT 1 FROM chatgpt_jobs WHERE job_id=?", (j,)).fetchone():
                c.execute("INSERT INTO chatgpt_jobs(job_id,tenant_id,principal_id,operation,status,phase,conversation_id,resolved_account,requested_account,active_attempt_id,prompt_path,created_at) VALUES(?,'t','p',?,'running',?,?,?,'auto','a1',?,?)", (j, op, ph, conv, acct, pp, _T))
                if op == "session.send": c.execute("INSERT INTO chatgpt_session_send_attempts VALUES(?,'a1','k','SUBMITTED',?,?)", (j, _T, _T))
            c.execute("INSERT INTO channel_dispatch_receipts(receipt_id,job_id,attempt_seq,tenant_id,principal_id,operation,requested_provider,routing_policy,resolved_provider,node_url,state,bridge_chat_id,fallback_from_provider,created_at,updated_at) VALUES(?,?,?,'t','p',?,'auto','gemini_first',?,?,?,?,?,?,?)", (rid or j, j, seq, op, prov, url, st, bid, fb, _T, _T))
            return dict(c.execute("SELECT * FROM chatgpt_jobs WHERE job_id=?", (j,)).fetchone())
    def g(self, r):
        with self._connect() as c: return c.execute("SELECT state,pre_submit,conversation_id,archive_path,archive_sha256,archive_size FROM channel_dispatch_receipts WHERE receipt_id=?", (r,)).fetchone()
for _n in ("_notify_events_dispatcher","_notify_job_waiters","_dispatch_next_queued_session_send","_clear_harvest_job_cooldown_wait","_record_harvest_incomplete_200","_upsert_conversation_snapshot_in_conn","_record_harvest_account_get","_auto_link_work_item_locked"): setattr(_C, _n, lambda *a, **k: None)
for _n in ("_get_harvest_cooldown_until","_get_harvest_pacing_until","_harvest_elapsed_seconds"): setattr(_C, _n, lambda *a, **k: 0.0)
_C._reconciliation_claim_valid, _C._get_harvest_rate_limit_generation = (lambda *a: True), (lambda *a: 1)

def test_success_paths_and_bare_db(tmp_path: Path):
    c, res = _C(tmp_path), lambda x: {"conversation_id": x, "account": "acct1", "archive_path": f"/a/{x}", "archive_sha256": _S, "archive_size": 7}
    row = c.jr("je", "session.send", "c2")
    c._claim_job, c._run_operation = (lambda j: row), (lambda r: {"conversation_id": "c2", "account": "acct1", "_harvest_reply": "hi!"})
    c._execute_job("je"); re = c.g("je")
    assert (re["state"], re["conversation_id"], re["archive_size"]) == ("FINALIZED", "c2", 3) and re["archive_path"] and re["archive_sha256"]
    c.jr("jn"); c.jr("jp", st="POST_STARTED")
    with c._connect() as cn:
        sync_fb(cn, "jn", status="succeeded", conversation_id="c1", updated_at=_T)
        sync_fb(cn, "jp", status="succeeded", conversation_id="cp", result=res("cp"), updated_at=_T)
    assert (c.g("jn")["state"], c.g("jn")["conversation_id"], c.g("jp")["state"]) == ("SUBMITTED", "c1", "FINALIZED")
    with _C(tmp_path / "b", False)._connect() as cn: assert sync_fb(cn, "x", status="succeeded", conversation_id="c") == 0
    raw = json.dumps({"mapping": {"u": {"message": {"id": "u1", "author": {"role": "user"}}}}})
    c._cli = NS(ChatGPTAPI=lambda account: NS(live_tail_once=lambda *a, **k: (None, raw, 200, None)))
    c._normalize_raw_conversation, c._extract_completed_assistant_reply_for_user_message = (lambda r: ([], True)), (lambda *a, **k: ((1.0, "ok!"), True))
    jh = c.jr("jh", "session.send", "ch", "harvesting")
    with c._connect() as cn: cn.execute("UPDATE chatgpt_jobs SET user_message_id='u1' WHERE job_id='jh'")
    c._harvest_one(dict(jh, user_message_id="u1")); assert (c.g("jh")["state"], c.g("jh")["archive_size"]) == ("FINALIZED", 3)
    for t, fn in (("hc", lambda j: c._harvest_session_create_one(j, 1, 0.0)), ("rc", lambda j: c._reconcile_session_create_claim(NS(account_id="acct1", holder="h", fencing_token=1), {"job_id": j["job_id"], "account_id": "acct1", "probe_attempts": 0}, j, 0.0))):
        jj = c.jr(t, ph="harvesting"); c._reconcile_session_create = lambda *a, x=t, **k: res(x)
        if t == "rc":
            with c._connect() as cn: cn.execute("INSERT INTO chatgpt_job_reconciliations VALUES('rc','acct1','leased','h',1,?)", (_T,))
        fn(jj); assert (c.g(t)["state"], c.g(t)["conversation_id"]) == ("FINALIZED", t)
    js = c.jr("js", ph="harvesting")
    with c._connect() as cn: c._finalize_create_job_and_owner_in_tx(cn, job_id="js", attempt_id="a1", account="acct1", current_job=js, result=res("cs"), term_at=_T)
    assert (c.g("js")["state"], c.g("js")["conversation_id"]) == ("FINALIZED", "cs")

def test_failures_and_gemini_isolation(tmp_path: Path):
    c = _C(tmp_path)
    c.jr("jp"); c.jr("jp", seq=3, st="POST_STARTED", rid="jp2"); c._record_job_failure("jp", "DEPENDENCY_UNAVAILABLE", unknown=False)
    assert (c.g("jp")["state"], c.g("jp")["pre_submit"], c.g("jp2")["state"]) == ("NOT_SUBMITTED", 1, "OUTCOME_UNKNOWN")
    c.jr("ju"); c._record_job_failure("ju", "OUTCOME_UNKNOWN", unknown=True); assert c.g("ju")["state"] == "OUTCOME_UNKNOWN"
    jh = c.jr("jh", "session.send", "c", "harvesting"); c._terminate_harvest_outcome_unknown(jh, attempts=2, record_attempt=True)
    jm = c.jr("jm", "session.send", None, "harvesting", acct=""); c._harvest_one(jm)
    assert (c.g("jh")["state"], c.g("jm")["state"]) == ("OUTCOME_UNKNOWN", "OUTCOME_UNKNOWN")
    c.jr("ip", st="POST_STARTED"); c.jr("is", st="SUBMITTED", bid="")
    c.jr("if", ph=None, st="SUBMITTED", bid="g", url="http://127.0.0.1:1")
    c.jr("gp", seq=1, prov="gemini", fb=None, st="POST_STARTED", bid="g", url="http://127.0.0.1:1")
    with c._connect() as cn:
        c._gemini_fail_closed_running_jobs(cn)
        assert not any(c._gemini_is_recovery_blocked(cn, j) for j in ("ip", "is", "if")) and c._gemini_is_recovery_blocked(cn, "gp")
        st = {r["job_id"]: (r["status"], r["phase"], r["resolved_account"]) for r in cn.execute("SELECT job_id,status,phase,resolved_account FROM chatgpt_jobs").fetchall()}
    assert (st["ip"][0], st["is"][0], st["if"], st["gp"][0]) == ("running", "running", ("running", None, "acct1"), "failed")
    assert (c.g("ip")["state"], c.g("is")["state"], c.g("if")["state"], c.g("gp")["state"]) == ("POST_STARTED", "SUBMITTED", "SUBMITTED", "OUTCOME_UNKNOWN")
    p1, p2 = c.prompt_dir / ("1" * 32 + ".txt"), c.prompt_dir / ("2" * 32 + ".txt"); p1.write_text("c"); p2.write_text("g")
    r1, r2 = c.jr("p1", pp=str(p1), st="SUBMITTED"), c.jr("p2", pp=str(p2), seq=1, prov="gemini", fb=None, st="SUBMITTED", bid="g", url="http://127.0.0.1:1")
    c._run_operation = lambda r: {"conversation_id": "cp", "account": "acct1"}
    c._claim_job = lambda j: r1; c._execute_job("p1"); c._claim_job = lambda j: r2; c._execute_job("p2")
    assert not p1.exists() and p2.exists()
