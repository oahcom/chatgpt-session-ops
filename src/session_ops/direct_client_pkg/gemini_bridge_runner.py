"""Gemini bridge runner for so-mcp."""
from __future__ import annotations
import json,logging,os,re,time,uuid
from pathlib import Path
from urllib import error as uerr,parse as uparse,request as ureq
from src.session_ops.chatgpt_direct_client import SessionOpsError as SOE

_FALLBACK_URLS=tuple(f"http://127.0.0.1:339{x}" for x in "219")
_LOG,_CONV_RE=logging.getLogger("so-mcp"),re.compile(r"/app/([A-Za-z0-9_-]+)")
_DU,_OU,_T="DEPENDENCY_UNAVAILABLE","OUTCOME_UNKNOWN","gemini_session_routes"
_PRE=("unreachable ","[TAB_NOT_FOUND]","[SEND_BUTTON_NOT_READY]","[EXTENSION_DISCONNECTED]")
_ERR_RULES=(
  (("TAB_NOT_FOUND",),r"No tab with id|Tab \d+ not found","NOT_FOUND","TAB_NOT_FOUND",False),
  (("SEND_BUTTON_NOT_READY",),r"Send button not found or remained disabled","TRANSIENT_FAILURE","SEND_BUTTON_NOT_READY",True),
  (("BRIDGE_ACTION_TIMEOUT","GEMINI_REPLY_TIMEOUT"),r"Timeout waiting for extension action|Timed out waiting for Gemini reply","TIMEOUT","",False),
  (("EXTENSION_DISCONNECTED",),r"not connected|disconnected",_DU,"EXTENSION_DISCONNECTED",True),
)
def _parse_bridge_urls(raw):return [u.strip().rstrip("/") for u in (raw or "").split(",") if u.strip()] or list(_FALLBACK_URLS)
DEFAULT_GEMINI_BRIDGE_URLS=_parse_bridge_urls(os.environ.get("GEMINI_BRIDGE_URLS"))
DEFAULT_GEMINI_BRIDGE_URL=DEFAULT_GEMINI_BRIDGE_URLS[0]
def _now():return time.strftime("%Y-%m-%dT%H:%M:%SZ",time.gmtime())
def _s(v,fb=""):return str(v if v not in (None,"") else fb)
def _err(c,t,m,r):return SOE(c,f"gemini-bridge [{t}]: {m}",retryable=r)
def _ok_s(v):return v is None or isinstance(v,str)
def _st(cl,j,s):cl._set_session_send_attempt_state(j,s)
def _body(p,**k):return {"prompt":p,"model":"neon","wait":True,"timeoutMs":180000,**k}
def ensure_gemini_schema(c):
  c.execute(f"CREATE TABLE IF NOT EXISTS {_T}(conversation_id TEXT PRIMARY KEY,gemini_conv_id TEXT NOT NULL,gemini_url TEXT NOT NULL,tab_id INTEGER,account_email TEXT NOT NULL DEFAULT '',tenant_id TEXT NOT NULL,principal_id TEXT NOT NULL,created_at TEXT NOT NULL,updated_at TEXT NOT NULL,bridge_url TEXT NOT NULL DEFAULT '')")
  if "bridge_url" not in {r[1] for r in c.execute(f"PRAGMA table_info({_T})").fetchall()}:c.execute(f"ALTER TABLE {_T} ADD COLUMN bridge_url TEXT NOT NULL DEFAULT ''")
def is_gemini_route(c,cid):
  if not cid:return False
  ensure_gemini_schema(c);return c.execute(f"SELECT 1 FROM {_T} WHERE conversation_id=? LIMIT 1",(cid,)).fetchone() is not None
def _tag(t,c,m):return t or c or ("BRIDGE_ACTION_TIMEOUT" if "extension action" in m.lower() else "GEMINI_REPLY_TIMEOUT")
def _classify_bridge_error(code,msg):
  c,m=_s(code).upper(),_s(msg,"unknown")
  for codes,pat,ec,tag,ret in _ERR_RULES:
    if c in codes or re.search(pat,m,re.I):return _err(ec,_tag(tag,c,m),m,ret)
  return _err(_DU,_s(c,"BRIDGE_ERROR"),m,True)
def _he(e):
  raw=e.read().decode("utf-8",errors="replace")
  try:d=json.loads(raw);return _classify_bridge_error(_s(d.get("errorCode")),_s(d.get("error"),f"HTTP {e.code}"))
  except Exception:return _classify_bridge_error("",f"HTTP {e.code}: {raw[:200]}")
def _http_json(path,*,method="GET",body=None,timeout=200,base_url=DEFAULT_GEMINI_BRIDGE_URL):
  data=json.dumps(body,ensure_ascii=False).encode() if body is not None else None
  hdr={"Content-Type":"application/json"} if body is not None else {}
  try:
    with ureq.urlopen(ureq.Request(f"{base_url}{path}",data=data,headers=hdr,method=method),timeout=timeout) as r:p=json.loads(r.read().decode())
  except uerr.HTTPError as e:raise _he(e) from e
  except uerr.URLError as e:raise SOE(_DU,f"unreachable {base_url}: {e.reason}",retryable=True) from e
  if not isinstance(p,dict) or p.get("ok") is False:
    d=p if isinstance(p,dict) else {};raise _classify_bridge_error(_s(d.get("errorCode")),_s(d.get("error"),"invalid"))
  return p
def _ik(h,u):
  if h.get("instanceId"):return f"id:{h['instanceId']}"
  if h.get("port") is not None and h.get("clients") is not None:return f"host:{uparse.urlparse(u).hostname or ''}:port:{h['port']}:clients:{h['clients']}"
  return f"url:{u}"
def _hlth(u):
  try:h=_http_json("/health",timeout=5,base_url=u)
  except SOE as e:return None,e
  return (h if h.get("extensionConnected") else None),None
def list_healthy_gemini_bridges(base_url=None):
  ok,seen,last=[],set(),None
  for u in ([base_url] if base_url else DEFAULT_GEMINI_BRIDGE_URLS):
    h,e=_hlth(u)
    if e is not None:last=e
    elif h is not None and (k:=_ik(h,u)) not in seen:seen.add(k);ok.append({"bridge_url":u,**h})
  if ok:return ok
  raise last or SOE(_DU,"no healthy gemini-bridge",retryable=True)
def check_gemini_bridge_health(base_url=None):return list_healthy_gemini_bridges(base_url)[0]
def _diag(u,conv):
  if not conv:return ""
  try:
    st=_http_json(f"/state?{uparse.urlencode({'conv':conv})}",timeout=6,base_url=u)
    ps=[f"ui={st.get('uiVariant')}",f"turns={len(st.get('turns') or [])}",f"generating={st.get('isGenerating')}"]
    if (pa:=st.get("pendingApproval") or {}).get("hasPending"):ps.append(f"pendingApproval={pa.get('buttons')}")
    if st.get("errorBanner"):ps.append(f"errorBanner={str(st['errorBanner'])[:120]}")
    return f" ({', '.join(ps)})"
  except Exception:return ""
def _se(u,b,e,i,ds):
  if "[SEND_BUTTON_NOT_READY]" in str(e) and i<len(ds):time.sleep(ds[i]);return True
  if e.code=="TIMEOUT" and (d:=_diag(u,b.get("conv"))):raise SOE(e.code,f"{e}{d}",retryable=e.retryable) from e
  raise e
def _send_with_retry(burl,body,timeout=200):
  ds,i=(1.5,3.0),0
  while True:
    try:return _http_json("/send",method="POST",body=body,timeout=timeout,base_url=burl)
    except SOE as e:
      if _se(burl,body,e,i,ds):i+=1
def _extract_gemini_conv_id(url,tab_id=None):
  if m:=_CONV_RE.search(_s(url)):return m.group(1)
  eph=f"ephemeral-{uuid.uuid4().hex}";_LOG.warning("missing /app/<id> %r %r %s",url,tab_id,eph);return eph
def _lm(c,cid):
  snap=c.execute("SELECT messages_json FROM chatgpt_conversation_snapshots WHERE conversation_id=?",(cid,)).fetchone()
  if not snap or not snap["messages_json"]:return []
  try:p=json.loads(snap["messages_json"]);assert isinstance(p,list);return list(p)
  except Exception as e:raise SOE("INTERNAL",f"corrupt snapshot {cid}",retryable=False) from e
def _am(c,cid,pr,rep,now):
  ms=_lm(c,cid);seen,i={_s(m.get("message_id")) for m in ms if isinstance(m,dict)},len(ms)
  for role,text in (("user",pr),("assistant",rep)):
    if not text:continue
    while f"{cid}_{i}" in seen:i+=1
    seen.add(f"{cid}_{i}");ms.append({"message_id":f"{cid}_{i}","role":role,"content":text,"created_at":now});i+=1
  return ms
def _ct(ts):
  if ts is None:return []
  if not isinstance(ts,list):raise ValueError("invalid turns")
  for t in ts:
    if not isinstance(t,dict) or not _ok_s(t.get("role")) or not _ok_s(t.get("text")):raise ValueError("invalid turn")
  return ts
def _t2m(cid,ts,now):return [{"message_id":f"{cid}_{i}","role":"assistant" if _s(t.get("role")).lower() in ("model","assistant") else "user","content":_s(t.get("text")),"created_at":now} for i,t in enumerate(_ct(ts))]
def _persist(cl,jid,tid,pid,cid,gid,gurl,tab,acct,burl,ts,app=None):
  now=_now()
  with cl._db_lock,cl._connect() as c:
    ensure_gemini_schema(c);ms=_t2m(cid,ts,now) if ts else _am(c,cid,*(app or ("","")),now)
    c.execute(f"INSERT INTO {_T} VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(conversation_id) DO UPDATE SET gemini_conv_id=excluded.gemini_conv_id,gemini_url=excluded.gemini_url,tab_id=excluded.tab_id,account_email=COALESCE(NULLIF(excluded.account_email,''),account_email),updated_at=excluded.updated_at,bridge_url=COALESCE(NULLIF(excluded.bridge_url,''),bridge_url)",(cid,gid,gurl,tab,_s(acct),tid,pid,now,now,_s(burl)))
    c.execute("INSERT OR IGNORE INTO chatgpt_session_owners VALUES(?,?,?,'gemini',?)",(cid,tid,pid,now))
    cl._upsert_conversation_snapshot_in_conn(c,conversation_id=cid,tenant_id=tid,principal_id=pid,account="gemini",messages=ms,complete=True,source="gemini_bridge",source_job_id=jid,captured_at=now)
def _res(cid,gid,gurl,tab,r,rep):return dict(conversation_id=cid,account="gemini",provider="gemini",gemini_conv_id=gid,gemini_url=gurl,tab_id=tab,model=r.get("model"),mode=r.get("mode"),_harvest_reply=rep)
def _rt(cl,cid,tid,pid):
  with cl._connect() as c:
    ensure_gemini_schema(c);rt=c.execute(f"SELECT * FROM {_T} WHERE conversation_id=?",(cid,)).fetchone()
  if rt is None:raise SOE("NOT_FOUND",f"route not found: {cid}")
  if rt["tenant_id"]!=tid or rt["principal_id"]!=pid:raise SOE("PERMISSION_DENIED","route not owned")
  return rt
def _pr(r,rt=None):
  if not isinstance(r,dict):raise ValueError("invalid response")
  return _s(r.get("url"),rt["gemini_url"] if rt else ""),r.get("tabId",rt["tab_id"]) if rt else r.get("tabId"),_s(r.get("reply")),_ct(r.get("turns"))
def _dp(cl,jid,burl,body):
  _st(cl,jid,"DISPATCH_ARMED")
  try:return _send_with_retry(burl,body)
  except Exception as e:
    if isinstance(e,SOE) and any(m in str(e) for m in _PRE):_st(cl,jid,"NOT_SUBMITTED");raise
    _st(cl,jid,_OU);raise SOE(_OU,str(e) or "send outcome unknown",retryable=False) from e
def run_gemini_session_create(client,row,*,tenant_id,principal_id,prompt_text):
  burl=check_gemini_bridge_health()["bridge_url"];r=_send_with_retry(burl,_body(prompt_text,newChat=True,mode="task"))
  gurl,tab,rep,ts=_pr(r);gid=_extract_gemini_conv_id(gurl,tab)
  cid=str(uuid.uuid4()) if gid.startswith("ephemeral-") else str(uuid.uuid5(uuid.NAMESPACE_URL,f"gemini:{tenant_id}:{principal_id}:{gid}"))
  _persist(client,row["job_id"],tenant_id,principal_id,cid,gid,gurl,tab,_s(r.get("account")),burl,ts or [{"role":"user","text":prompt_text},{"role":"model","text":rep}])
  return _res(cid,gid,gurl,tab,r,rep)
def run_gemini_session_send(client,row,*,tenant_id,principal_id,conversation_id,prompt_text):
  rt,jid=_rt(client,conversation_id,tenant_id,principal_id),row["job_id"];gid,ae=rt["gemini_conv_id"],rt["account_email"]
  with client._get_conv_lock(conversation_id):
    try:burl=check_gemini_bridge_health(rt["bridge_url"] or None)["bridge_url"]
    except Exception:_st(client,jid,"NOT_SUBMITTED");raise
    body=_body(prompt_text,conv=gid,newChat=False)
    if ae:body["account"]=ae
    r=_dp(client,jid,burl,body)
    try:gurl,tab,rep,ts=_pr(r,rt);_persist(client,jid,tenant_id,principal_id,conversation_id,gid,gurl,tab,_s(r.get("account"),ae),burl,ts,None if ts else (prompt_text,rep))
    except Exception as e:
      _st(client,jid,_OU)
      if isinstance(e,SOE) and e.code=="INTERNAL":raise
      raise SOE(_OU,f"post-send error: {e}",retryable=False) from e
    _st(client,jid,"FINALIZED");return _res(conversation_id,gid,gurl,tab,r,rep)
def run_gemini_op(cl,row,tid,pid,ppath):
  args=json.loads(dict(row).get("arguments_json") or "{}");is_s=row["operation"]=="session.send"
  if _s(args.get("provider"),"chatgpt").strip().lower()!="gemini":
    if not is_s:return None
    with cl._connect() as c:
      if not is_gemini_route(c,row["conversation_id"]):return None
  kw=dict(tenant_id=tid,principal_id=pid,prompt_text=Path(ppath).read_text(encoding="utf-8"))
  return run_gemini_session_send(cl,row,conversation_id=row["conversation_id"],**kw) if is_s else run_gemini_session_create(cl,row,**kw)
