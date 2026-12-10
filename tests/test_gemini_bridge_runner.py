"""Gemini tests."""
import io,json,tempfile,threading as th,unittest,uuid
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError as HE,URLError as UE
from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient as C,SessionOpsError as E
from src.session_ops.direct_client_pkg import gemini_bridge_runner as g
from src.session_ops.mcp_server_pkg import schemas as sc

G,OU,NS,PS,B,SN="https://gemini.google.com","OUTCOME_UNKNOWN","NOT_SUBMITTED","POST_STARTED","http://127.0.0.1:339","chatgpt_conversation_snapshots"
U1,U2,U9,T1=f"{B}1",f"{B}2",f"{B}9",[{"role":"user","text":"q1"},{"role":"model","text":"r1"}]
po,KW,uu=mock.patch.object,dict(tenant_id="t1",principal_id="p1"),lambda:str(uuid.uuid4())
pg,ps=lambda *a,**k:po(g,*a,**k),lambda **k:po(g,"_send_with_retry",**k)
_R=lambda r="ok",t=None,**k:{"url":f"{G}/app/c42","tabId":7,"reply":r,"turns":[] if t is None else t,**k}
_H,_S=lambda fn=None:pg("check_gemini_bridge_health",**(dict(side_effect=fn) if fn else dict(return_value={"bridge_url":U2}))),lambda r="ok",t=None,**k:ps(return_value=_R(r,t,**k))
_uo,_hj,_go=lambda s:po(g.ureq,"urlopen",side_effect=s),lambda s:pg("_http_json",side_effect=s),lambda c,j:c._run_operation(c._claim_job(j))
_crt=lambda c,j,p,**kw:g.run_gemini_session_create(c,{"job_id":j},**(kw or KW),prompt_text=p)
_snd=lambda c,j,i,p,**kw:g.run_gemini_session_send(c,{"job_id":j},**(kw or KW),conversation_id=i,prompt_text=p)
def _cli(p):(p/"a").mkdir(exist_ok=1);c=C(p/"s.db",repository_root=Path(__file__).parents[1],accounts_dir=p/"a",runtime_dir=p/"r");c._executor=None;return c
_q=lambda c,s,a:c._connect().execute(s,(a,)).fetchone()[0]
_ms=lambda c,i:json.loads(_q(c,f"SELECT messages_json FROM {SN} WHERE conversation_id=?",i))
_st=lambda c,j,t="send_attempts":_q(c,f"SELECT state FROM chatgpt_session_{t} WHERE job_id=?",j)
_cr,_j=lambda c,j:_st(c,j,"create_receipts"),lambda c,j:c.get_job(job_id=j,**KW)
_e=lambda c,o,a,ik=None,**kw:c.enqueue(**(kw or KW),operation=o,arguments=a,idempotency_key=ik or uu())
_es=lambda c,i,p,ik=None,a="auto",**kw:_e(c,"session.send",dict(account=a,conversation_id=i,prompt=p),ik,**kw)
_ec=lambda c,p="hi",ik=None:_e(c,"session.create",dict(provider="gemini",prompt=p),ik)
def _seed(c):
 with _H(),_S("r1",T1,account="u@e"):return _crt(c,"j1","q1")["conversation_id"]
def _ou(c,j):
 x=_j(c,j);assert x["status"]=="failed" and x["outcome_unknown"] and x["error"]["code"]==OU and not x["error"]["retryable"]
def _ex(fn):
 try:fn()
 except E as e:return e
 raise AssertionError("no E")

class TestGeminiBridgeRunner(unittest.TestCase):
 def setUp(self):self.td=tempfile.TemporaryDirectory();self.tp=Path(self.td.name);self.cl=_cli(self.tp)
 def tearDown(self):self.cl.stop();self.td.cleanup()
 def _crash(self,c,j,n):
  with _H(),ps(side_effect=lambda *a:n.__setitem__(0,n[0]+1) or _R()),pg("_persist",side_effect=SystemExit("x")),self.assertRaises(SystemExit):_go(c,j)
 def _re(self):self.cl.stop();self.cl=_cli(self.tp);return self.cl

 def test_urls_dedup_and_errors(self):
  assert g._parse_bridge_urls("")==g._parse_bridge_urls(" , ")==list(g._FB)
  o=dict(ok=1,extensionConnected=1,clients=1);rs={U1:{**o,"instanceId":"i"},U9:{**o,"instanceId":"i"},**{f"http://{x}:2":{**o,"port":2} for x in "ab"}}
  with pg("DEFAULT_GEMINI_BRIDGE_URLS",list(rs)),_hj(lambda *a,**k:rs[k["base_url"]]):assert [n["bridge_url"] for n in g.list_healthy_gemini_bridges()]==[U1,"http://a:2","http://b:2"]
  with _uo(HE("",502,"",{},io.BytesIO(b'{"error":"extension action"}'))):e=_ex(lambda:g._http_json("/s"))
  assert (e.code,e.retryable)==("TIMEOUT",False) and "[BRIDGE_ACTION_TIMEOUT]" in str(e)
  cb=g._classify_bridge_error;b,r=cb("","Send button"),cb("","Gemini reply")
  assert (b.code,b.retryable,r.code,r.retryable,cb("","No tab").code)==("TRANSIENT_FAILURE",True,"TIMEOUT",False,"NOT_FOUND")
  sl=[]
  with _hj([b,b,{"ok":1,"reply":"ok"}]),po(g.time,"sleep",side_effect=sl.append):assert g._send_with_retry(U2,{"prompt":"h"})["reply"]=="ok" and sl==[1.5,3.0]
  with _hj([r,{"ok":1,"uiVariant":"neon","errorBanner":"quota"}]):t=_ex(lambda:g._send_with_retry(U2,{"conv":"c1"}))
  assert not t.retryable and "ui=neon" in str(t) and "errorBanner=quota" in str(t)

 def test_affinity_corrupt_admission_and_schemas(self):
  cl=self.cl;assert "tab-" not in g._extract_gemini_conv_id(G,None) and g._extract_gemini_conv_id(f"{G}/app/a1",9)=="a1"
  sh=[]
  with _H(lambda b=None:sh.append(b) or {"bridge_url":b or U2}):
   with _S("r1",T1,account="u@e"):cid=_crt(cl,"j1","q1")["conversation_id"]
   with _S("r2"):_snd(cl,"j2",cid,"q2")
   assert sh==[None,U2] and len(_ms(cl,cid))==4
   with cl._connect() as cn:cn.execute(f"UPDATE {SN} SET messages_json='{{bad' WHERE conversation_id=?",(cid,))
   with _S("r3"):assert _ex(lambda:_snd(cl,"j3",cid,"q3")).code=="INTERNAL" and _q(cl,f"SELECT messages_json FROM {SN} WHERE conversation_id=?",cid)=="{bad"
  with po(cl,"_active_accounts",return_value=["a1"]):
   assert _es(cl,cid,"n")["status"]=="queued"
   for t,p,a,c in (("t2","p1","auto","NOT_FOUND"),("t1","p2","auto","NOT_FOUND"),("t1","p1","a1","CONFLICT")):assert _ex(lambda:_es(cl,cid,"x",a=a,tenant_id=t,principal_id=p)).code==c
  S=sc.TOOL_SCHEMAS;C1,C2=(S[f"chatgpt.session.{x}"]["properties"] for x in ("create","send"));assert C1["provider"]["enum"]==C2["provider"]["enum"]==["chatgpt","gemini"] and "prompt" in C1

 def test_send_serialization_and_isolation(self):
  cl=self.cl;cid,e1,e2,ev,ac=_seed(cl),th.Event(),th.Event(),[],[]
  def fs(_u,b):
   p=b["prompt"];ev.append("+"+p);ac.append(p);assert len(ac)==1
   if p=="A":e1.set();assert e2.wait(5)
   ac.remove(p);ev.append("-"+p);return _R(p)
  with _H(),ps(side_effect=fs):
   t1,t2=th.Thread(target=_snd,args=(cl,"ja",cid,"A")),th.Thread(target=_snd,args=(cl,"jb",cid,"B"));t1.start();assert e1.wait(5);t2.start();th.Event().wait(0.08);assert ev==["+A"];e2.set();t1.join(5);t2.join(5)
  assert ev==["+A","-A","+B","-B"] and [m["content"] for m in _ms(cl,cid)]==["q1","r1","A","A","B","B"]
  assert [_ex(lambda:_snd(cl,f"x{x}",cid,"x",tenant_id=x,principal_id=y)).code for x,y in (("t2","p1"),("t1","p2"),("t2","p2"))]==["PERMISSION_DENIED"]*3 and len(_ms(cl,cid))==6
  with _H(),_S("r1"):assert _crt(cl,"jx","q",tenant_id="t2",principal_id="p1")["conversation_id"]!=cid

 def test_crash_recovery_fail_closed(self):
  cl=self.cl;cid,calls,ik=_seed(cl),[0],uu();jid=_es(cl,cid,"once",ik)["job_id"]
  self._crash(cl,jid,calls);assert _st(cl,jid)=="DISPATCH_ARMED" and calls[0]==1;cl2=self._re()
  _ou(cl2,jid);assert _es(cl2,cid,"once",ik)["status"]=="failed" and cl2._claim_job(jid) is None and calls[0]==1
  jp,jb,ju,jr=(_es(cl2,cid,x)["job_id"] for x in "1234")
  with _H():
   with ps(side_effect=g._classify_bridge_error("EXTENSION_DISCONNECTED","d")):_ex(lambda:_go(cl2,jp))
   with _S("r",["bad"]):be=_ex(lambda:_go(cl2,jb))
   with _uo(UE("reset")):ue=_ex(lambda:_go(cl2,ju))
  cl2._claim_job(jr);_ex(lambda:_snd(cl2,jr,"missing","hi"))
  assert (_st(cl2,jp),_st(cl2,jr),_st(cl2,jb),_st(cl2,ju))==(NS,NS,OU,OU) and not be.retryable and not ue.retryable

 def test_gemini_create_timeout_is_outcome_unknown(self):
  cl=self.cl;calls,ik=[0],uu()
  def drop(*a,**kw):calls[0]+=1;raise UE("t")
  with _H():jh=_ec(cl,"0")["job_id"]
  with _H(E("DEPENDENCY_UNAVAILABLE","d",retryable=True)):cl._execute_job(jh)
  assert _cr(cl,jh)==NS and not _j(cl,jh)["outcome_unknown"]
  with _H():jid=_ec(cl,"1",ik)["job_id"]
  with _H(),_uo(drop):cl._execute_job(jid)
  _ou(cl,jid);assert calls[0]==1 and _cr(cl,jid)==OU and _ec(cl,"1",ik)["status"]=="failed" and cl._claim_job(jid) is None and calls[0]==1
  with _H():jc=_ec(cl,"2")["job_id"]
  self._crash(cl,jc,calls);assert _cr(cl,jc)==PS and calls[0]==2;cl2=self._re()
  for x in (jid,jc):_ou(cl2,x);assert _cr(cl2,x)==OU
  assert _ec(cl2,"1",ik)["status"]=="failed" and calls[0]==2
  with _H():jf=_ec(cl2,"3")["job_id"]
  with _H(),_S():cl2._execute_job(jf)
  assert _cr(cl2,jf)=="FINALIZED" and _j(cl2,jf)["status"]=="succeeded"
