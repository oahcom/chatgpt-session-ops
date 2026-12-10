"""Gemini second-provider bridge runner for so-mcp (Scheme A)."""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from typing import Any

from src.session_ops.chatgpt_direct_client import SessionOpsError

DEFAULT_GEMINI_BRIDGE_URLS = [
    u.strip().rstrip("/")
    for u in os.environ.get("GEMINI_BRIDGE_URLS", "http://127.0.0.1:3392,http://127.0.0.1:3391,http://127.0.0.1:3399").split(",")
    if u.strip()
]
DEFAULT_GEMINI_BRIDGE_URL = DEFAULT_GEMINI_BRIDGE_URLS[0]
_GEMINI_CONV_RE = re.compile(r"/app/([A-Za-z0-9_-]+)")


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ensure_gemini_schema(conn: Any) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS gemini_session_routes (
            conversation_id TEXT PRIMARY KEY,
            gemini_conv_id TEXT NOT NULL,
            gemini_url TEXT NOT NULL,
            tab_id INTEGER,
            account_email TEXT NOT NULL DEFAULT '',
            tenant_id TEXT NOT NULL,
            principal_id TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )


def is_gemini_route(conn: Any, conversation_id: str | None) -> bool:
    if not conversation_id:
        return False
    ensure_gemini_schema(conn)
    row = conn.execute(
        "SELECT 1 FROM gemini_session_routes WHERE conversation_id=? LIMIT 1",
        (conversation_id,),
    ).fetchone()
    return row is not None


def _classify_bridge_error(error_code: str, err_msg: str) -> SessionOpsError:
    code = (error_code or "").upper()
    msg = err_msg or "unknown gemini-bridge error"
    if code == "TAB_NOT_FOUND" or re.search(r"No tab with id|Tab \d+ not found", msg, re.I):
        return SessionOpsError("NOT_FOUND", f"gemini-bridge [TAB_NOT_FOUND]: {msg}", retryable=False)
    if code == "SEND_BUTTON_NOT_READY" or re.search(r"Send button not found or remained disabled", msg, re.I):
        return SessionOpsError("TRANSIENT_FAILURE", f"gemini-bridge [SEND_BUTTON_NOT_READY]: {msg}", retryable=True)
    if code in ("BRIDGE_ACTION_TIMEOUT", "GEMINI_REPLY_TIMEOUT") or re.search(
        r"Timeout waiting for extension action|Timed out waiting for Gemini reply", msg, re.I
    ):
        resolved_code = code or ("BRIDGE_ACTION_TIMEOUT" if "extension action" in msg else "GEMINI_REPLY_TIMEOUT")
        return SessionOpsError("TIMEOUT", f"gemini-bridge [{resolved_code}]: {msg}", retryable=True)
    if code == "EXTENSION_DISCONNECTED" or re.search(r"not connected|disconnected", msg, re.I):
        return SessionOpsError("DEPENDENCY_UNAVAILABLE", f"gemini-bridge [EXTENSION_DISCONNECTED]: {msg}", retryable=True)
    return SessionOpsError("DEPENDENCY_UNAVAILABLE", f"gemini-bridge [{code or 'BRIDGE_ERROR'}]: {msg}", retryable=True)


def _http_json(
    path: str,
    *,
    method: str = "GET",
    body: dict[str, Any] | None = None,
    timeout: int = 200,
    base_url: str = DEFAULT_GEMINI_BRIDGE_URL,
) -> dict[str, Any]:
    url = f"{base_url}{path}"
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json; charset=utf-8"} if body is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        err_code = ""
        try:
            parsed = json.loads(raw)
            err_msg = parsed.get("error") or f"HTTP {exc.code}"
            err_code = str(parsed.get("errorCode") or "")
        except Exception:
            err_msg = f"HTTP {exc.code}: {raw[:200]}"
        raise _classify_bridge_error(err_code, err_msg) from exc
    except urllib.error.URLError as exc:
        raise SessionOpsError("DEPENDENCY_UNAVAILABLE", f"gemini-bridge unreachable at {base_url}: {exc.reason}", retryable=True) from exc
    if not isinstance(payload, dict) or payload.get("ok") is False:
        err_msg = str(payload.get("error") if isinstance(payload, dict) else "invalid gemini-bridge response")
        err_code = str(payload.get("errorCode") or "") if isinstance(payload, dict) else ""
        raise _classify_bridge_error(err_code, err_msg)
    return payload


def _bridge_instance_key(health: dict[str, Any], url: str) -> str:
    if health.get("instanceId"):
        return f"id:{health['instanceId']}"
    if health.get("port") is not None and health.get("clients") is not None:
        return f"port:{health['port']}:clients:{health['clients']}"
    return f"url:{url}"


def list_healthy_gemini_bridges(base_url: str | None = None) -> list[dict[str, Any]]:
    urls = [base_url] if base_url else DEFAULT_GEMINI_BRIDGE_URLS
    healthy: list[dict[str, Any]] = []
    seen_instances: set[str] = set()
    last_err: SessionOpsError | None = None
    for url in urls:
        try:
            health = _http_json("/health", timeout=5, base_url=url)
            if health.get("extensionConnected"):
                inst_key = _bridge_instance_key(health, url)
                if inst_key in seen_instances:
                    continue
                seen_instances.add(inst_key)
                healthy.append({"bridge_url": url, **health})
        except SessionOpsError as exc:
            last_err = exc
    if healthy:
        return healthy
    if last_err is not None:
        raise last_err
    raise SessionOpsError("DEPENDENCY_UNAVAILABLE", "no gemini-bridge node has connected extensions", retryable=True)


def check_gemini_bridge_health(base_url: str | None = None) -> dict[str, Any]:
    return list_healthy_gemini_bridges(base_url)[0]


def _pick_healthy_bridge_url() -> str:
    return check_gemini_bridge_health()["bridge_url"]


def _probe_state_diag(bridge_url: str, conv: str | None = None) -> str:
    if not conv:
        return ""
    try:
        q = urllib.parse.urlencode({"conv": conv})
        st = _http_json(f"/state?{q}", timeout=6, base_url=bridge_url)
        parts = [
            f"ui={st.get('uiVariant')}",
            f"turns={len(st.get('turns') or [])}",
            f"generating={st.get('isGenerating')}",
        ]
        pa = st.get("pendingApproval") or {}
        if pa.get("hasPending"):
            parts.append(f"pendingApproval={pa.get('buttons')}")
        if st.get("errorBanner"):
            parts.append(f"errorBanner={str(st['errorBanner'])[:120]}")
        return " (" + ", ".join(parts) + ")"
    except Exception:
        return ""


def _send_with_retry(bridge_url: str, body: dict[str, Any], timeout: int = 200) -> dict[str, Any]:
    backoff_delays = (1.5, 3.0)
    attempt = 0
    while True:
        try:
            return _http_json("/send", method="POST", body=body, timeout=timeout, base_url=bridge_url)
        except SessionOpsError as exc:
            msg = str(exc)
            if "[SEND_BUTTON_NOT_READY]" in msg and attempt < len(backoff_delays):
                time.sleep(backoff_delays[attempt])
                attempt += 1
                continue
            if exc.code == "TIMEOUT":
                diag = _probe_state_diag(bridge_url, body.get("conv"))
                if diag:
                    raise SessionOpsError(exc.code, f"{msg}{diag}", retryable=exc.retryable) from exc
            raise


def _gemini_uuid(gemini_conv_id: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"gemini:{gemini_conv_id}"))


def _extract_gemini_conv_id(url: str, fallback_tab_id: Any = None) -> str:
    m = _GEMINI_CONV_RE.search(url or "")
    if m:
        return m.group(1)
    return f"tab-{fallback_tab_id}"


def _persist_gemini_state(
    client: Any,
    *,
    job_id: str,
    tenant_id: str,
    principal_id: str,
    conv_uuid: str,
    gemini_conv_id: str,
    gemini_url: str,
    tab_id: Any,
    account_email: str,
    turns: list[dict[str, Any]],
) -> None:
    now_ts = _now_iso()
    normalized_msgs = []
    for idx, t in enumerate(turns or []):
        role = "assistant" if str(t.get("role", "")).lower() in ("model", "assistant") else "user"
        normalized_msgs.append(
            {
                "message_id": f"{conv_uuid}_{idx}",
                "role": role,
                "content": str(t.get("text") or ""),
                "created_at": now_ts,
            }
        )
    messages_json = json.dumps(normalized_msgs, ensure_ascii=False)
    with client._db_lock, client._connect() as conn:
        ensure_gemini_schema(conn)
        conn.execute(
            """
            INSERT INTO gemini_session_routes
                (conversation_id, gemini_conv_id, gemini_url, tab_id, account_email, tenant_id, principal_id, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(conversation_id) DO UPDATE SET
                gemini_conv_id=excluded.gemini_conv_id,
                gemini_url=excluded.gemini_url,
                tab_id=excluded.tab_id,
                account_email=CASE WHEN excluded.account_email != '' THEN excluded.account_email ELSE gemini_session_routes.account_email END,
                updated_at=excluded.updated_at
            """,
            (conv_uuid, gemini_conv_id, gemini_url, tab_id, account_email or "", tenant_id, principal_id, now_ts, now_ts),
        )
        conn.execute(
            """
            INSERT INTO chatgpt_session_owners (conversation_id, tenant_id, principal_id, account, created_at)
            VALUES (?, ?, ?, 'gemini', ?)
            ON CONFLICT(conversation_id) DO NOTHING
            """,
            (conv_uuid, tenant_id, principal_id, now_ts),
        )
        conn.execute(
            """
            INSERT INTO chatgpt_conversation_snapshots
                (conversation_id, tenant_id, principal_id, account, schema_version, snapshot_epoch, snapshot_seq, messages_json, complete, source, source_job_id, captured_at)
            VALUES (?, ?, ?, 'gemini', 1, 1, 1, ?, 1, 'gemini_bridge', ?, ?)
            ON CONFLICT(conversation_id) DO UPDATE SET
                snapshot_seq=chatgpt_conversation_snapshots.snapshot_seq + 1,
                messages_json=excluded.messages_json,
                complete=1,
                source='gemini_bridge',
                source_job_id=excluded.source_job_id,
                captured_at=excluded.captured_at
            """,
            (conv_uuid, tenant_id, principal_id, messages_json, job_id, now_ts),
        )


def run_gemini_session_create(
    client: Any,
    row: Any,
    *,
    tenant_id: str,
    principal_id: str,
    prompt_text: str,
) -> dict[str, Any]:
    bridge_url = _pick_healthy_bridge_url()
    res = _send_with_retry(
        bridge_url,
        {
            "prompt": prompt_text,
            "newChat": True,
            "model": "neon",
            "mode": "task",
            "wait": True,
            "timeoutMs": 180000,
        },
        timeout=200,
    )
    gemini_url = str(res.get("url") or "")
    tab_id = res.get("tabId")
    gemini_conv_id = _extract_gemini_conv_id(gemini_url, tab_id)
    conv_uuid = _gemini_uuid(gemini_conv_id)
    account_email = str(res.get("account") or "")
    reply = str(res.get("reply") or "")
    turns = res.get("turns") or [{"index": 0, "role": "user", "text": prompt_text}, {"index": 1, "role": "model", "text": reply}]
    _persist_gemini_state(
        client,
        job_id=row["job_id"],
        tenant_id=tenant_id,
        principal_id=principal_id,
        conv_uuid=conv_uuid,
        gemini_conv_id=gemini_conv_id,
        gemini_url=gemini_url,
        tab_id=tab_id,
        account_email=account_email,
        turns=turns,
    )
    return {
        "conversation_id": conv_uuid,
        "account": "gemini",
        "provider": "gemini",
        "gemini_conv_id": gemini_conv_id,
        "gemini_url": gemini_url,
        "tab_id": tab_id,
        "model": res.get("model"),
        "mode": res.get("mode"),
        "_harvest_reply": reply,
    }


def run_gemini_session_send(
    client: Any,
    row: Any,
    *,
    tenant_id: str,
    principal_id: str,
    conversation_id: str,
    prompt_text: str,
) -> dict[str, Any]:
    with client._connect() as conn:
        ensure_gemini_schema(conn)
        route = conn.execute(
            "SELECT gemini_conv_id, gemini_url, tab_id, account_email, tenant_id, principal_id FROM gemini_session_routes WHERE conversation_id=?",
            (conversation_id,),
        ).fetchone()
    if route is None:
        raise SessionOpsError("NOT_FOUND", f"Gemini route not found for conversation {conversation_id}")
    if route["tenant_id"] != tenant_id or route["principal_id"] != principal_id:
        raise SessionOpsError("PERMISSION_DENIED", "Gemini conversation is not owned by this principal")

    send_body: dict[str, Any] = {
        "prompt": prompt_text,
        "conv": route["gemini_conv_id"],
        "newChat": False,
        "model": "neon",
        "wait": True,
        "timeoutMs": 180000,
    }
    if route["account_email"]:
        send_body["account"] = route["account_email"]

    bridge_url = _pick_healthy_bridge_url()
    res = _send_with_retry(bridge_url, send_body, timeout=200)
    gemini_url = str(res.get("url") or route["gemini_url"] or "")
    tab_id = res.get("tabId") or route["tab_id"]
    account_email = str(res.get("account") or route["account_email"] or "")
    reply = str(res.get("reply") or "")
    turns = res.get("turns") or [{"index": 0, "role": "model", "text": reply}]
    _persist_gemini_state(
        client,
        job_id=row["job_id"],
        tenant_id=tenant_id,
        principal_id=principal_id,
        conv_uuid=conversation_id,
        gemini_conv_id=route["gemini_conv_id"],
        gemini_url=gemini_url,
        tab_id=tab_id,
        account_email=account_email,
        turns=turns,
    )
    return {
        "conversation_id": conversation_id,
        "account": "gemini",
        "provider": "gemini",
        "gemini_conv_id": route["gemini_conv_id"],
        "gemini_url": gemini_url,
        "tab_id": tab_id,
        "model": res.get("model"),
        "mode": res.get("mode"),
        "_harvest_reply": reply,
    }
