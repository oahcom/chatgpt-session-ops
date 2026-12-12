import io,tempfile as tf,threading as th,unittest,uuid
from pathlib import Path;from unittest import mock
from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient as C,SessionOpsError as E
from src.session_ops.direct_client_pkg import gemini_bridge_runner as g
OU,NS,CR,BU,CI,JI,ED,PR,ER,RT,SB,ST,OK="OUTCOME_UNKNOWN","NOT_SUBMITTED","create_receipts","bridge_url","conversation_id","job_id","EXTENSION_DISCONNECTED","prompt","error","retryable","SEND_BUTTON_NOT_READY","status","outcome_unknown"
B="http://127.0.0.1:339";U1,U2,KW,UE,U=B+"1",B+"2",dict(tenant_id="t1",principal_id="p1"),g.ue.URLError,g.ureq
po,uu,cb,xj=mock.patch.object,lambda:uuid.uuid4().hex,g._classify_bridge_error,lambda c,j:c._execute_job(j)
pg,ps=lambda *a,**k:po(g,*a,**k),lambda **k:po(g,"_send_with_retry",**k)
_R=lambda r="":dict(url="https://g/app/c",reply=r)
_cli=lambda p:(c:=C(p/"s.db",repository_root=Path(),accounts_dir=p,runtime_dir=p),setattr(c,"_executor",None))[0]
_j=lambda c,j:c.get_job(job_id=j,**KW)
def _st(c,j,t="send_attempts"):
 with c._connect() as x:return x.execute(f"SELECT state FROM chatgpt_session_{t} WHERE {JI}=?",(j,)).fetchone()[0]
_es,_ec=lambda c,i,p:c.enqueue(**KW,operation="session.send",arguments={"account":"auto",CI:i,PR:p},idempotency_key=uu())[JI],lambda c,p="hi",ik=None:c.enqueue(**KW,operation="session.create",arguments={"provider":"gemini",PR:p},idempotency_key=ik or uu())
_rc,_rs=lambda c,j,p:g.run_gemini_session_create(c,{JI:j},**KW,prompt_text=p),lambda c,j,i,p,**k:g.run_gemini_session_send(c,{JI:j},**(k or KW),conversation_id=i,prompt_text=p)
def _x(c,j,f,a=g,m="_send_with_retry"):
 with po(a,m,side_effect=cb(f,"d") if type(f)==str else f):xj(c,j)
class T(unittest.TestCase):
 def test_g(s):
  with tf.TemporaryDirectory() as td:
   tp=Path(td);cs=[_cli(tp)];cl=cs[0];re=lambda:(cs[-1].stop(),cs.append(_cli(tp)),cs[-1])[2]
   def ou(c,j,t=""):
    x=_j(c,j);assert x[ST]=="failed" and x[OK] and x[ER]["code"]==OU and not x[ER][RT] and (not t or _st(c,j,t)==OU)
   def cr(c,j):
    with ps(return_value=_R()),pg("_persist",side_effect=SystemExit),s.assertRaises(SystemExit):c._run_operation(c._claim_job(j))
   try:
    o=dict(extensionConnected=1);ov={U1:{**o,"port":1,"idleClients":0},U2:{**o,"port":2,"idleClients":2}};h=g.check_gemini_bridge_health
    with pg("DEFAULT_GEMINI_BRIDGE_URLS",[U1,U2]):
     with pg("_http_json",side_effect=lambda *a,**k:ov[k["base_url"]]):assert h()[BU]==U2
     with po(U,"urlopen",side_effect=lambda q,**k:io.BytesIO(b"{" if U1 in q.full_url else b'{"extensionConnected":1}')):assert h()[BU]==U2
    e1,e2,ev=th.Event(),th.Event(),[]
    with pg("check_gemini_bridge_health",return_value={BU:U2}):
     with ps(return_value=_R()):cid=_rc(cl,"j1","q1")[CI]
     def fs(_u,b):
      p=b[PR];ev.append("+"+p)
      if p=="A":e1.set();assert e2.wait(5)
      ev.append("-"+p);return _R(p)
     with ps(side_effect=fs):
      ts=[th.Thread(target=_rs,args=(cl,x,cid,x)) for x in "AB"];ts[0].start();assert e1.wait(5);ts[1].start();th.Event().wait(.08);assert ev==["+A"];e2.set();[t.join(5) for t in ts]
     with s.assertRaises(E) as cm:_rs(cl,"x",cid,"x",tenant_id="t2",principal_id="p1")
     assert ev==["+A","-A","+B","-B"] and cm.exception.code=="PERMISSION_DENIED"
     jid=_es(cl,cid,"1");cr(cl,jid);assert _st(cl,jid)=="DISPATCH_ARMED";cl2=re();ou(cl2,jid)
     jp,ju,jd=(_es(cl2,cid,x) for x in "234")
     _x(cl2,jp,SB);_x(cl2,jd,ED);_x(cl2,ju,UE("r"),U,"urlopen")
     assert _st(cl2,jp)==NS;ou(cl2,jd);ou(cl2,ju)
     ik,ik2=uu(),uu();j1,jc=_ec(cl2,"1",ik)[JI],_ec(cl2,"2")[JI]
     _x(cl2,j1,UE("t"),U,"urlopen")
     assert _st(cl2,j1,CR)==OU and _ec(cl2,"1",ik)[ST]=="failed"
     cr(cl2,jc);assert _st(cl2,jc,CR)=="POST_STARTED";cl3=re()
     for x in (j1,jc):ou(cl3,x,CR)
     jf=_ec(cl3,"3")[JI]
     with po(cl3,"_auto_link_work_item_locked",return_value={"linked":1}) as ml,ps(return_value=_R()):xj(cl3,jf)
     assert _st(cl3,jf,CR)=="FINALIZED" and ml.called and _j(cl3,jf)["result"]["work_item_link"]
     jcp,jcd=_ec(cl3,"p",ik2)[JI],_ec(cl3,"e")[JI]
     _x(cl3,jcp,SB);_x(cl3,jcd,ED)
     ou(cl3,jcp,CR);ou(cl3,jcd,CR);assert _ec(cl3,"p",ik2)[ST]=="failed"
   finally:cs[-1].stop()
 def _ou(s,cl,j,t="send_attempts"):
  x=_j(cl,j);assert x[ST]=="failed" and x[OK] and x[ER]["code"]==OU and not x[ER][RT] and _st(cl,j,t)==OU
 def test_errors_and_trigger(s):
  import json,sqlite3
  msg,msg2="Send button timed out","not ready"
  for code,m,ec,tag in (("BRIDGE_ACTION_TIMEOUT",msg,"TIMEOUT","BRIDGE_ACTION_TIMEOUT"),("UNKNOWN_FATAL",msg2,OU,"UNKNOWN_FATAL")):
   err=cb(code,m)
   assert err.code==ec and not err.retryable and f"[{tag}]" in str(err) and "[SEND_BUTTON_NOT_READY]" not in str(err)
   with pg("_http_json",side_effect=err) as mh,pg("_diag",return_value=""):
    with s.assertRaises(E) as cm:g._send_with_retry(U1,{PR:"hi"})
    assert cm.exception.code==ec and not cm.exception.retryable and mh.call_count==1
  for blank in ("","   ",None):
   fb=cb(blank,msg2)
   assert fb.code==OU and not fb.retryable and not fb.pre_submit and fb.bridge_error_code=="BRIDGE_ERROR" and "[SEND_BUTTON_NOT_READY]" not in str(fb)
  u=cb("   ","upstream err")
  assert u.code==OU and not u.retryable and not u.pre_submit and "[BRIDGE_ERROR]" in str(u)
  bad=json.dumps({"ok":False,"errorCode":"UNKNOWN_FATAL","error":"x [SEND_BUTTON_NOT_READY]"}).encode()
  with tf.TemporaryDirectory() as td:
   tp=Path(td);cl=_cli(tp)
   try:
    with pg("check_gemini_bridge_health",return_value={BU:U2}),po(g.time,"sleep") as msl:
     for err in (cb("BRIDGE_ACTION_TIMEOUT",msg),cb("UNKNOWN_FATAL",msg2)):
      ik=uu();jid=_ec(cl,"hi",ik)[JI]
      with pg("_http_json",side_effect=err) as mh,pg("_diag",return_value=""):xj(cl,jid)
      assert mh.call_count==1;s._ou(cl,jid,CR);assert _ec(cl,"hi",ik)[ST]=="failed"
     ik=uu();jid=_ec(cl,"hi",ik)[JI]
     with po(U,"urlopen",side_effect=lambda q,**k:io.BytesIO(bad)) as mu:xj(cl,jid)
     assert mu.call_count==1 and not msl.called;s._ou(cl,jid,CR);assert _ec(cl,"hi",ik)[ST]=="failed"
     with ps(return_value=_R()):cid=_rc(cl,"j_s","q")[CI]
     js=_es(cl,cid,"follow")
     with po(U,"urlopen",side_effect=lambda q,**k:io.BytesIO(bad)) as mu2:xj(cl,js)
     assert mu2.call_count==1 and not msl.called;s._ou(cl,js)
     sbnr=json.dumps({"ok":False,"errorCode":SB,"error":"Send button not ready"}).encode()
     ok_r=json.dumps({"ok":True,**_R("done")}).encode()
     with po(U,"urlopen",side_effect=[io.BytesIO(sbnr),io.BytesIO(ok_r)]) as mu3:res=g._send_with_retry(U2,{PR:"r"})
     assert mu3.call_count==2 and msl.call_count==1 and res["reply"]=="done"
     for payload in ({"ok":False,"errorCode":"","error":msg},{"ok":False,"errorCode":None,"error":msg}):
      js2,errs=_es(cl,cid,"f502"),[]
      def _r502(q,**k):
       e=g.ue.HTTPError(q.full_url,502,"Bad Gateway",{},io.BytesIO(json.dumps(payload).encode()));errs.append(e);raise e
      try:
       with po(U,"urlopen",side_effect=_r502) as mu4:xj(cl,js2)
      finally:
       for e in errs:e.close()
      assert mu4.call_count==1 and msl.call_count==1;s._ou(cl,js2)
     jtrg=_ec(cl,"trg")[JI];cl._claim_job(jtrg);g._cr(cl,jtrg,"POST_STARTED",("PREPARED",))
     with s.assertRaises(sqlite3.IntegrityError):g._cr(cl,jtrg,NS)
     with cl._connect() as cn:
      sql=cn.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name='trg_session_create_receipt_state_transition'").fetchone()[0]
      cn.execute("DROP TRIGGER trg_session_create_receipt_state_transition")
      cn.execute(sql.replace("IN ('SUBMITTED','OUTCOME_UNKNOWN')","IN ('SUBMITTED','OUTCOME_UNKNOWN','NOT_SUBMITTED')"))
   finally:cl.stop()
   with pg("check_gemini_bridge_health",return_value={BU:U2}):
    cl2=_cli(tp)
    try:
     jt2=_ec(cl2,"trg2")[JI];cl2._claim_job(jt2);g._cr(cl2,jt2,"POST_STARTED",("PREPARED",))
     with s.assertRaises(sqlite3.IntegrityError):g._cr(cl2,jt2,NS)
    finally:cl2.stop()
 def test_crash_recovery_and_ownership(s):
  with tf.TemporaryDirectory() as td:
   tp=Path(td);cl=_cli(tp)
   try:
    with pg("check_gemini_bridge_health",return_value={BU:U2}),ps(return_value=_R("ok")):
     ik=uu();job=_ec(cl,"hello",ik);jid=job[JI];row=cl._claim_job(jid)
     out=g.run_gemini_session_create(cl,row,tenant_id="t1",principal_id="p1",prompt_text="hello")
     cid=out[CI]
     assert _st(cl,jid,CR)=="FINALIZED" and _j(cl,jid)[ST]=="succeeded" and _j(cl,jid)["result"][CI]==cid
     with s.assertRaises(E) as cm:g._persist(cl,None,"t2","p1",cid,"g2","u2",1,"a",U2,None,("p","r"))
     assert cm.exception.code=="PERMISSION_DENIED"
   finally:cl.stop()
   with pg("check_gemini_bridge_health",return_value={BU:U2}),ps(side_effect=AssertionError("must not resubmit")):
    cl2=_cli(tp)
    try:
     assert _j(cl2,jid)[ST]=="succeeded" and _j(cl2,jid)["result"][CI]==cid
     rep=_ec(cl2,"hello",ik)
     assert rep[JI]==jid and rep[ST]=="succeeded"
    finally:cl2.stop()
 def test_failover_lb(s):
  import http.client as hc
  ok=b'{"extensionConnected":1}'
  for exc in (TimeoutError("read"),hc.RemoteDisconnected("closed")):
   with pg("DEFAULT_GEMINI_BRIDGE_URLS",[U1,U2]),po(U,"urlopen",side_effect=lambda q,e=exc,**k:(_ for _ in ()).throw(e) if U1 in q.full_url else io.BytesIO(ok)):
    hs=g.list_healthy_gemini_bridges()
   assert len(hs)==1 and hs[0][BU]==U2
  b=lambda p,i,f=0,m=0:dict(extensionConnected=1,port=p,idleClients=i,inFlight=f,maxConcurrency=m)
  assert g._bkey(0,{"idleClients":2,"inFlight":"1","maxConcurrency":4})==(0,0.0,0,0)
  assert g._bkey(0,{"idleClients":True,"inFlight":"x","maxConcurrency":-1})==(0,0.0,0,0)
  with pg("DEFAULT_GEMINI_BRIDGE_URLS",[U1,U2]):
   for m,ex in (({U1:b(1,6,0,6),U2:b(2,3)},U1),({U1:b(1,5,1,6),U2:b(2,3)},U2),({U1:b(1,5,1,6),U2:b(2,2,1,3)},U1),({U1:b(1,0,0,6),U2:b(2,2,1,3)},U2),({U1:b(1,2,"1",4),U2:b(2,2,1,3)},U1)):
    with pg("_http_json",side_effect=lambda *a,m=m,**k:m[k["base_url"]]):assert g.check_gemini_bridge_health()[BU]==ex
