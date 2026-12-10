import tempfile as tf,threading as th,types,unittest,uuid
from pathlib import Path;from unittest import mock;from urllib.error import URLError as UE
from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient as C,SessionOpsError as E
from src.session_ops.direct_client_pkg import gemini_bridge_runner as g
from src.session_ops.mcp_server_pkg import tool_handlers_sessions_events as thse
G,OU,NS,PS,CR,BU,CI,JI,DU,ED,ST,FL,QD,PR,ER,RT,OK="https://gemini.google.com","OUTCOME_UNKNOWN","NOT_SUBMITTED","POST_STARTED","create_receipts","bridge_url","conversation_id","job_id","DEPENDENCY_UNAVAILABLE","EXTENSION_DISCONNECTED","status","failed","queued","prompt","error","retryable","outcome_unknown"
U1,U2,U3,KW="http://127.0.0.1:3391","http://127.0.0.1:3392","http://127.0.0.1:3393",dict(tenant_id="t1",principal_id="p1")
po,uu,cb=mock.patch.object,lambda:str(uuid.uuid4()),g._classify_bridge_error
pg,ps=lambda *a,**k:po(g,*a,**k),lambda **k:po(g,"_send_with_retry",**k)
_R=lambda r="ok":dict(url=f"{G}/app/c42",tabId=7,reply=r,turns=[])
_H,_S=lambda f=None:pg("check_gemini_bridge_health",**(dict(side_effect=f) if f else dict(return_value={BU:U2}))),lambda r="ok":ps(return_value=_R(r))
_cli=lambda p:((p/"a").mkdir(exist_ok=1),c:=C(p/"s.db",repository_root=Path(__file__).parents[1],accounts_dir=p/"a",runtime_dir=p/"r"),setattr(c,"_executor",None))[1]
_st,_j=lambda c,j,t="send_attempts":c._connect().execute(f"SELECT state FROM chatgpt_session_{t} WHERE {JI}=?",(j,)).fetchone()[0],lambda c,j:c.get_job(job_id=j,**KW)
_es=lambda c,i,p,a="auto",**k:c.enqueue(**(k or KW),operation="session.send",arguments={"account":a,CI:i,PR:p},idempotency_key=uu())
_ec=lambda c,p="hi",ik=None:c.enqueue(**KW,operation="session.create",arguments={"provider":"gemini",PR:p},idempotency_key=ik or uu())
_go,_rc,_rs=lambda c,j:c._run_operation(c._claim_job(j)),lambda c,j,p:g.run_gemini_session_create(c,{JI:j},**KW,prompt_text=p),lambda c,j,i,p,**k:g.run_gemini_session_send(c,{JI:j},**(k or KW),conversation_id=i,prompt_text=p)
def _ex(f):
 try:f()
 except E as e:return e
 raise AssertionError

class TestGemini(unittest.TestCase):
 def setUp(s):s.td=tf.TemporaryDirectory();s.tp=Path(s.td.name);s.cl=_cli(s.tp)
 def tearDown(s):s.cl.stop();s.td.cleanup()
 def _re(s):s.cl.stop();s.cl=_cli(s.tp);return s.cl
 def _ou(s,c,j):
  x=_j(c,j);assert x[ST]==FL and x[OK] and x[ER]["code"]==OU and not x[ER][RT]
 def _cr(s,c,j):
  with ps(return_value=_R()),pg("_persist",side_effect=SystemExit),s.assertRaises(SystemExit):_go(c,j)

 def test_gemini_end_to_end(s):
  o=dict(ok=1,extensionConnected=1,clients=1);ov={U1:{**o,"instanceId":"a","idleClients":0},U2:{**o,"instanceId":"a"},U3:{**o,"instanceId":"b","idleClients":2}}
  with pg("DEFAULT_GEMINI_BRIDGE_URLS",[U1,U2,U3]),pg("_http_json",side_effect=lambda *a,**k:ov[k["base_url"]]):
   assert len(g.list_healthy_gemini_bridges())==2 and g._FB[0].endswith(":3393") and g.check_gemini_bridge_health()[BU]==U3
  cl,e1,e2,ev=s.cl,th.Event(),th.Event(),[]
  enq,N=[],types.SimpleNamespace
  sv=N(store=N(database_path="x"),memory_adapter_command=["m"],memory_capability_enabled=0,_session_ops=lambda:N(database_path="x",enqueue=lambda **k:enq.append(k) or {}),_run_db=lambda f,**k:f() if k.get("mutation") else None,_memory_client=lambda t:N(retrieve=lambda **k:N(entries=[N(work_item_id="w1",content="ctx")])))
  with po(thse,"_facade_attr",side_effect=lambda n,d:(lambda r,o:r) if n=="_project_job_submission" else d):
   thse.dispatch_session_event_tool(sv,"chatgpt.session.create",{"account":"auto","provider":"gemini",PR:"MY_P","work_item_id":"w1","idempotency_key":"k1"},N(require=lambda s:None),N(**KW),request_id="r",request_session_id="",started=0,effective_deadline=1e18)
  assert "ctx" in enq[0]["arguments"][PR] and "MY_P" in enq[0]["arguments"][PR]
  with _H():
   with _S():cid=_rc(cl,"j1","q1")[CI]
   def fs(_u,b):
    p=b[PR];ev.append("+"+p)
    if p=="A":e1.set();assert e2.wait(5)
    ev.append("-"+p);return _R(p)
   with ps(side_effect=fs):
    t1,t2=(th.Thread(target=_rs,args=(cl,f"j{x}",cid,x)) for x in "AB")
    t1.start();assert e1.wait(5);t2.start();th.Event().wait(0.08);assert ev==["+A"];e2.set();t1.join(5);t2.join(5)
   assert ev==["+A","-A","+B","-B"] and _ex(lambda:_rs(cl,"x",cid,"x",tenant_id="t2",principal_id="p1")).code=="PERMISSION_DENIED"
   jid=_es(cl,cid,"1")[JI];s._cr(cl,jid);assert _st(cl,jid)=="DISPATCH_ARMED";cl2=s._re();s._ou(cl2,jid)
   jp,ju=(_es(cl2,cid,x)[JI] for x in "23")
   with ps(side_effect=cb(ED,"d")):_ex(lambda:_go(cl2,jp))
   with po(g.ureq,"urlopen",side_effect=UE("r")):assert not _ex(lambda:_go(cl2,ju)).retryable
   assert (_st(cl2,jp),_st(cl2,ju))==(NS,OU)
   ik,ik2=uu(),uu();jh,j1,jc=(_ec(cl2,x,ik if x=="1" else None)[JI] for x in "012")
   with _H(E(DU,"d",retryable=1)):cl2._execute_job(jh)
   assert _st(cl2,jh,CR)==NS
   with po(g.ureq,"urlopen",side_effect=UE("t")):cl2._execute_job(j1)
   s._ou(cl2,j1);assert _st(cl2,j1,CR)==OU and _ec(cl2,"1",ik)[ST]==FL
   s._cr(cl2,jc);assert _st(cl2,jc,CR)==PS;cl3=s._re()
   for x in (j1,jc):s._ou(cl3,x);assert _st(cl3,x,CR)==OU
   jf=_ec(cl3,"3")[JI]
   with po(cl3,"_auto_link_work_item_locked",return_value={"linked":1,"work_item_id":"w1"}) as ml,_S():cl3._execute_job(jf)
   assert _st(cl3,jf,CR)=="FINALIZED" and ml.call_count==1 and _j(cl3,jf)["result"]["work_item_link"]["linked"]
   jcp=_ec(cl3,"pre",ik2)[JI]
   with ps(side_effect=cb(ED,"d")):cl3._execute_job(jcp)
   pj=_j(cl3,jcp);assert _st(cl3,jcp,CR)==NS and not pj[OK] and pj[ER][RT] and pj[ER]["code"]==DU and _ec(cl3,"pre",ik2)[ST]==QD
