from __future__ import annotations
import asyncio,hashlib,json,os,sqlite3,subprocess,sys,threading,urllib.error
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory as TD
from types import SimpleNamespace as NS
from unittest import TestCase,mock
from src.session_ops.deployment_asgi import DeploymentASGI
from src.session_ops.direct_client_pkg.gemini_schema import ensure_channel_dispatch_schema
from tools import verify_so_mcp_rollout as M

R,J="channel_dispatch_receipts","chatgpt_jobs"
NEW,OLD="2099-01-01T00:00:00Z","2020-01-01T00:00:00Z"
SVC="/system.slice/so-mcp-worker.service"
FE="src.session_ops.chatgpt_direct_client.ChatGPTDirectClient.from_env"
INS=f"INSERT INTO {R}"

def _db(p,alter=True,jobs=True):
 c=sqlite3.connect(str(p))
 if jobs:c.execute(f"CREATE TABLE {J}(job_id TEXT PRIMARY KEY,status TEXT NOT NULL,created_at TEXT NOT NULL)")
 else:c.execute("PRAGMA foreign_keys=OFF")
 ensure_channel_dispatch_schema(c,allow_alter=alter and jobs)
 return c

def _rec(c,rid,jid,state="FINALIZED",**kw):
 v=dict(receipt_id=rid,job_id=jid,attempt_seq=1,tenant_id="t",principal_id="p",operation="session.create",requested_provider="gemini",routing_policy="gemini_first",resolved_provider="gemini",state=state,created_at=NEW,updated_at=NEW)
 v.update(kw);cols=tuple(v)
 c.execute(f"{INS}({','.join(cols)}) VALUES({','.join('?' for _ in cols)})",tuple(v.values()))

def _rz(w):
 a=DeploymentASGI(lambda *_:None,issuer="https://i.test",audience="https://m.test/mcp",readiness_snapshot=lambda:{"role":"gateway","store":{"outbox":{}},"worker":w})
 b=[]
 async def send(m):
  if m.get("type")=="http.response.body":b.append(m.get("body",b""))
 asyncio.run(a({"type":"http","method":"GET","path":"/readyz"},lambda:None,send))
 return json.loads(b"".join(b).decode())

def _aud(p,**kw):return M.audit_business_cycle_receipts(p,**{"journal_lines":["ok"],**kw})
def _job(c,jid="j",st="queued",ch="chatgpt",ts=OLD):
 c.execute(f"INSERT INTO {J}(job_id,status,target_channel,created_at) VALUES(?,?,?,?)",(jid,st,ch,ts))

def _final(c,rid,jid,arch,**kw):
 d=arch.read_bytes()
 v=dict(conversation_id="cid",archive_path=str(arch),archive_sha256=hashlib.sha256(d).hexdigest(),archive_size=len(d))
 v.update(kw);_rec(c,rid,jid,**v)

class RolloutVerifierTestCase(TestCase):
 def test_busy_restart_cgroup_drain(self):
  with TD() as t:
   cg,pr=Path(t)/"cg",Path(t)/"proc";d=cg/"system.slice"/"so-mcp-worker.service"
   d.mkdir(parents=True);pr.mkdir()
   kw=dict(cgroup_root=str(cg),proc_root=str(pr),sleep_fn=lambda _:None)
   def run(**over):
    return M.check_busy_restart_cgroup_drain(readyz_fn=lambda _:{"status":"ready"},timeout_sec=1.0,**kw,**over)
   (cg/"cgroup.procs").write_text("1\n")
   for rel in ("","/","/../etc"):
    r=run(systemctl_show_fn=lambda _:(1001,rel),restart_fn=lambda _:None)
    self.assertEqual(r["error"],"invalid_control_group");self.assertFalse(r["ok"])
   st={"pid":1001}
   def arm(ps):
    (d/"cgroup.procs").write_text(ps)
    for p in ("1001","1002"):(pr/p).mkdir(exist_ok=True)
    st["pid"]=1001
   arm("1001\n")
   called=[]
   def fail(u):called.append(u);raise RuntimeError("restart failed")
   bad=run(unit="u",systemctl_show_fn=lambda _:(1001,SVC),restart_fn=fail)
   self.assertEqual(called,["u"])
   self.assertFalse(bad["ok"]);self.assertEqual(bad["error"],"restart_failed")
   with mock.patch.object(M,"check_busy_restart_cgroup_drain",return_value=bad):
    self.assertEqual(M.main(["--check-cgroup-restart","--mode","none"]),21)
   def rst(_):
    (d/"cgroup.procs").write_text("2001\n")
    for p in ("1001","1002"):(pr/p).rmdir()
    st["pid"]=2001
   kw.update(systemctl_show_fn=lambda _:(st["pid"],SVC),restart_fn=rst)
   ready=_rz({"present":True,"stale":False,"pid":2001})
   self.assertEqual(ready["events"]["worker"]["pid"],2001)
   arm("1001\n1002\n")
   self.assertTrue(M.check_busy_restart_cgroup_drain(readyz_fn=lambda _:ready,timeout_sec=5.0,**kw)["ok"])
   arm("1001\n")
   calls=iter([(1001,SVC),RuntimeError("tmp"),(2001,SVC)])
   def transient(_):
    v=next(calls)
    if isinstance(v,Exception):raise v
    return v
   self.assertTrue(M.check_busy_restart_cgroup_drain(readyz_fn=lambda _:ready,timeout_sec=5.0,systemctl_show_fn=transient,**{k:v for k,v in kw.items() if k!="systemctl_show_fn"})["ok"])
   for label,bad in (("stale",_rz({"present":True,"stale":True,"pid":2001})),("pid",_rz({"present":True,"stale":False,"pid":9999})),("missing",{"status":"ready","events":{"enabled":True}})):
    arm("1001\n")
    self.assertFalse(M.check_busy_restart_cgroup_drain(readyz_fn=lambda _,p=bad:p,timeout_sec=1.0,**kw)["ok"],label)

 def test_systemctl_show_blank(self):
  with mock.patch.object(M.subprocess,"run",return_value=NS(stdout="0\n\n",returncode=0)):
   self.assertEqual(M._systemctl_show("u"),(0,""))

 def test_audit_and_isolation(self):
  with TD() as t:
   root=Path(t);db,arch=root/"w.sqlite3",root/"r.md";arch.write_bytes(b"ok")
   c=_db(db);_job(c,"j0");c.commit()
   self.assertFalse(_aud(db)["ok"])  # zero traffic must never report healthy
   self.assertFalse(_aud(db,min_finalized_receipts=0)["ok"])
   with self.assertRaises(sqlite3.IntegrityError):
    c.execute(f"{INS}(receipt_id,job_id,state) VALUES('x','j0','FAILED')")
   c.close()
   for rid,st,ts in (("u","OUTCOME_UNKNOWN",NEW),("n","NOT_SUBMITTED",NEW),("p","POST_STARTED",OLD)):
    p=root/f"{rid}.sqlite3";cn=_db(p);_job(cn);_rec(cn,rid,"j",st,created_at=ts);cn.commit();cn.close()
    self.assertFalse(_aud(p)["ok"],st)
   p=root/"final.sqlite3";c=_db(p);_job(c,"j1");_final(c,"r1","j1",arch);c.commit()
   self.assertTrue(_aud(p)["ok"])
   self.assertFalse(_aud(p,journal_lines=["Traceback (most recent call last):"])["ok"])
   _job(c,"jg","running","gemini");c.commit()
   self.assertFalse(_aud(p)["ok"]);c.close()
   p=root/"fallback.sqlite3";c=_db(p);_job(c);_final(c,"fallback","j",arch,fallback_from_provider="gemini");c.commit();c.close()
   self.assertFalse(_aud(p)["ok"])
   self.assertTrue(_aud(p,allow_full_fallback=True)["ok"])
   for rid,change in (("missing","missing"),("digest","digest"),("empty","empty")):
    p,a=root/f"{rid}.sqlite3",root/f"{rid}.md";a.write_bytes(b"ok")
    c=_db(p);_job(c);_final(c,rid,"j",a,**({"archive_sha256":"0"*64} if change=="digest" else {}));c.commit();c.close()
    if change=="missing":a.unlink()
    elif change=="empty":a.write_bytes(b"")
    self.assertFalse(_aud(p)["ok"],rid)

 def test_legacy_ws_rejected(self):
  with TD() as t:
   db,a=Path(t)/"old.sqlite3",Path(t)/"r.md"
   a.write_bytes(b"ok");sha=hashlib.sha256(b"ok").hexdigest()
   zero=Path(t)/"zero.md";zero.write_bytes(b"")
   with sqlite3.connect(str(db)) as c:
    c.execute(f"CREATE TABLE {R}(receipt_id TEXT PRIMARY KEY,job_id TEXT,routing_policy TEXT,state TEXT,conversation_id TEXT,archive_path TEXT,archive_sha256 TEXT,archive_size INTEGER,fallback_from_provider TEXT,created_at TEXT)")
    c.execute(f"{INS} VALUES('r_ws','j1','gemini_only','FINALIZED','   ',?,?,2,NULL,?)",(str(a),sha,NEW))
    c.execute(f"{INS} VALUES('r_zero','j2','gemini_only','FINALIZED','cid',?,?,0,NULL,?)",(str(zero),hashlib.sha256(b"").hexdigest(),NEW))
   r=_aud(db)
   self.assertFalse(r["ok"])
   self.assertTrue(any("incomplete FINALIZED r_ws" in i for i in r["issues"]),r)

 def test_missing_channel_jobs(self):
  with TD() as t:
   for name,jobs,key in (("a.sqlite3",True,"target_channel"),("b.sqlite3",False,J)):
    p=Path(t)/name;c=_db(p,alter=False,jobs=jobs)
    if jobs:c.execute(f"INSERT INTO {J}(job_id,status,created_at) VALUES('o','queued',?)",(OLD,))
    arch=Path(t)/"receipt.md";arch.write_bytes(b"ok");_final(c,"r","j",arch,routing_policy="gemini_only")
    c.commit();c.close();r=_aud(p)
    self.assertTrue(r["ok"] and any(key in n for n in r["notes"]),r)

 def test_fetch_readyz_rejects_bad_urls(self):
  with self.assertRaises(ValueError):M._fetch_readyz("file:///etc/passwd")
  class H(BaseHTTPRequestHandler):
   def do_GET(self):
    self.send_response(302);self.send_header("Location","/readyz");self.end_headers()
   def log_message(self,*_):pass
  s=ThreadingHTTPServer(("127.0.0.1",0),H)
  th=threading.Thread(target=s.serve_forever);th.start()
  try:
   with self.assertRaises(urllib.error.HTTPError):M._fetch_readyz(f"http://127.0.0.1:{s.server_port}/readyz")
  finally:s.shutdown();th.join();s.server_close()

 @__import__("unittest").skipUnless(hasattr(os,"geteuid"),"POSIX euid required")
 def test_probe_euid_umask_guard(self):
  with TD() as t:
   db=Path(t)/"w.sqlite3";db.write_bytes(b"")
   old=os.umask(0o022)
   try:
    res=M.run_probe_verification(db,geteuid_fn=lambda:os.geteuid()+1)
    ap=os.umask(old)
   finally:os.umask(old)
   self.assertEqual((res["ok"],res["error"],ap),(False,"euid_mismatch",0o077))
   for link in (Path(t)/"existing-link",Path(t)/"dangling-link"):
    link.symlink_to(db if link.name=="existing-link" else Path(t)/"missing.sqlite3")
    r=M._verify_probe_euid_matches_db_owner(link,geteuid_fn=os.geteuid)
    self.assertFalse(r["ok"]);self.assertEqual(r["error"],"symlink_not_allowed")
   with mock.patch("os.geteuid",return_value=os.geteuid()+1),mock.patch.object(M,"check_busy_restart_cgroup_drain") as md:
    self.assertEqual(M.main(["--db",str(db),"--check-cgroup-restart","--mode","probe"]),M.EXIT_RECEIPT_AUDIT_FAILED)
    md.assert_not_called()

 def test_probe_cap_paths(self):
  with TD() as t:
   db,a=Path(t)/"w.sqlite3",Path(t)/"p.md";c=_db(db,jobs=False)
   uf=lambda:os.lstat(db).st_uid
   def run(cli):
    cli.stop=mock.Mock()
    with mock.patch(FE,return_value=cli):out=M.run_probe_verification(db,geteuid_fn=uf)
    cli.stop.assert_called_once()
    return out
   unw=NS(enqueue=mock.Mock(),get_job=mock.Mock());res=run(unw)
   self.assertEqual((res["ok"],res["error"]),(False,"gemini_runtime_not_enabled"))
   unw.enqueue.assert_not_called()
   cap={}
   def enq(**kw):
    nonce=kw["arguments"]["prompt"].split("token ")[1].split(" ")[0]
    data=f"reply {nonce}".encode();a.write_bytes(data);sha=hashlib.sha256(data).hexdigest()
    _rec(c,"cdr_p","cgj_p",conversation_id="cid_p",archive_path=str(a),archive_sha256=sha,archive_size=len(data));c.commit();cap["sha"]=sha
    return {"job_id":"cgj_p"}
   ok=run(NS(_gemini_config=NS(enabled=True),enqueue=enq,get_job=lambda **_:{"status":"succeeded","result":{"archive_path":str(a),"archive_sha256":cap["sha"],"node_url":"http://127.0.0.1:3394"}}))
   self.assertTrue(ok["ok"] and ok["receipt_id"]=="cdr_p",ok)
   self.assertFalse(run(NS(_gemini_router=object(),enqueue=lambda **_:{"job_id":"cgj_f"},get_job=lambda **_:{"status":"failed","error":"boom"}))["ok"])
   c.close()


 def test_pid_exists_tracks_real_child_exit(self):
  child=subprocess.Popen([sys.executable,"-c","import time; time.sleep(30)"])
  try:self.assertTrue(M.pid_exists(child.pid))
  finally:child.terminate();child.wait(timeout=5)
  self.assertFalse(M.pid_exists(child.pid))

 def test_rollout_numeric_limits_reject_nonfinite_and_unbounded_values(self):
  for value in ("nan","inf","-inf","301"):
   with self.assertRaises(SystemExit):M.main(["--mode","none","--restart-timeout-sec",value])
  for env,value in (("SO_MCP_ROLLOUT_RESTART_TIMEOUT_SEC","NaN"),("SO_MCP_ROLLOUT_RESTART_TIMEOUT_SEC","301"),("SO_MCP_ROLLOUT_PROBE_TIMEOUT_SEC","Inf"),("SO_MCP_ROLLOUT_WINDOW_MINUTES","1441"),("SO_MCP_ROLLOUT_STALE_JOB_SECONDS","86401"),("SO_MCP_ROLLOUT_MIN_FINALIZED_RECEIPTS","100001")):
   with mock.patch.dict(os.environ,{env:value}):
    with self.assertRaises(SystemExit):M.main(["--mode","none"])
  with self.assertRaises(ValueError):M.check_busy_restart_cgroup_drain(timeout_sec=float("inf"))
  with self.assertRaises(ValueError):M.run_probe_verification(Path("unused"),timeout_sec=601)
  with self.assertRaises(ValueError):M.audit_business_cycle_receipts(Path("unused"),window_minutes=1441)

 def test_main_mode_none(self):
  with mock.patch.object(M,"check_busy_restart_cgroup_drain",return_value={"ok":True,"old_main_pid":100,"new_main_pid":200}) as md,mock.patch.object(M,"run_probe_verification") as mp:
   self.assertEqual(M.main(["--check-cgroup-restart","--mode","none"]),0)
  md.assert_called_once();mp.assert_not_called()
  with mock.patch.object(M,"check_busy_restart_cgroup_drain",return_value={"ok":False,"error":"restart_failed"}):
   self.assertEqual(M.main(["--check-cgroup-restart","--mode","none"]),M.EXIT_CGROUP_DRAIN_FAILED)
