import concurrent.futures as cf,hashlib,http.client as hc,json,logging,os,re,sqlite3,time,uuid
from urllib import error as ue,parse as up,request as ureq
from src.session_ops.chatgpt_direct_client import SessionOpsError as SOE

_FB=tuple(f"http://127.0.0.1:339{x}" for x in "3129")
_LOG,_RE=logging.getLogger("so-mcp"),re.compile(r"/app/([A-Za-z0-9_-]+)")
_DU,_OU,_NS,_PS,_PR,_FN,_GM,_T,_CR,_J,_C,_W,_SN="DEPENDENCY_UNAVAILABLE","OUTCOME_UNKNOWN","NOT_SUBMITTED","POST_STARTED","PREPARED","FINALIZED","gemini","gemini_session_routes","chatgpt_session_create_receipts","chatgpt_jobs","conversation_id","WHERE job_id=? AND attempt_id=?","chatgpt_conversation_snapshots"
_PRE=frozenset(("TAB_NOT_FOUND","SEND_BUTTON_NOT_READY"))
_RULES=((("TAB_NOT_FOUND",),"NOT_FOUND",0),(("BRIDGE_ACTION_TIMEOUT","GEMINI_REPLY_TIMEOUT"),"TIMEOUT",0),(("SEND_BUTTON_NOT_READY",),"TRANSIENT_FAILURE",1),(("EXTENSION_DISCONNECTED",),_DU,1))
_parse_bridge_urls=lambda raw:[u.strip().rstrip("/") for u in (raw or "").split(",") if u.strip()] or list(_FB)
DEFAULT_GEMINI_BRIDGE_URLS=_parse_bridge_urls(os.getenv("GEMINI_BRIDGE_URLS"))
DEFAULT_GEMINI_BRIDGE_URL=DEFAULT_GEMINI_BRIDGE_URLS[0]
_now=lambda:time.strftime("%Y-%m-%dT%H:%M:%SZ",time.gmtime())
_s=lambda v,fb="":str(v if v not in (None,"") else fb)
def _err(c,t,m,r):
 e=SOE(c,f"[{t}]: {m}",retryable=bool(r));e.bridge_error_code=t;e.pre_submit=t in _PRE;return e
_ok_s=lambda v:v is None or isinstance(v,str)
_st=lambda cl,j,s:cl._set_session_send_attempt_state(j,s)
_body=lambda p,**k:{"prompt":p,"model":"neon","wait":True,"timeoutMs":180000,**k}
def ensure_gemini_schema(c):
 c.execute(f"CREATE TABLE IF NOT EXISTS {_T}({_C} TEXT PRIMARY KEY,gemini_conv_id TEXT,gemini_url TEXT,tab_id INTEGER,account_email TEXT DEFAULT '',tenant_id TEXT,principal_id TEXT,created_at TEXT,updated_at TEXT,bridge_url TEXT DEFAULT '')")
 if "bridge_url" not in {r[1] for r in c.execute(f"PRAGMA table_info({_T})")}:c.execute(f"ALTER TABLE {_T} ADD COLUMN bridge_url TEXT DEFAULT ''")
def is_gemini_route(c,cid):
 if not cid:return False
 try:return bool(c.execute(f"SELECT 1 FROM {_T} WHERE {_C}=?",(cid,)).fetchone())
 except sqlite3.OperationalError as e:
  if "no such table" in str(e).lower():return False
  raise
def _classify_bridge_error(code,msg):
 c,m=_s(code).strip().upper(),_s(msg,"?")
 if c:
  for ks,ec,ret in _RULES:
   if c in ks:return _err(ec,c if ec=="TIMEOUT" else ks[0],m,ret)
  return _err(_OU,c,m,0)
 return _err(_OU,"BRIDGE_ERROR",m,0)
def _he(e):
 raw=e.read().decode(errors="replace")
 try:d=json.loads(raw);return _classify_bridge_error(_s(d.get("errorCode")),_s(d.get("error"),f"HTTP {e.code}"))
 except Exception:return _classify_bridge_error("",f"HTTP {e.code}: {raw[:200]}")
def _http_json(path,*,method="GET",body=None,timeout=200,base_url=DEFAULT_GEMINI_BRIDGE_URL):
 data=None if body is None else json.dumps(body).encode()
 hdr={"Content-Type":"application/json"} if data else {}
 try:
  with ureq.urlopen(ureq.Request(f"{base_url}{path}",data,hdr,method=method),timeout=timeout) as r:p=json.loads(r.read())
 except ue.HTTPError as e:raise _he(e) from e
 except (ue.URLError,OSError,hc.HTTPException,ValueError) as e:raise SOE(_DU,f"{base_url}: {e}",retryable=1) from e
 if not isinstance(p,dict) or p.get("ok") is False:
  d=p if isinstance(p,dict) else {};raise _classify_bridge_error(_s(d.get("errorCode")),_s(d.get("error"),"?"))
 return p
def _ik(h,u):
 if h.get("instanceId"):return f"id:{h['instanceId']}"
 if "port" in h:return f"h:{up.urlparse(u).hostname}:p:{h['port']}"
 return f"url:{u}"
def _prb(u):
 try:return _http_json("/health",timeout=2,base_url=u),None
 except SOE as e:return None,e
def _pall(us):
 if len(us)<2:return [_prb(u) for u in us]
 with cf.ThreadPoolExecutor(min(len(us),8)) as x:return list(x.map(_prb,us))
def list_healthy_gemini_bridges(base_url=None):
 us,ok,seen,last=[base_url] if base_url else DEFAULT_GEMINI_BRIDGE_URLS,[],set(),None
 for u,(h,e) in zip(us,_pall(us)):
  if e:last=e;continue
  if h.get("extensionConnected") and (k:=_ik(h,u)) not in seen:seen.add(k);ok.append({"bridge_url":u,**h})
 if ok:return ok
 raise last or SOE(_DU,"",retryable=1)
def _bkey(i,h):
 n=lambda x:x if type(x) in (int,float) and x>=0 else None
 v,f,m=n(h.get("idleClients")),n(h.get("inFlight")),n(h.get("maxConcurrency"))
 fi=f or 0;c=m or (fi+v if v is not None and fi+v>0 else 0)
 return (0 if v is None or v>0 else 1,fi/c if c else (1. if fi else 0.),fi,i)
def check_gemini_bridge_health(base_url=None):
 return min(enumerate(list_healthy_gemini_bridges(base_url)),key=lambda x:_bkey(*x))[1]
def _diag(u,conv):
 if not conv:return ""
 try:
  st=_http_json(f"/state?{up.urlencode({'conv':conv})}",timeout=6,base_url=u);eb=st.get("errorBanner")
  return f" (ui={st.get('uiVariant')}{f', errorBanner={str(eb)[:120]}' if eb else ''})"
 except Exception:return ""
def _send_with_retry(burl,body,timeout=200):
 ds,i=(1.5,3.0),0
 while True:
  try:return _http_json("/send",method="POST",body=body,timeout=timeout,base_url=burl)
  except SOE as e:
   if getattr(e,"bridge_error_code",None)=="SEND_BUTTON_NOT_READY" and i<len(ds):time.sleep(ds[i]);i+=1;continue
   if e.code=="TIMEOUT" and (d:=_diag(burl,body.get("conv"))):raise SOE(e.code,f"{e}{d}",retryable=e.retryable) from e
   raise
def _extract_gemini_conv_id(url,tab_id=None):
 if m:=_RE.search(_s(url)):return m.group(1)
 eph=f"ephemeral-{uuid.uuid4().hex}";_LOG.warning("no /app/ %r %r %s",url,tab_id,eph);return eph
def _am(c,cid,pr,rep,now):
 snap=c.execute(f"SELECT messages_json FROM {_SN} WHERE {_C}=?",(cid,)).fetchone()
 try:ms=json.loads(snap[0]) if snap and snap[0] else [];assert isinstance(ms,list)
 except Exception as e:raise SOE("INTERNAL","",retryable=0) from e
 seen,i={_s(m.get("message_id")) for m in ms if isinstance(m,dict)},len(ms)
 for r,t in (("user",pr),("assistant",rep)):
  if not t:continue
  while (k:=f"{cid}_{i}") in seen:i+=1
  seen.add(k);ms.append({"message_id":k,"role":r,"content":t,"created_at":now});i+=1
 return ms
def _ct(ts):
 if ts is None:return []
 if not isinstance(ts,list) or any(not isinstance(t,dict) or not _ok_s(t.get("role")) or not _ok_s(t.get("text")) for t in ts):raise ValueError
 return ts
_t2m=lambda cid,ts,now:[{"message_id":f"{cid}_{i}","role":"assistant" if _s(t.get("role")).lower() in ("model","assistant") else "user","content":_s(t.get("text")),"created_at":now} for i,t in enumerate(_ct(ts))]
def _cr(cl,jid,nxt,prev=None):
 if not jid:return
 with cl._db_lock,cl._connect() as c:
  e=c.execute;e("BEGIN IMMEDIATE");j=e(f"SELECT status,operation,active_attempt_id FROM {_J} WHERE job_id=?",(jid,)).fetchone()
  if not j:return
  aid=j["active_attempt_id"];r=e(f"SELECT state FROM {_CR} {_W}",(jid,aid)).fetchone()
  if j["operation"]!="session.create" or j["status"]!="running" or not r:raise SOE("CONFLICT","")
  if prev and r["state"] not in prev:raise SOE(_OU,"",retryable=0)
  e(f"UPDATE {_CR} SET state=?,account=COALESCE(account,'{_GM}') {_W} AND state=?",(nxt,jid,aid,r["state"]))
def _persist(cl,jid,tid,pid,cid,gid,gu,tab,ac,bu,ts,app=None,fin=0,out=None):
 now,link,j,done=_now(),None,None,0
 with cl._db_lock,cl._connect() as c:
  e=c.execute;e("BEGIN IMMEDIATE");ms=_t2m(cid,ts,now) if ts else _am(c,cid,*(app or ("","")),now)
  if e(f"INSERT INTO {_T} VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT({_C}) DO UPDATE SET gemini_conv_id=excluded.gemini_conv_id,gemini_url=excluded.gemini_url,tab_id=excluded.tab_id,account_email=excluded.account_email,updated_at=excluded.updated_at,bridge_url=excluded.bridge_url WHERE {_T}.tenant_id=excluded.tenant_id AND {_T}.principal_id=excluded.principal_id",(cid,gid,gu,tab,_s(ac),tid,pid,now,now,_s(bu))).rowcount!=1:raise SOE("PERMISSION_DENIED",cid)
  e(f"INSERT OR IGNORE INTO chatgpt_session_owners VALUES(?,?,?,'{_GM}',?)",(cid,tid,pid,now))
  cl._upsert_conversation_snapshot_in_conn(c,conversation_id=cid,tenant_id=tid,principal_id=pid,account=_GM,messages=ms,complete=1,source="gemini_bridge",source_job_id=jid,captured_at=now)
  if fin and jid:
   j=e(f"SELECT * FROM {_J} WHERE job_id=?",(jid,)).fetchone()
   if j is not None:link=cl._auto_link_work_item_locked(c,current_job=j,conversation_id=cid,linked_at=now)
   if j and j["active_attempt_id"]:
    aid,ap,raw=j["active_attempt_id"],cl.runtime_dir/f"g-{jid}.json",json.dumps(ms).encode()
    tp=ap.with_suffix(".tmp");fd=os.open(tp,os.O_CREAT|os.O_WRONLY|os.O_TRUNC|os.O_NOFOLLOW,0o600)
    try:
     os.fchmod(fd,0o600)
     with os.fdopen(fd,"wb") as f:fd=-1;f.write(raw);f.flush()
    finally:
     if fd>=0:os.close(fd)
    os.replace(tp,ap)
    e(f"UPDATE {_CR} SET state='SUBMITTED',submitted_at=?,http_status=200 {_W} AND state='{_PS}'",(now,jid,aid))
    e(f"UPDATE {_CR} SET state='{_FN}',{_C}=?,archive_path=?,archive_sha256=?,archive_size=? {_W} AND state='SUBMITTED'",(cid,str(ap),hashlib.sha256(raw).hexdigest(),len(raw),jid,aid))
    pub={k:v for k,v in (out or {}).items() if k!="_harvest_reply"}
    if link is not None:pub["work_item_link"]=link
    if e(f"UPDATE {_J} SET status='succeeded',phase='completed',{_C}=COALESCE(?,{_C}),resolved_account='{_GM}',result_json=?,completed_at=? WHERE job_id=? AND status='running' AND active_attempt_id=?",(cid,json.dumps(pub),now,jid,aid)).rowcount!=1:raise SOE("CONFLICT",jid)
    j=e(f"SELECT * FROM {_J} WHERE job_id=?",(jid,)).fetchone();done=1
 if done and j is not None and isinstance((out or {}).get("_harvest_reply"),str):
  try:cl._persist_harvest_memory(j,out["_harvest_reply"],captured_at=now)
  except Exception:_LOG.exception("gemini_harvest_memory_persist_error job_id=%s",jid)
 return link
_res=lambda cid,gid,gu,tab,r,rep:dict(conversation_id=cid,account=_GM,provider=_GM,gemini_conv_id=gid,gemini_url=gu,tab_id=tab,model=r.get("model"),mode=r.get("mode"),_harvest_reply=rep)
def _rt(cl,cid,tid,pid,jid=None):
 with cl._connect() as c:rt=c.execute(f"SELECT * FROM {_T} WHERE {_C}=?",(cid,)).fetchone()
 if rt is None:_st(cl,jid,_NS);raise SOE("NOT_FOUND",cid)
 if rt["tenant_id"]!=tid or rt["principal_id"]!=pid:_st(cl,jid,_NS);raise SOE("PERMISSION_DENIED","")
 return rt
def _pr(r,rt=None):
 if not isinstance(r,dict):raise ValueError
 return _s(r.get("url"),rt["gemini_url"] if rt else ""),r.get("tabId",rt["tab_id"]) if rt else r.get("tabId"),_s(r.get("reply")),_ct(r.get("turns"))
def _hb(cl,jid,fn,b=None):
 try:return check_gemini_bridge_health(b)["bridge_url"]
 except Exception:fn(cl,jid,_NS);raise
def _dp(cl,jid,bu,body):
 _st(cl,jid,"DISPATCH_ARMED")
 try:return _send_with_retry(bu,body)
 except Exception as e:
  if isinstance(e,SOE) and getattr(e,"pre_submit",False):_st(cl,jid,_NS);raise
  _st(cl,jid,_OU);raise SOE(_OU,str(e),retryable=0) from e
def run_gemini_session_create(client,row,*,tenant_id,principal_id,prompt_text):
 c,j,t,p,pt=client,row["job_id"],tenant_id,principal_id,prompt_text;bu=_hb(c,j,_cr);_cr(c,j,_PS,(_PR,))
 try:
  r=_send_with_retry(bu,_body(pt,newChat=1,mode="task"));gu,tab,rep,ts=_pr(r);gid=_extract_gemini_conv_id(gu,tab)
  cid=str(uuid.uuid4() if gid.startswith("ephemeral-") else uuid.uuid5(uuid.NAMESPACE_URL,f"gemini:{t}:{p}:{gid}"))
  out=_res(cid,gid,gu,tab,r,rep)
  link=_persist(c,j,t,p,cid,gid,gu,tab,_s(r.get("account")),bu,ts,None if ts else (pt,rep),fin=1,out=out)
  if link is not None:out["work_item_link"]=link
  return out
 except Exception as e:_cr(c,j,_OU);raise SOE(_OU,str(e),retryable=0) from e
def run_gemini_session_send(client,row,*,tenant_id,principal_id,conversation_id,prompt_text):
 c,j,i,t,p,pt=client,row["job_id"],conversation_id,tenant_id,principal_id,prompt_text;rt=_rt(c,i,t,p,j);gid,ae=rt["gemini_conv_id"],rt["account_email"]
 with c._get_conv_lock(i):
  bu=_hb(c,j,_st,rt["bridge_url"] or None);r=_dp(c,j,bu,_body(pt,conv=gid,newChat=0,**({"account":ae} if ae else {})))
  try:gu,tab,rep,ts=_pr(r,rt);_persist(c,j,t,p,i,gid,gu,tab,_s(r.get("account"),ae),bu,ts,None if ts else (pt,rep))
  except Exception as e:_st(c,j,_OU);raise (e if isinstance(e,SOE) and e.code=="INTERNAL" else SOE(_OU,str(e),retryable=0)) from e
  _st(c,j,_FN);return _res(i,gid,gu,tab,r,rep)
def run_gemini_op(cl,row,tid,pid,ppath):
 args=json.loads(dict(row).get("arguments_json") or "{}");is_s=row["operation"]=="session.send"
 if _s(args.get("provider"),"chatgpt").strip().lower()!="gemini":
  if not is_s:return None
  with cl._connect() as c:
   if not is_gemini_route(c,row[_C]):return None
 with open(ppath) as f:pt=f.read()
 kw=dict(tenant_id=tid,principal_id=pid,prompt_text=pt)
 return run_gemini_session_send(cl,row,conversation_id=row[_C],**kw) if is_s else run_gemini_session_create(cl,row,**kw)
def read_gemini_snapshot(cl,cid,tid,pid,acct,**kw):
 with cl._connect() as c:
  if not is_gemini_route(c,cid):return None
  r=c.execute(f"SELECT messages_json,complete FROM {_SN} WHERE {_C}=? AND tenant_id=? AND principal_id=? AND account=?",(cid,tid,pid,acct)).fetchone()
 try:m=json.loads(r[0]) if r else None
 except Exception:m=None
 if isinstance(m,list):return cl._paginate_normalized_messages(conversation_id=cid,raw_messages=m,complete=bool(r[1]),**kw)
 raise SOE("NOT_FOUND",cid,retryable=0)
