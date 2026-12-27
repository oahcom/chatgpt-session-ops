import hashlib, json, sqlite3, threading, unittest
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from src.session_ops.direct_client_pkg import gemini_bridge_runner as gbr, gemini_dispatch as gd, gemini_schema as gs, harvest_worker_recovery as hwr
from tests.test_gemini_bridge_runner_two_phase import _bridge, _cfg, _iso
_DDL = ("CREATE TABLE chatgpt_jobs(job_id PRIMARY KEY,tenant_id,principal_id,operation,status,phase,conversation_id,resolved_account,arguments_json,prompt_path,result_json,error_json,outcome_unknown DEFAULT 0,submitted_at,harvest_after,harvest_attempts DEFAULT 0,created_at,completed_at);"
        "CREATE TABLE chatgpt_session_owners(conversation_id PRIMARY KEY,tenant_id,principal_id,account,created_at);"
        "CREATE TABLE chatgpt_session_send_attempts(job_id PRIMARY KEY,attempt_id,idempotency_key,state,created_at,updated_at);")
class _Conn(sqlite3.Connection):
    def __exit__(self, *e):
        try: return super().__exit__(*e)
        finally: self.close()
class _H(gd.GeminiDispatchMixin, hwr.HarvestWorkerRecoveryMixin):
    def __init__(self, tmp, url, pi=12.0, tt=3600.0):
        self.runtime_dir, self.prompt_dir = tmp/"rt", tmp/"prompts"; self.runtime_dir.mkdir(); self.prompt_dir.mkdir()
        self.db_path, self._db_lock, self._closed = tmp/"db.sqlite3", threading.Lock(), False
        self._gemini_config = _cfg(url, probe_interval=pi, total_timeout=tt)
        self._gemini_router = self._gemini_bridge_router = gbr.GeminiChannelRouter(self._gemini_config)
        self._harvest_in_flight_lock, self._harvest_in_flight_accounts, self._exec, self.woken, self.notified = threading.Lock(), set(), None, [], 0
        with closing(self._connect()) as c, c: c.executescript(_DDL); gs.ensure_channel_dispatch_schema(c)
    def _connect(self):
        c = sqlite3.connect(self.db_path, timeout=10, factory=_Conn); c.row_factory = sqlite3.Row; return c
    def _get_harvest_executor(self): return self._exec
    def _store_owner(self, cid, tid, pid, acct): self.exec("INSERT OR IGNORE INTO chatgpt_session_owners VALUES(?,?,?,?,?)", (cid, tid, pid, acct, _iso()))
    def _dispatch_next_queued_session_send(self, cid): self.woken.append(cid); return 1
    def _notify_events_dispatcher(self): self.notified += 1
    def _notify_job_waiters(self): self.notified += 1
    def exec(self, sql, p=()):
        with closing(self._connect()) as c, c: c.execute(sql, p)
    def q1(self, sql, p=()):
        with closing(self._connect()) as c: return c.execute(sql, p).fetchone()
    def row(self, jid): return self.q1("SELECT * FROM chatgpt_jobs WHERE job_id=?", (jid,))
    def probe(self, jid): self._gemini_probe_one(self.row(jid))
    def sub(self, jid, cid=None, ha=None): self.exec("UPDATE chatgpt_jobs SET phase='harvesting',resolved_account='gemini',conversation_id=COALESCE(?,conversation_id),submitted_at=?,harvest_after=? WHERE job_id=?", (cid, _iso(), ha, jid))
    def recs(self, jid):
        with closing(self._connect()) as c: return c.execute("SELECT * FROM channel_dispatch_receipts WHERE job_id=? ORDER BY attempt_seq", (jid,)).fetchall()
    def att(self, jid, st="DISPATCH_ARMED"): n = _iso(); self.exec("INSERT INTO chatgpt_session_send_attempts VALUES(?,?,?,?,?,?)", (jid, "a_"+jid, "k_"+jid, st, n, n))
    def job(self, jid, op="session.create", *, conv=None, prompt="hi", path=None, phase="submitting", sub=None):
        a = {"prompt": prompt, "provider": "gemini", **({"conversation_id": conv} if conv else {})}
        self.exec("INSERT INTO chatgpt_jobs(job_id,tenant_id,principal_id,operation,status,phase,conversation_id,arguments_json,prompt_path,submitted_at,created_at) VALUES(?,?,?,?,'running',?,?,?,?,?,?)", (jid,"t1","p1",op,phase,conv,json.dumps(a),path,sub,_iso()))
        return dict(self.row(jid))
    def rec(self, rid, jid, url, st, op="session.create", bid="g1"):
        n = _iso()
        self.exec("INSERT INTO channel_dispatch_receipts(receipt_id,job_id,attempt_seq,tenant_id,principal_id,operation,requested_provider,routing_policy,resolved_provider,node_url,state,conversation_id,bridge_chat_id,created_at,updated_at) VALUES(?,?,1,'t1','p1',?,'gemini','gemini_only','gemini',?,?,'gemini:g1',?,?,?)", (rid,jid,op,url,st,bid,n,n))
@contextmanager
def _env(fn, pi=12.0, tt=3600.0):
    with TemporaryDirectory() as td, _bridge(fn) as (url, seen):
        h = _H(Path(td), url, pi, tt)
        try: yield h, url, seen
        finally: h._gemini_router.close()
class TwoPhaseGeminiPart2Tests(unittest.TestCase):
    def test_05_e2e_create_send_closure(self):
        eq = self.assertEqual
        seq = iter([(200, {"ok": True, "status": "running", "conv": "g1", "prevModelCount": 0}), (200, {"ok": True, "status": "running"}), (200, {"ok": True, "status": "complete", "reply": "r1"}), (200, {"ok": True, "status": "running", "conv": "g1", "prevModelCount": 1}), (200, {"ok": True, "status": "complete", "reply": "r2"})])
        with _env(lambda p, b, n: next(seq)) as (h, _, seen):
            pp = h.prompt_dir / ("a"*32+".txt"); pp.write_text("prompt-1", "utf-8")
            p1 = h._maybe_dispatch_gemini(h.job("j1", prompt="fb", path=str(pp)))
            eq((p1["_harvest_pending"], p1["account"], p1["conversation_id"]), (True, "gemini", "gemini:g1"))
            eq((h.recs("j1")[0]["state"], pp.exists()), ("SUBMITTED", True))
            h.sub("j1", p1["conversation_id"], p1["_harvest_after"]); h.probe("j1")
            eq((h.row("j1")["status"], h.row("j1")["harvest_attempts"]), ("running", 0))
            h.probe("j1"); j1, r1 = h.row("j1"), h.recs("j1")[0]
            eq((j1["status"], j1["phase"], j1["prompt_path"], r1["state"], pp.exists()), ("succeeded", "completed", None, "FINALIZED", False))
            eq(hashlib.sha256(Path(r1["archive_path"]).read_bytes()).hexdigest(), r1["archive_sha256"])
            h.att("j2"); self.assertTrue(h._maybe_dispatch_gemini(h.job("j2", "session.send", conv="gemini:g1", prompt="p2"))["_harvest_pending"])
            h.sub("j2"); h.probe("j2")
            eq((h.row("j2")["status"], h.q1("SELECT state FROM chatgpt_session_send_attempts WHERE job_id='j2'")["state"]), ("succeeded", "FINALIZED"))
            self.assertIn("gemini:g1", h.woken); eq(sum(1 for p, _ in seen if p == "/send"), 2)
    def test_06_permanent_failures(self):
        for i,(c,pl,exp) in enumerate(((404,{"error":"Not found: POST /probe"},"PROBE_HTTP_404"),(200,{"ok":True,"status":"error","error":"boom"},"PROBE_REMOTE_ERROR"),(200,{"ok":True,"status":"complete","reply":"   "},"PROBE_REMOTE_ERROR"))):
            with _env(lambda p,b,n,c=c,x=pl:(c,x)) as (h,u,seen):
                j=f"jp_{i}"; h.job(j,phase="harvesting",sub=_iso()); h.rec(f"r_{i}",j,u,"SUBMITTED"); h.probe(j)
                jr,rr=h.row(j),h.recs(j)[0]
                self.assertEqual((jr["status"],jr["outcome_unknown"],rr["state"],rr["error_code"],sum(1 for p,_ in seen if p=="/send")),("failed",1,"OUTCOME_UNKNOWN",exp,0))
    def test_07_transient_503_backoff(self):
        with _env(lambda p, b, n: (503, {"error": "temp"}), 10.0, 30.0) as (h, url, _):
            h.job("jt1", phase="harvesting", sub=_iso()); h.rec("rt1", "jt1", url, "SUBMITTED"); h.probe("jt1")
            self.assertEqual((h.row("jt1")["status"], h.row("jt1")["harvest_attempts"]), ("running", 1))
            h.exec("UPDATE chatgpt_jobs SET submitted_at=? WHERE job_id='jt1'", (_iso(-25),)); h.probe("jt1")
            self.assertEqual((h.row("jt1")["status"], h.row("jt1")["outcome_unknown"], h.recs("jt1")[0]["error_code"]), ("failed", 1, "PROBE_TIMEOUT"))
    def test_08_restart_recovery(self):
        eq = self.assertEqual
        with _env(lambda p,b,n:(200,{"ok":True,"status":"complete","reply":"recovered"})) as (h,u,seen):
            for j,op,ph,st,bid in (("j_post","session.create","submitting","POST_STARTED","g0"),("j_mal","session.create","submitting","SUBMITTED",""),("j_win","session.send",None,"SUBMITTED","g_ok")):
                h.job(j,op,phase=ph); h.rec("r_"+j,j,u,st,op,bid)
            h.att("j_win")
            with closing(h._connect()) as c,c: h._gemini_fail_closed_running_jobs(c)
            eq((h.row("j_post")["status"],h.recs("j_post")[0]["state"],h.row("j_mal")["status"],h.recs("j_mal")[0]["state"]),("failed","OUTCOME_UNKNOWN","failed","OUTCOME_UNKNOWN"))
            eq((h.row("j_win")["status"],h.row("j_win")["phase"],h.row("j_win")["resolved_account"]),("running","harvesting","gemini"))
            with closing(h._connect()) as c:
                eq(c.execute("SELECT state FROM chatgpt_session_send_attempts WHERE job_id='j_win'").fetchone()["state"],"SUBMITTED")
                self.assertTrue(h._gemini_is_recovery_blocked(c,"j_win"))
            h.probe("j_win"); eq((h.row("j_win")["status"],sum(1 for p,_ in seen if p=="/send")),("succeeded",0))
    def test_09_gemini_parallel_dedup(self):
        with _env(lambda p, b, n: (200, {"ok": True})) as (h, _, _):
            out = []; h._exec = type("_E", (), {"submit": lambda _s, fn, k, r: out.append((k, r["job_id"]))})()
            h._dispatch_due_harvests([{"job_id": "g1", "resolved_account": "gemini"}, {"job_id": "g1", "resolved_account": "gemini"}, {"job_id": "g2", "resolved_account": "gemini"}])
            self.assertEqual(out, [("__no_account__:g1", "g1"), ("__no_account__:g2", "g2")])
    def test_11_in_flight_gemini_job_avoids_busy_poll(self):
        with _env(lambda p, b, n: (200, {"ok": True})) as (h, _, _):
            h._harvest_wakeup, h.execution_mode = threading.Event(), "gateway"
            h.job("g1", phase="harvesting"); h.sub("g1", "gemini:g1", _iso(-10))
            h._harvest_in_flight_accounts.add("__no_account__:g1")
            self.assertIsNone(h._query_next_harvest_due())
            self.assertEqual(h._compute_harvest_wait_seconds(), 1.0)
            due_g2, due_a1 = _iso(-5), _iso(-20)
            h.job("g2", phase="harvesting"); h.sub("g2", "gemini:g2", due_g2)
            h.job("a1", phase="harvesting")
            h.exec("UPDATE chatgpt_jobs SET phase='harvesting',resolved_account='acct1',harvest_after=? WHERE job_id='a1'", (due_a1,))
            h._harvest_in_flight_accounts.add("acct1")
            self.assertEqual(h._query_next_harvest_due(), due_g2)
            self.assertEqual(h._compute_harvest_wait_seconds(), 0.05)
    def test_10_send_attempt_arms_before_send_and_transitions_on_error(self):
        eq = self.assertEqual
        st = lambda h, j: h.q1("SELECT state FROM chatgpt_session_send_attempts WHERE job_id=?", (j,))["state"]
        seed = lambda h, u: (h.job("seed_"+u[-4:], "session.create"), h.rec("rs_"+u[-4:], "seed_"+u[-4:], u, "SUBMITTED", "session.create", "g1"))
        with _env(lambda p, b, n: (200, {"ok": True, "status": "running", "conv": "g1", "prevModelCount": 0})) as (h, u, _):
            seed(h, u); h.att("js1", "PREPARED")
            res = h._maybe_dispatch_gemini(h.job("js1", "session.send", conv="gemini:g1", prompt="p1"))
            eq((res["_harvest_pending"], st(h, "js1")), (True, "DISPATCH_ARMED"))
        with _env(lambda p, b, n: (503, {"ok": False, "errorCode": "GEMINI_EDITOR_BLOCKED", "pre_submit": True, "retryable": True})) as (h, u, _):
            seed(h, u); h.att("js2", "PREPARED")
            with self.assertRaises(gd.SessionOpsError):
                h._maybe_dispatch_gemini(h.job("js2", "session.send", conv="gemini:g1", prompt="p2"))
            eq(st(h, "js2"), "NOT_SUBMITTED")
            j3 = h.job("js3", "session.send", conv="gemini:g1", prompt="p3"); h.att("js3", "DISPATCH_ARMED")
            self.assertIsNone(h._gemini_handle_bridge_error(gd.GeminiBridgeError("X", "m", pre_submit=True, retryable=True), j3, "gemini", "gemini_first", [None], [None]))
            eq(st(h, "js3"), "PREPARED")
        with _env(lambda p, b, n: (502, {"ok": False, "errorCode": "BRIDGE_ACTION_TIMEOUT"})) as (h, u, _):
            seed(h, u); h.att("js4", "PREPARED")
            with self.assertRaises(gd.SessionOpsError):
                h._maybe_dispatch_gemini(h.job("js4", "session.send", conv="gemini:g1", prompt="p4"))
            eq(st(h, "js4"), "OUTCOME_UNKNOWN")
if __name__ == "__main__": unittest.main()
