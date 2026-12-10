"""Gemini bridge runner."""
import hashlib,json,logging,os,re,time,uuid
from urllib import error as uerr,parse as uparse,request as ureq
from src.session_ops.chatgpt_direct_client import SessionOpsError as SOE

_FB=tuple(f"http://127.0.0.1:339{x}" for x in "3129")
_LOG,_RE=logging.getLogger("so-mcp"),re.compile(r"/app/([A-Za-z0-9_-]+)")
_DU,_OU,_T,_CR,_J,_C,_W="DEPENDENCY_UNAVAILABLE","OUTCOME_UNKNOWN","gemini_session_routes","chatgpt_session_create_receipts","chatgpt_jobs","conversation_id","WHERE job_id=? AND attempt_id=?"
_PRE=("[TAB_NOT_FOUND]","[SEND_BUTTON_NOT_READY]","[EXTENSION_DISCONNECTED]")
_RULES=((("TAB_NOT_FOUND",),r"No tab|Tab \d+","NOT_FOUND",False),(("SEND_BUTTON_NOT_READY",),r"Send button","TRANSIENT_FAILURE",True),(("BRIDGE_ACTION_TIMEOUT","GEMINI_REPLY_TIMEOUT"),r"extension action|Gemini reply","TIMEOUT",False),(("EXTENSION_DISCONNECTED",),r"disconnected|not connected",_DU,True))
_parse_bridge_urls=lambda raw:[u.strip().rstrip("/") for u in (raw or "").split(",") if u.strip()] or list(_FB)
DEFAULT_GEMINI_BRIDGE_URLS=_parse_bridge_urls(os.getenv("GEMINI_BRIDGE_URLS"))
DEFAULT_GEMINI_BRIDGE_URL=DEFAULT_GEMINI_BRIDGE_URLS[0]
_now=lambda:time.strftime("%Y-%m-%dT%H:%M:%SZ",time.gmtime())
_s=lambda v,fb="":str(v if v not in (None,"") else fb)
_err=lambda c,t,m,r:SOE(c,f"[{t}]: {m}",retryable=r)
_ok_s=lambda v:v is None or isinstance(v,str)
_st=lambda cl,j,s:cl._set_session_send_attempt_state(j,s)
_body=lambda p,**k:{"prompt":p,"model":"neon","wait":True,"timeoutMs":180000,**k}
def ensure_gemini_schema(c):
 c.execute(f"CREATE TABLE IF NOT EXISTS {_T}({_C} TEXT PRIMARY KEY,gemini_conv_id TEXT,gemini_url TEXT,tab_id INTEGER,account_email TEXT DEFAULT '',tenant_id TEXT,principal_id TEXT,created_at TEXT,updated_at TEXT,bridge_url TEXT DEFAULT '')")
 if "bridge_url" not in {r[1] for r in c.execute(f"PRAGMA table_info({_T})")}:c.execute(f"ALTER TABLE {_T} ADD COLUMN bridge_url TEXT DEFAULT ''")
def is_gemini_route(c,cid):
 if not cid:return False
 ensure_gemini_schema(c);return bool(c.execute(f"SELECT 1 FROM {_T} WHERE {_C}=?",(cid,)).fetchone())
def _classify_bridge_error(code,msg):
 c,m=_s(code).upper(),_s(msg,"?")
 for ks,pat,ec,ret in _RULES:
  if c in ks or re.search(pat,m,re.I):return _err(ec,(c or ("BRIDGE_ACTION_TIMEOUT" if "extension action" in m.lower() else "GEMINI_REPLY_TIMEOUT")) if ec=="TIMEOUT" else ks[0],m,ret)
 return _err(_DU,_s(c,"BRIDGE_ERROR"),m,True)
def _he(e):
 raw=e.read().decode("utf-8",errors="replace")
 try:d=json.loads(raw);return _classify_bridge_error(_s(d.get("errorCode")),_s(d.get("error"),f"HTTP {e.code}"))
 except Exception:return _classify_bridge_error("",f"HTTP {e.code}: {raw[:200]}")
def _http_json(path,*,method="GET",body=None,timeout=200,base_url=DEFAULT_GEMINI_BRIDGE_URL):
 data=None if body is None else json.dumps(body).encode()
 hdr={"Content-Type":"application/json"} if data else {}
 try:
  with ureq.urlopen(ureq.Request(f"{base_url}{path}",data,hdr,method=method),timeout=timeout) as r:p=json.loads(r.read().decode())
 except uerr.HTTPError as e:raise _he(e) from e
 except uerr.URLError as e:raise SOE(_DU,f"{base_url}: {e.reason}",retryable=True) from e
 if not isinstance(p,dict) or p.get("ok") is False:
  d=p if isinstance(p,dict) else {};raise _classify_bridge_error(_s(d.get("errorCode")),_s(d.get("error"),"?"))
 return p
def _ik(h,u):
 if h.get("instanceId"):return f"id:{h['instanceId']}"
 if "port" in h:return f"h:{uparse.urlparse(u).hostname}:p:{h['port']}"
 return f"url:{u}"
def list_healthy_gemini_bridges(base_url=None):
 ok,seen,last=[],set(),None
 for u in ([base_url] if base_url else DEFAULT_GEMINI_BRIDGE_URLS):
  try:h=_http_json("/health",timeout=5,base_url=u)
  except SOE as e:last=e;continue
  if h.get("extensionConnected") and (k:=_ik(h,u)) not in seen:seen.add(k);ok.append({"bridge_url":u,**h})
 if ok:return ok
 raise last or SOE(_DU,"",retryable=True)
def check_gemini_bridge_health(base_url=None):
 hs=list_healthy_gemini_bridges(base_url);return next((h for h in hs if not (isinstance(v:=h.get("idleClients"),(int,float)) and not isinstance(v,bool) and v<=0)),hs[0])
def _diag(u,conv):
 if not conv:return ""
 try:
  st=_http_json(f"/state?{uparse.urlencode({'conv':conv})}",timeout=6,base_url=u);g=st.get
  ps=[f"ui={g('uiVariant')}"]
  if g("errorBanner"):ps.append(f"errorBanner={str(g('errorBanner'))[:120]}")
  return f" ({', '.join(ps)})"
 except Exception:return ""
def _send_with_retry(burl,body,timeout=200):
 ds,i=(1.5,3.0),0
 while True:
  try:return _http_json("/send",method="POST",body=body,timeout=timeout,base_url=burl)
  except SOE as e:
   if "[SEND_BUTTON_NOT_READY]" in str(e) and i<len(ds):time.sleep(ds[i]);i+=1;continue
   if e.code=="TIMEOUT" and (d:=_diag(burl,body.get("conv"))):raise SOE(e.code,f"{e}{d}",retryable=e.retryable) from e
   raise
def _extract_gemini_conv_id(url,tab_id=None):
 if m:=_RE.search(_s(url)):return m.group(1)
 eph=f"ephemeral-{uuid.uuid4().hex}";_LOG.warning("missing /app/<id> %r %r %s",url,tab_id,eph);return eph
def _am(c,cid,pr,rep,now):
 snap=c.execute(f"SELECT messages_json FROM chatgpt_conversation_snapshots WHERE {_C}=?",(cid,)).fetchone()
 try:ms=json.loads(snap["messages_json"]) if snap and snap["messages_json"] else [];assert isinstance(ms,list)
 except Exception as e:raise SOE("INTERNAL","corrupt",retryable=False) from e
 seen,i={_s(m.get("message_id")) for m in ms if isinstance(m,dict)},len(ms)
 for r,t in (("user",pr),("assistant",rep)):
  if not t:continue
  while (k:=f"{cid}_{i}") in seen:i+=1
  seen.add(k);ms.append({"message_id":k,"role":r,"content":t,"created_at":now});i+=1
 return ms
def _ct(ts):
 if ts is None:return []
 if not isinstance(ts,list):raise ValueError
 for t in ts:
  if not isinstance(t,dict) or not _ok_s(t.get("role")) or not _ok_s(t.get("text")):raise ValueError
 return ts
_t2m=lambda cid,ts,now:[{"message_id":f"{cid}_{i}","role":"assistant" if _s(t.get("role")).lower() in ("model","assistant") else "user","content":_s(t.get("text")),"created_at":now} for i,t in enumerate(_ct(ts))]
def _cr(cl,jid,nxt,prev=None):
 if not jid:return
 with cl._db_lock,cl._connect() as c:
  e=c.execute;e("BEGIN IMMEDIATE");j=e(f"SELECT status,operation,active_attempt_id FROM {_J} WHERE job_id=?",(jid,)).fetchone()
  if not j:return
  aid=j["active_attempt_id"];r=e(f"SELECT state FROM {_CR} {_W}",(jid,aid)).fetchone()
  if j["operation"]!="session.create" or j["status"]!="running" or not r:raise SOE("CONFLICT","bad")
  if prev and r["state"] not in prev:raise SOE(_OU,"",retryable=False)
  e(f"UPDATE {_CR} SET state=?,account=COALESCE(account,'gemini') {_W} AND state=?",(nxt,jid,aid,r["state"]))
def _persist(cl,jid,tid,pid,cid,gid,gu,tab,ac,bu,ts,app=None,fin=False):
 now,link=_now(),None
 with cl._db_lock,cl._connect() as c:
  e=c.execute;ensure_gemini_schema(c);ms=_t2m(cid,ts,now) if ts else _am(c,cid,*(app or ("","")),now)
  e(f"INSERT OR REPLACE INTO {_T} VALUES(?,?,?,?,?,?,?,?,?,?)",(cid,gid,gu,tab,_s(ac),tid,pid,now,now,_s(bu)))
  e("INSERT OR IGNORE INTO chatgpt_session_owners VALUES(?,?,?,'gemini',?)",(cid,tid,pid,now))
  cl._upsert_conversation_snapshot_in_conn(c,conversation_id=cid,tenant_id=tid,principal_id=pid,account="gemini",messages=ms,complete=True,source="gemini_bridge",source_job_id=jid,captured_at=now)
  if fin and jid:
   j=e(f"SELECT * FROM {_J} WHERE job_id=?",(jid,)).fetchone()
   if j is not None:link=cl._auto_link_work_item_locked(c,current_job=j,conversation_id=cid,linked_at=now)
   if j and j["active_attempt_id"]:
    aid,ap,raw=j["active_attempt_id"],cl.runtime_dir/f"g-{jid}.json",json.dumps(ms).encode()
    tp=ap.with_suffix(".tmp");tp.write_bytes(raw);os.replace(tp,ap)
    e(f"UPDATE {_CR} SET state='SUBMITTED',submitted_at=?,http_status=200 {_W} AND state='POST_STARTED'",(now,jid,aid))
    e(f"UPDATE {_CR} SET state='FINALIZED',{_C}=?,archive_path=?,archive_sha256=?,archive_size=? {_W} AND state='SUBMITTED'",(cid,str(ap),hashlib.sha256(raw).hexdigest(),len(raw),jid,aid))
 return link
_res=lambda cid,gid,gu,tab,r,rep:dict(conversation_id=cid,account="gemini",provider="gemini",gemini_conv_id=gid,gemini_url=gu,tab_id=tab,model=r.get("model"),mode=r.get("mode"),_harvest_reply=rep)
def _rt(cl,cid,tid,pid,jid=None):
 with cl._connect() as c:ensure_gemini_schema(c);rt=c.execute(f"SELECT * FROM {_T} WHERE {_C}=?",(cid,)).fetchone()
 if rt is None:_st(cl,jid,"NOT_SUBMITTED");raise SOE("NOT_FOUND",cid)
 if rt["tenant_id"]!=tid or rt["principal_id"]!=pid:_st(cl,jid,"NOT_SUBMITTED");raise SOE("PERMISSION_DENIED","")
 return rt
def _pr(r,rt=None):
 if not isinstance(r,dict):raise ValueError
 return _s(r.get("url"),rt["gemini_url"] if rt else ""),r.get("tabId",rt["tab_id"]) if rt else r.get("tabId"),_s(r.get("reply")),_ct(r.get("turns"))
def _hb(cl,jid,fn,b=None):
 try:return check_gemini_bridge_health(b)["bridge_url"]
 except Exception:fn(cl,jid,"NOT_SUBMITTED");raise
def _dp(cl,jid,bu,body):
 _st(cl,jid,"DISPATCH_ARMED")
 try:return _send_with_retry(bu,body)
 except Exception as e:
  if isinstance(e,SOE) and any(m in str(e) for m in _PRE):_st(cl,jid,"NOT_SUBMITTED");raise
  _st(cl,jid,_OU);raise SOE(_OU,str(e),retryable=False) from e
def run_gemini_session_create(client,row,*,tenant_id,principal_id,prompt_text):
 jid,pt=row["job_id"],prompt_text;bu=_hb(client,jid,_cr);_cr(client,jid,"POST_STARTED",("PREPARED",))
 try:
  r=_send_with_retry(bu,_body(pt,newChat=True,mode="task"));gu,tab,rep,ts=_pr(r);gid=_extract_gemini_conv_id(gu,tab)
  cid=str(uuid.uuid4() if gid.startswith("ephemeral-") else uuid.uuid5(uuid.NAMESPACE_URL,f"gemini:{tenant_id}:{principal_id}:{gid}"))
  link=_persist(client,jid,tenant_id,principal_id,cid,gid,gu,tab,_s(r.get("account")),bu,ts,None if ts else (pt,rep),fin=True)
  out=_res(cid,gid,gu,tab,r,rep)
  if link is not None:out["work_item_link"]=link
  return out
 # Option A trigger forbids POST_STARTED->NOT_SUBMITTED; fail closed to OUTCOME_UNKNOWN.
 except Exception as e:_cr(client,jid,_OU);raise SOE(_OU,str(e),retryable=False) from e
def run_gemini_session_send(client,row,*,tenant_id,principal_id,conversation_id,prompt_text):
 jid,cid,pt=row["job_id"],conversation_id,prompt_text;rt=_rt(client,cid,tenant_id,principal_id,jid);gid,ae=rt["gemini_conv_id"],rt["account_email"]
 with client._get_conv_lock(cid):
  bu=_hb(client,jid,_st,rt["bridge_url"] or None);body=_body(pt,conv=gid,newChat=False)
  if ae:body["account"]=ae
  r=_dp(client,jid,bu,body)
  try:gu,tab,rep,ts=_pr(r,rt);_persist(client,jid,tenant_id,principal_id,cid,gid,gu,tab,_s(r.get("account"),ae),bu,ts,None if ts else (pt,rep))
  except Exception as e:
   _st(client,jid,_OU)
   if isinstance(e,SOE) and e.code=="INTERNAL":raise
   raise SOE(_OU,str(e),retryable=False) from e
  _st(client,jid,"FINALIZED");return _res(cid,gid,gu,tab,r,rep)
def run_gemini_op(cl,row,tid,pid,ppath):
 args=json.loads(dict(row).get("arguments_json") or "{}");is_s=row["operation"]=="session.send"
 if _s(args.get("provider"),"chatgpt").strip().lower()!="gemini":
  if not is_s:return None
  with cl._connect() as c:
   if not is_gemini_route(c,row[_C]):return None
 with open(ppath) as f:pt=f.read()
 kw=dict(tenant_id=tid,principal_id=pid,prompt_text=pt)
 return run_gemini_session_send(cl,row,conversation_id=row[_C],**kw) if is_s else run_gemini_session_create(cl,row,**kw)
