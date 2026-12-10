"""Tests for Gemini bridge runner (#450)."""
import importlib,io,json,os,threading as th,uuid
from pathlib import Path
from unittest import mock
from urllib import error as uerr
import pytest
from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient as Cli,SessionOpsError as SOE
from src.session_ops.direct_client_pkg import gemini_bridge_runner as gbr
from src.session_ops.mcp_server_pkg import schemas

G,OU,U1,U2,U9="https://gemini.google.com","OUTCOME_UNKNOWN","http://127.0.0.1:3391","http://127.0.0.1:3392","http://127.0.0.1:3399"
po,KW,R=mock.patch.object,dict(tenant_id="t1",principal_id="p1"),pytest.raises
pg,ps=lambda *a,**k:po(gbr,*a,**k),lambda **k:po(gbr,"_send_with_retry",**k)
_H=lambda:pg("check_gemini_bridge_health",return_value={"bridge_url":U2})
_R=lambda rep="ok",ts=None,**k:{"url":f"{G}/app/c42","tabId":7,"reply":rep,"turns":[] if ts is None else ts,**k}
_crt=lambda c,j,p,**kw:gbr.run_gemini_session_create(c,{"job_id":j},**(kw or KW),prompt_text=p)
_snd=lambda c,j,cid,p,**kw:gbr.run_gemini_session_send(c,{"job_id":j},**(kw or KW),conversation_id=cid,prompt_text=p)
def _cli(p):(p/"a").mkdir(exist_ok=True);c=Cli(p/"s.db",repository_root=Path(__file__).resolve().parents[1],accounts_dir=p/"a",runtime_dir=p/"r");c._executor=None;return c
@pytest.fixture
def cl(tmp_path):
  c=_cli(tmp_path)
  try:yield c
  finally:c.stop()
def _q(c,s,a):
  with c._connect() as cn:return cn.execute(s,(a,)).fetchone()[0]
_raw=lambda c,cid:_q(c,"SELECT messages_json FROM chatgpt_conversation_snapshots WHERE conversation_id=?",cid)
_ms=lambda c,cid:json.loads(_raw(c,cid))
_st=lambda c,j:_q(c,"SELECT state FROM chatgpt_session_send_attempts WHERE job_id=?",j)
_enq=lambda c,cid,pr,ik=None,acct="auto",**kw:c.enqueue(**(kw or KW),operation="session.send",arguments=dict(account=acct,conversation_id=cid,prompt=pr),idempotency_key=ik or str(uuid.uuid4()))
def _seed(c):
  with _H(),ps(return_value=_R("r1",[{"role":"user","text":"q1"},{"role":"model","text":"r1"}],account="u@e")):return _crt(c,"j1","q1")["conversation_id"]

def test_urls_dedup_and_errors():
  pb=gbr._parse_bridge_urls;assert pb("")==pb(" , ")==list(gbr._FALLBACK_URLS)
  with mock.patch.dict(os.environ,{"GEMINI_BRIDGE_URLS":" "}):assert importlib.reload(gbr).DEFAULT_GEMINI_BRIDGE_URL==gbr._FALLBACK_URLS[0]
  ok={"ok":1,"extensionConnected":1,"clients":1};rs={U1:{**ok,"instanceId":"i1","port":1},U9:{**ok,"instanceId":"i1","port":9},"http://a:2":{**ok,"port":2},"http://b:2":{**ok,"port":2}}
  with pg("DEFAULT_GEMINI_BRIDGE_URLS",list(rs)),pg("_http_json",side_effect=lambda p,timeout,base_url:rs[base_url]):assert [n["bridge_url"] for n in gbr.list_healthy_gemini_bridges()]==[U1,"http://a:2","http://b:2"]
  e=uerr.HTTPError("http://x/send",502,"BG",{},io.BytesIO(b'{"error":"Timeout waiting for Extension Action"}'))
  with po(gbr.ureq,"urlopen",side_effect=e),R(SOE) as ei:gbr._http_json("/send",method="POST",body={"prompt":"hi"})
  assert (ei.value.code,ei.value.retryable)==("TIMEOUT",False) and "[BRIDGE_ACTION_TIMEOUT]" in str(ei.value)
  cb=gbr._classify_bridge_error;btn,rep=cb("","Send button not found or remained disabled"),cb("","Timed out waiting for Gemini reply")
  assert (btn.code,btn.retryable)==("TRANSIENT_FAILURE",True) and (rep.code,rep.retryable)==("TIMEOUT",False) and cb("","No tab with id: 9").code=="NOT_FOUND"
  sl=[]
  with pg("_http_json",side_effect=[btn,btn,{"ok":1,"reply":"ok"}]),po(gbr.time,"sleep",side_effect=sl.append):assert gbr._send_with_retry(U2,{"prompt":"hi"})["reply"]=="ok" and sl==[1.5,3.0]
  with pg("_http_json",side_effect=[rep,{"ok":1,"uiVariant":"neon","turns":[1],"isGenerating":1,"errorBanner":"quota"}]),R(SOE) as ti:gbr._send_with_retry(U2,{"prompt":"hi","conv":"c1"})
  assert not ti.value.retryable and "ui=neon" in str(ti.value) and "errorBanner=quota" in str(ti.value)

def test_affinity_corrupt_admission_and_schemas(cl):
  eg=gbr._extract_gemini_conv_id;assert "tab-None" not in eg(f"{G}/",None) and eg(f"{G}/app/a1",9)=="a1"
  sh=[]
  with pg("check_gemini_bridge_health",side_effect=lambda b=None:sh.append(b) or {"bridge_url":b or U2}):
    with ps(return_value=_R("r1",[{"role":"user","text":"q1"},{"role":"model","text":"r1"}],account="u@e")):cid=_crt(cl,"j1","q1")["conversation_id"]
    with ps(return_value=_R("r2")):_snd(cl,"j2",cid,"q2")
    assert sh==[None,U2] and len(_ms(cl,cid))==4
    with cl._connect() as cn:cn.execute("UPDATE chatgpt_conversation_snapshots SET messages_json='{bad' WHERE conversation_id=?",(cid,));cn.commit()
    with ps(return_value=_R("r3")),R(SOE) as ce:_snd(cl,"j3",cid,"q3")
    assert ce.value.code=="INTERNAL" and _raw(cl,cid)=="{bad"
  with po(cl,"_active_accounts",return_value=["acct1"]):
    assert _enq(cl,cid,"n")["status"]=="queued"
    for t,p,a,c in (("t2","p1","auto","NOT_FOUND"),("t1","p2","auto","NOT_FOUND"),("t1","p1","acct1","CONFLICT")):
      with R(SOE) as x:_enq(cl,cid,"x",acct=a,tenant_id=t,principal_id=p)
      assert x.value.code==c
  S,PR=schemas.TOOL_SCHEMAS,"properties";assert S["chatgpt.session.create"][PR]["provider"]["enum"]==S["chatgpt.session.send"][PR]["provider"]["enum"]==["chatgpt","gemini"] and "prompt" in S["chatgpt.session.create"][PR]

def test_send_serialization_and_isolation(cl):
  cid,ent,rel,ev,act,errs=_seed(cl),th.Event(),th.Event(),[],[],[]
  def fs(_u,b):
    p=b["prompt"];ev.append(f"+{p}");act.append(p);assert len(act)==1
    if p=="pA":ent.set();assert rel.wait(5)
    act.remove(p);ev.append(f"-{p}");return _R(f"r:{p}")
  with _H():
    with ps(side_effect=fs):
      def go(j,p):
        try:_snd(cl,j,cid,p)
        except BaseException as e:errs.append(e)
      t1,t2=th.Thread(target=go,args=("ja","pA")),th.Thread(target=go,args=("jb","pB"))
      t1.start();assert ent.wait(5);t2.start();th.Event().wait(0.08);assert ev==["+pA"]
      rel.set();t1.join(5);t2.join(5)
    assert not errs and ev==["+pA","-pA","+pB","-pB"] and [m["content"] for m in _ms(cl,cid)]==["q1","r1","pA","r:pA","pB","r:pB"]
    n,e2=[0],[]
    with ps(side_effect=lambda *a:n.__setitem__(0,n[0]+1)):
      def atk(t,p):
        try:_snd(cl,f"x{t}{p}",cid,"x",tenant_id=t,principal_id=p)
        except SOE as e:e2.append(e.code)
      ts=[th.Thread(target=atk,args=x) for x in (("t2","p1"),("t1","p2"),("t2","p2"))]
      for t in ts:t.start()
      for t in ts:t.join(5)
    assert n[0]==0 and e2==["PERMISSION_DENIED"]*3 and len(_ms(cl,cid))==6
    with ps(return_value=_R("r1")):assert _crt(cl,"jx","q",tenant_id="t2",principal_id="p1")["conversation_id"]!=cid

def test_crash_recovery_fail_closed(tmp_path):
  cl=_cli(tmp_path);cid,calls,ik=_seed(cl),[0],str(uuid.uuid4());jid=_enq(cl,cid,"once",ik)["job_id"]
  with _H(),ps(side_effect=lambda *a:calls.__setitem__(0,calls[0]+1) or _R()),pg("_persist",side_effect=SystemExit("boom")):
    with R(SystemExit):cl._run_operation(cl._claim_job(jid))
  assert _st(cl,jid)=="DISPATCH_ARMED" and calls[0]==1;cl.stop()
  cl2=_cli(tmp_path)
  try:
    j2=cl2.get_job(job_id=jid,**KW)
    assert j2["status"]=="failed" and j2["outcome_unknown"] and j2["error"]["code"]==OU and not j2["error"]["retryable"]
    assert _enq(cl2,cid,"once",ik)["status"]=="failed" and cl2._claim_job(jid) is None and calls[0]==1
    jp,jb=_enq(cl2,cid,"pre")["job_id"],_enq(cl2,cid,"bad")["job_id"]
    with _H():
      with ps(side_effect=gbr._classify_bridge_error("EXTENSION_DISCONNECTED","d")),R(SOE):cl2._run_operation(cl2._claim_job(jp))
      with ps(return_value=_R("r",["bad"])),R(SOE) as be:cl2._run_operation(cl2._claim_job(jb))
    assert _st(cl2,jp)=="NOT_SUBMITTED" and _st(cl2,jb)==OU and be.value.code==OU and not be.value.retryable
  finally:cl2.stop()
