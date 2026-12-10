"""Gemini second-provider bridge runner for so-mcp."""
from __future__ import annotations

import json, logging, os, re, time, uuid
from datetime import datetime, timezone
from typing import Any
from urllib import error as uerr, parse as uparse, request as ureq
from src.session_ops.chatgpt_direct_client import SessionOpsError

_FALLBACK_URLS = ("http://127.0.0.1:3392", "http://127.0.0.1:3391", "http://127.0.0.1:3399")
_LOG, _CONV_RE = logging.getLogger("so-mcp"), re.compile(r"/app/([A-Za-z0-9_-]+)")
_ERR_RULES = (
    (("TAB_NOT_FOUND",), r"No tab with id|Tab \d+ not found", "NOT_FOUND", "TAB_NOT_FOUND", False),
    (("SEND_BUTTON_NOT_READY",), r"Send button not found or remained disabled", "TRANSIENT_FAILURE", "SEND_BUTTON_NOT_READY", True),
    (("BRIDGE_ACTION_TIMEOUT", "GEMINI_REPLY_TIMEOUT"), r"Timeout waiting for extension action|Timed out waiting for Gemini reply", "TIMEOUT", "", False),
    (("EXTENSION_DISCONNECTED",), r"not connected|disconnected", "DEPENDENCY_UNAVAILABLE", "EXTENSION_DISCONNECTED", True),
)


def _parse_bridge_urls(raw: str | None) -> list[str]:
    return [u.strip().rstrip("/") for u in (raw or "").split(",") if u.strip()] or list(_FALLBACK_URLS)


DEFAULT_GEMINI_BRIDGE_URLS = _parse_bridge_urls(os.environ.get("GEMINI_BRIDGE_URLS"))
DEFAULT_GEMINI_BRIDGE_URL = DEFAULT_GEMINI_BRIDGE_URLS[0]


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _err(code: str, tag: str, msg: str, retryable: bool) -> SessionOpsError:
    return SessionOpsError(code, f"gemini-bridge [{tag}]: {msg}", retryable=retryable)


def ensure_gemini_schema(conn: Any) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS gemini_session_routes("
        "conversation_id TEXT PRIMARY KEY,gemini_conv_id TEXT NOT NULL,gemini_url TEXT NOT NULL,"
        "tab_id INTEGER,account_email TEXT NOT NULL DEFAULT '',tenant_id TEXT NOT NULL,"
        "principal_id TEXT NOT NULL,created_at TEXT NOT NULL,updated_at TEXT NOT NULL)"
    )


def is_gemini_route(conn: Any, conversation_id: str | None) -> bool:
    if not conversation_id:
        return False
    ensure_gemini_schema(conn)
    return conn.execute("SELECT 1 FROM gemini_session_routes WHERE conversation_id=? LIMIT 1", (conversation_id,)).fetchone() is not None


def _classify_bridge_error(error_code: str, err_msg: str) -> SessionOpsError:
    c, m = (error_code or "").upper(), err_msg or "unknown gemini-bridge error"
    for codes, pat, ec, tag, ret in _ERR_RULES:
        if c in codes or re.search(pat, m, re.I):
            t = tag or c or ("BRIDGE_ACTION_TIMEOUT" if "extension action" in m.lower() else "GEMINI_REPLY_TIMEOUT")
            return _err(ec, t, m, ret)
    return _err("DEPENDENCY_UNAVAILABLE", c or "BRIDGE_ERROR", m, True)


def _http_json(path: str, *, method: str = "GET", body=None, timeout: int = 200, base_url: str = DEFAULT_GEMINI_BRIDGE_URL) -> dict[str, Any]:
    data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
    hdr = {"Content-Type": "application/json; charset=utf-8"} if body is not None else {}
    try:
        with ureq.urlopen(ureq.Request(f"{base_url}{path}", data=data, headers=hdr, method=method), timeout=timeout) as r:
            p = json.loads(r.read().decode())
    except uerr.HTTPError as e:
        raw, code = e.read().decode("utf-8", errors="replace"), ""
        try:
            d = json.loads(raw)
            msg, code = d.get("error") or f"HTTP {e.code}", str(d.get("errorCode") or "")
        except Exception:
            msg = f"HTTP {e.code}: {raw[:200]}"
        raise _classify_bridge_error(code, msg) from e
    except uerr.URLError as e:
        raise SessionOpsError("DEPENDENCY_UNAVAILABLE", f"gemini-bridge unreachable at {base_url}: {e.reason}", retryable=True) from e
    if not isinstance(p, dict) or p.get("ok") is False:
        d = p if isinstance(p, dict) else {}
        raise _classify_bridge_error(str(d.get("errorCode") or ""), str(d.get("error") or "invalid gemini-bridge response"))
    return p


def _bridge_instance_key(h: dict[str, Any], url: str) -> str:
    if h.get("instanceId"):
        return f"id:{h['instanceId']}"
    if h.get("port") is not None and h.get("clients") is not None:
        return f"host:{uparse.urlparse(url).hostname or ''}:port:{h['port']}:clients:{h['clients']}"
    return f"url:{url}"


def _health(url: str):
    try:
        h = _http_json("/health", timeout=5, base_url=url)
    except SessionOpsError as e:
        return None, e
    return (h if h.get("extensionConnected") else None), None


def list_healthy_gemini_bridges(base_url: str | None = None) -> list[dict[str, Any]]:
    ok, seen, last = [], set(), None
    for url in ([base_url] if base_url else DEFAULT_GEMINI_BRIDGE_URLS):
        h, e = _health(url)
        if e is not None:
            last = e
        elif h is not None and (k := _bridge_instance_key(h, url)) not in seen:
            seen.add(k)
            ok.append({"bridge_url": url, **h})
    if ok:
        return ok
    raise last or SessionOpsError("DEPENDENCY_UNAVAILABLE", "no gemini-bridge node has connected extensions", retryable=True)


def check_gemini_bridge_health(base_url: str | None = None) -> dict[str, Any]:
    return list_healthy_gemini_bridges(base_url)[0]


def _diag(url: str, conv: str | None) -> str:
    if not conv:
        return ""
    try:
        st = _http_json(f"/state?{uparse.urlencode({'conv': conv})}", timeout=6, base_url=url)
        ps = [f"ui={st.get('uiVariant')}", f"turns={len(st.get('turns') or [])}", f"generating={st.get('isGenerating')}"]
        if (pa := st.get("pendingApproval") or {}).get("hasPending"):
            ps.append(f"pendingApproval={pa.get('buttons')}")
        if st.get("errorBanner"):
            ps.append(f"errorBanner={str(st['errorBanner'])[:120]}")
        return f" ({', '.join(ps)})"
    except Exception:
        return ""


def _on_send_err(url: str, body: dict[str, Any], e: SessionOpsError, i: int, delays: tuple[float, ...]) -> bool:
    if "[SEND_BUTTON_NOT_READY]" in str(e) and i < len(delays):
        time.sleep(delays[i])
        return True
    if e.code == "TIMEOUT" and (d := _diag(url, body.get("conv"))):
        raise SessionOpsError(e.code, f"{e}{d}", retryable=e.retryable) from e
    raise e


def _send_with_retry(bridge_url: str, body: dict[str, Any], timeout: int = 200) -> dict[str, Any]:
    delays, i = (1.5, 3.0), 0
    while True:
        try:
            return _http_json("/send", method="POST", body=body, timeout=timeout, base_url=bridge_url)
        except SessionOpsError as e:
            if _on_send_err(bridge_url, body, e, i, delays):
                i += 1


def _extract_gemini_conv_id(url: str, tab_id: Any = None) -> str:
    if m := _CONV_RE.search(url or ""):
        return m.group(1)
    eph = f"ephemeral-{uuid.uuid4().hex}"
    _LOG.warning("gemini-bridge missing /app/<id> url=%r tab=%r; using %s", url, tab_id, eph)
    return eph


def _append_msgs(client, cid: str, prompt: str, reply: str, now: str) -> list[dict[str, Any]]:
    msgs: list[dict[str, Any]] = []
    with client._connect() as conn:
        snap = conn.execute("SELECT messages_json FROM chatgpt_conversation_snapshots WHERE conversation_id=?", (cid,)).fetchone()
    if snap and snap["messages_json"]:
        try:
            p = json.loads(snap["messages_json"])
            msgs = list(p) if isinstance(p, list) else []
        except Exception:
            msgs = []
    seen, i = {str(m.get("message_id") or "") for m in msgs if isinstance(m, dict)}, len(msgs)
    for role, text in (("user", prompt), ("assistant", reply)):
        if not text:
            continue
        while f"{cid}_{i}" in seen:
            i += 1
        seen.add(f"{cid}_{i}")
        msgs.append({"message_id": f"{cid}_{i}", "role": role, "content": text, "created_at": now})
        i += 1
    return msgs


def _persist(client, job_id, tid, pid, cid, gid, gurl, tab_id, acct, turns, msgs=None) -> None:
    now = _now()
    if msgs is None:
        msgs = [{"message_id": f"{cid}_{i}", "role": "assistant" if str(t.get("role", "")).lower() in ("model", "assistant") else "user", "content": str(t.get("text") or ""), "created_at": now} for i, t in enumerate(turns or [])]
    with client._db_lock, client._connect() as conn:
        ensure_gemini_schema(conn)
        conn.execute(
            "INSERT INTO gemini_session_routes VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(conversation_id) DO UPDATE SET "
            "gemini_conv_id=excluded.gemini_conv_id,gemini_url=excluded.gemini_url,tab_id=excluded.tab_id,"
            "account_email=CASE WHEN excluded.account_email!='' THEN excluded.account_email ELSE account_email END,updated_at=excluded.updated_at",
            (cid, gid, gurl, tab_id, acct or "", tid, pid, now, now),
        )
        conn.execute("INSERT INTO chatgpt_session_owners(conversation_id,tenant_id,principal_id,account,created_at) VALUES(?,?,?,'gemini',?) ON CONFLICT(conversation_id) DO NOTHING", (cid, tid, pid, now))
        conn.execute(
            "INSERT INTO chatgpt_conversation_snapshots(conversation_id,tenant_id,principal_id,account,schema_version,snapshot_epoch,snapshot_seq,messages_json,complete,source,source_job_id,captured_at) "
            "VALUES(?,?,?,'gemini',1,1,1,?,1,'gemini_bridge',?,?) ON CONFLICT(conversation_id) DO UPDATE SET "
            "snapshot_seq=snapshot_seq+1,messages_json=excluded.messages_json,complete=1,source='gemini_bridge',source_job_id=excluded.source_job_id,captured_at=excluded.captured_at",
            (cid, tid, pid, json.dumps(msgs, ensure_ascii=False), job_id, now),
        )


def _res(cid, gid, gurl, tab_id, r, reply) -> dict[str, Any]:
    return {"conversation_id": cid, "account": "gemini", "provider": "gemini", "gemini_conv_id": gid, "gemini_url": gurl, "tab_id": tab_id, "model": r.get("model"), "mode": r.get("mode"), "_harvest_reply": reply}


def run_gemini_session_create(client: Any, row: Any, *, tenant_id: str, principal_id: str, prompt_text: str) -> dict[str, Any]:
    r = _send_with_retry(check_gemini_bridge_health()["bridge_url"], {"prompt": prompt_text, "newChat": True, "model": "neon", "mode": "task", "wait": True, "timeoutMs": 180000})
    gurl, tab_id, reply = str(r.get("url") or ""), r.get("tabId"), str(r.get("reply") or "")
    gid = _extract_gemini_conv_id(gurl, tab_id)
    cid = str(uuid.uuid4()) if gid.startswith("ephemeral-") else str(uuid.uuid5(uuid.NAMESPACE_URL, f"gemini:{gid}"))
    turns = r.get("turns") or [{"index": 0, "role": "user", "text": prompt_text}, {"index": 1, "role": "model", "text": reply}]
    _persist(client, row["job_id"], tenant_id, principal_id, cid, gid, gurl, tab_id, str(r.get("account") or ""), turns)
    return _res(cid, gid, gurl, tab_id, r, reply)


def run_gemini_session_send(client: Any, row: Any, *, tenant_id: str, principal_id: str, conversation_id: str, prompt_text: str) -> dict[str, Any]:
    with client._connect() as conn:
        ensure_gemini_schema(conn)
        rt = conn.execute("SELECT gemini_conv_id,gemini_url,tab_id,account_email,tenant_id,principal_id FROM gemini_session_routes WHERE conversation_id=?", (conversation_id,)).fetchone()
    if rt is None:
        raise SessionOpsError("NOT_FOUND", f"Gemini route not found for conversation {conversation_id}")
    if rt["tenant_id"] != tenant_id or rt["principal_id"] != principal_id:
        raise SessionOpsError("PERMISSION_DENIED", "Gemini conversation is not owned by this principal")
    body: dict[str, Any] = {"prompt": prompt_text, "conv": rt["gemini_conv_id"], "newChat": False, "model": "neon", "wait": True, "timeoutMs": 180000}
    if rt["account_email"]:
        body["account"] = rt["account_email"]
    r = _send_with_retry(check_gemini_bridge_health()["bridge_url"], body)
    gurl, tab_id, reply = str(r.get("url") or rt["gemini_url"] or ""), r.get("tabId") or rt["tab_id"], str(r.get("reply") or "")
    turns = r.get("turns") or []
    msgs = None if turns else _append_msgs(client, conversation_id, prompt_text, reply, _now())
    _persist(client, row["job_id"], tenant_id, principal_id, conversation_id, rt["gemini_conv_id"], gurl, tab_id, str(r.get("account") or rt["account_email"] or ""), turns, msgs)
    return _res(conversation_id, rt["gemini_conv_id"], gurl, tab_id, r, reply)
