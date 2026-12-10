import io,tempfile,threading as th,types,unittest,uuid
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError as HE,URLError as UE
from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient as C,SessionOpsError as E
from src.session_ops.direct_client_pkg import gemini_bridge_runner as g
from src.session_ops.mcp_server_pkg import schemas as sc,tool_handlers_sessions_events as thse

G,OU,NS,PS,CR="https://gemini.google.com","OUTCOME_UNKNOWN","NOT_SUBMITTED","POST_STARTED","create_receipts"
U1,U2,KW="http://127.0.0.1:3391","http://127.0.0.1:3392",dict(tenant_id="t1",principal_id="p1")
po,uu=mock.patch.object,lambda:str(uuid.uuid4())
pg,ps=lambda *a,**k:po(g,*a,**k),lambda **k:po(g,"_send_with_retry",**k)
_R=lambda r="ok":dict(url=f"{G}/app/c42",tabId=7,reply=r,turns=[])
_H=lambda f=None:pg("check_gemini_bridge_health",**(dict(side_effect=f) if f else dict(return_value={"bridge_url":U2})))
_S=lambda r="ok":ps(return_value=_R(r))
def _cli(p):(p/"a").mkdir(exist_ok=1);c=C(p/"s.db",repository_root=Path(__file__).parents[1],accounts_dir=p/"a",runtime_dir=p/"r");c._executor=None;return c
_st=lambda c,j,t="send_attempts":c._connect().execute(f"SELECT state FROM chatgpt_session_{t} WHERE job_id=?",(j,)).fetchone()[0]
_es=lambda c,i,p,a="auto",**k:c.enqueue(**(k or KW),operation="session.send",arguments=dict(account=a,conversation_id=i,prompt=p),idempotency_key=uu())
_ec=lambda c,p="hi",ik=None:c.enqueue(**KW,operation="session.create",arguments=dict(provider="gemini",prompt=p),idempotency_key=ik or uu())
_go=lambda c,j:c._run_operation(c._claim_job(j))
_rc=lambda c,j,p:g.run_gemini_session_create(c,{"job_id":j},**KW,prompt_text=p)
_rs=lambda c,j,i,p,**k:g.run_gemini_session_send(c,{"job_id":j},**(k or KW),conversation_id=i,prompt_text=p)
def _ex(f):
 try:f()
 except E as e:return e
 raise AssertionError

class TestGemini(unittest.TestCase):
 def setUp(self):self.td=tempfile.TemporaryDirectory();self.tp=Path(self.td.name);self.cl=_cli(self.tp)
 def tearDown(self):self.cl.stop();self.td.cleanup()
 def _re(self):self.cl.stop();self.cl=_cli(self.tp);return self.cl
 def _ou(self,c,j):
  x=c.get_job(job_id=j,**KW);assert x["status"]=="failed" and x["outcome_unknown"] and x["error"]["code"]==OU and not x["error"]["retryable"]
 def _cr(self,c,j):
  with ps(return_value=_R()),pg("_persist",side_effect=SystemExit),self.assertRaises(SystemExit):_go(c,j)

 def test_bridge_and_prompt(self):
  o=dict(ok=1,extensionConnected=1,clients=1);rs={U1:{**o,"instanceId":"i"},U2:{**o,"instanceId":"i"}}
  with pg("DEFAULT_GEMINI_BRIDGE_URLS",list(rs)),pg("_http_json",side_effect=lambda *a,**k:rs[k["base_url"]]):assert len(g.list_healthy_gemini_bridges())==1
  ov={U1:{**o,"instanceId":"a","idleClients":0},U2:{**o,"instanceId":"b","idleClients":2}}
  with pg("DEFAULT_GEMINI_BRIDGE_URLS",[U1,U2]),pg("_http_json",side_effect=lambda *a,**k:ov[k["base_url"]]):assert g._FB[0].endswith(":3393") and g.check_gemini_bridge_health()["bridge_url"]==U2
  with po(g.ureq,"urlopen",side_effect=HE("",502,"",{},io.BytesIO(b'{"error":"extension action"}'))):assert _ex(lambda:g._http_json("/s")).code=="TIMEOUT"
  b,sl=g._classify_bridge_error("","Send button"),[]
  with pg("_http_json",side_effect=[b,{"ok":1,"reply":"ok"}]),po(g.time,"sleep",side_effect=sl.append):assert g._send_with_retry(U2,{"prompt":"h"})["reply"]=="ok" and sl==[1.5]
  cl,sh=self.cl,[]
  with _H(lambda b=None:sh.append(b) or {"bridge_url":b or U2}):
   with _S():cid=_rc(cl,"j1","q1")["conversation_id"]
   with _S("r2"):_rs(cl,"j2",cid,"q2")
   assert sh==[None,U2]
   with cl._connect() as cn:cn.execute("UPDATE chatgpt_conversation_snapshots SET messages_json='{bad' WHERE conversation_id=?",(cid,))
   with _S():assert _ex(lambda:_rs(cl,"j3",cid,"q3")).code=="INTERNAL"
  with po(cl,"_active_accounts",return_value=["a1"]):
   assert _es(cl,cid,"n")["status"]=="queued" and _ex(lambda:_es(cl,cid,"x","a1")).code=="CONFLICT" and _ex(lambda:_es(cl,cid,"x",tenant_id="t2",principal_id="p1")).code=="NOT_FOUND"
  assert sc.TOOL_SCHEMAS["chatgpt.session.create"]["properties"]["provider"]["enum"]==["chatgpt","gemini"]
  enq,N,db=[],types.SimpleNamespace,cl.database_path
  sv=N(store=N(database_path=db),memory_adapter_command=["m"],memory_capability_enabled=0,_session_ops=lambda:N(database_path=db,enqueue=lambda **k:enq.append(k) or {}),_run_db=lambda f,**k:None if f.__name__=="validate_work_item_link" else f(),_memory_client=lambda t:N(retrieve=lambda **k:N(entries=[N(work_item_id="w1",content="ctx")])))
  with po(thse,"_facade_attr",side_effect=lambda n,d:(lambda r,o:r) if n=="_project_job_submission" else d):
   thse.dispatch_session_event_tool(sv,"chatgpt.session.create",dict(account="auto",provider="gemini",prompt="MY_P",work_item_id="w1",idempotency_key="k1"),N(require=lambda s:None),N(**KW),request_id="r",request_session_id="",started=0,effective_deadline=1e18)
  assert "ctx" in enq[0]["arguments"]["prompt"] and "MY_P" in enq[0]["arguments"]["prompt"]

 def test_serial_fail_closed(self):
  cl,e1,e2,ev,ac=self.cl,th.Event(),th.Event(),[],[]
  with _H():
   with _S():cid=_rc(cl,"j1","q1")["conversation_id"]
   def fs(_u,b):
    p=b["prompt"];ev.append("+"+p);ac.append(p);assert len(ac)==1
    if p=="A":e1.set();assert e2.wait(5)
    ac.remove(p);ev.append("-"+p);return _R(p)
   with ps(side_effect=fs):
    t1,t2=(th.Thread(target=_rs,args=(cl,f"j{x}",cid,x)) for x in "AB")
    t1.start();assert e1.wait(5);t2.start();th.Event().wait(0.08);assert ev==["+A"];e2.set();t1.join(5);t2.join(5)
   assert ev==["+A","-A","+B","-B"] and _ex(lambda:_rs(cl,"x",cid,"x",tenant_id="t2",principal_id="p1")).code=="PERMISSION_DENIED"
   jid=_es(cl,cid,"1")["job_id"];self._cr(cl,jid);assert _st(cl,jid)=="DISPATCH_ARMED";cl2=self._re();self._ou(cl2,jid)
   jp,ju=(_es(cl2,cid,x)["job_id"] for x in "23")
   with ps(side_effect=g._classify_bridge_error("EXTENSION_DISCONNECTED","d")):_ex(lambda:_go(cl2,jp))
   with po(g.ureq,"urlopen",side_effect=UE("r")):assert not _ex(lambda:_go(cl2,ju)).retryable
   assert (_st(cl2,jp),_st(cl2,ju))==(NS,OU)
   ik=uu();jh,j1,jc=(_ec(cl2,x,ik if x=="1" else None)["job_id"] for x in "012")
   with _H(E("DEPENDENCY_UNAVAILABLE","d",retryable=True)):cl2._execute_job(jh)
   assert _st(cl2,jh,CR)==NS
   with po(g.ureq,"urlopen",side_effect=UE("t")):cl2._execute_job(j1)
   self._ou(cl2,j1);assert _st(cl2,j1,CR)==OU and _ec(cl2,"1",ik)["status"]=="failed"
   self._cr(cl2,jc);assert _st(cl2,jc,CR)==PS;cl3=self._re()
   for x in (j1,jc):self._ou(cl3,x);assert _st(cl3,x,CR)==OU
   jf=_ec(cl3,"3")["job_id"]
   with po(cl3,"_auto_link_work_item_locked",return_value={"linked":True,"work_item_id":"w1"}) as ml,_S():cl3._execute_job(jf)
   assert _st(cl3,jf,CR)=="FINALIZED" and ml.call_count==1 and cl3.get_job(job_id=jf,**KW)["result"]["work_item_link"]["linked"]
   jcp=_ec(cl3,"pre")["job_id"]
   with ps(side_effect=g._classify_bridge_error("EXTENSION_DISCONNECTED","d")):cl3._execute_job(jcp)
   self._ou(cl3,jcp);assert _st(cl3,jcp,CR)==OU
