"""Tests for Gemini bridge runner (#450)."""
import importlib, io, json, os, uuid
from pathlib import Path
from unittest import mock
from urllib import error as uerr
import pytest
from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient, SessionOpsError as SOE
from src.session_ops.direct_client_pkg import gemini_bridge_runner as gbr
from src.session_ops.mcp_server_pkg import schemas

U1, U2, U9, G = "http://127.0.0.1:3391", "http://127.0.0.1:3392", "http://127.0.0.1:3399", "https://gemini.google.com"
po, Q = mock.patch.object, "SELECT messages_json FROM chatgpt_conversation_snapshots WHERE conversation_id=?"

def test_urls_dedup_and_errors():
    assert gbr._parse_bridge_urls("") == gbr._parse_bridge_urls(" , ") == list(gbr._FALLBACK_URLS)
    with mock.patch.dict(os.environ, {"GEMINI_BRIDGE_URLS": " "}): assert importlib.reload(gbr).DEFAULT_GEMINI_BRIDGE_URL == gbr._FALLBACK_URLS[0]
    ok = {"ok": True, "extensionConnected": True, "clients": 1}
    rs = {U1: {**ok, "instanceId": "i1", "port": 3391}, U9: {**ok, "instanceId": "i1", "port": 3399}, "http://ha:3392": {**ok, "port": 3392}, "http://hb:3392": {**ok, "port": 3392}}
    with po(gbr, "DEFAULT_GEMINI_BRIDGE_URLS", list(rs)), po(gbr, "_http_json", side_effect=lambda p, timeout, base_url: rs[base_url]):
        assert [n["bridge_url"] for n in gbr.list_healthy_gemini_bridges()] == [U1, "http://ha:3392", "http://hb:3392"]
    e = uerr.HTTPError("http://x/send", 502, "BG", {}, io.BytesIO(b'{"error":"Timeout waiting for Extension Action"}'))
    with po(gbr.ureq, "urlopen", side_effect=e), pytest.raises(SOE) as ei: gbr._http_json("/send", method="POST", body={"prompt": "hi"})
    assert (ei.value.code, ei.value.retryable) == ("TIMEOUT", False) and "[BRIDGE_ACTION_TIMEOUT]" in str(ei.value)
    btn, rep = gbr._classify_bridge_error("", "Send button not found or remained disabled"), gbr._classify_bridge_error("", "Timed out waiting for Gemini reply")
    assert (btn.code, btn.retryable) == ("TRANSIENT_FAILURE", True) and (rep.code, rep.retryable) == ("TIMEOUT", False) and gbr._classify_bridge_error("", "No tab with id: 9").code == "NOT_FOUND"
    sl, n = [], [0]
    def fb(*a, **k):
        n[0] += 1
        if n[0] < 3: raise btn
        return {"ok": True, "reply": "ok"}
    with po(gbr, "_http_json", side_effect=fb), po(gbr.time, "sleep", side_effect=sl.append):
        assert gbr._send_with_retry(U2, {"prompt": "hi"})["reply"] == "ok" and sl == [1.5, 3.0]
    def ft(p, **k):
        if p.startswith("/state"): return {"ok": True, "uiVariant": "neon", "turns": [1], "isGenerating": True, "errorBanner": "quota"}
        raise rep
    with po(gbr, "_http_json", side_effect=ft), pytest.raises(SOE) as ti: gbr._send_with_retry(U2, {"prompt": "hi", "conv": "c1"})
    assert not ti.value.retryable and "ui=neon" in str(ti.value) and "errorBanner=quota" in str(ti.value)

def test_affinity_corrupt_admission_and_schemas(tmp_path):
    assert "tab-None" not in gbr._extract_gemini_conv_id(f"{G}/", None) and gbr._extract_gemini_conv_id(f"{G}/app/a1", 9) == "a1"
    (tmp_path / "a").mkdir()
    cl = ChatGPTDirectClient(tmp_path / "s.db", repository_root=Path(__file__).resolve().parents[1], accounts_dir=tmp_path / "a", runtime_dir=tmp_path / "r")
    cl._executor = None
    cr = {"url": f"{G}/app/c42", "tabId": 7, "account": "u@e", "reply": "r1", "turns": [{"role": "user", "text": "q1"}, {"role": "model", "text": "r1"}]}
    sr, sh, kw = {"url": f"{G}/app/c42", "tabId": 7, "reply": "r2", "turns": []}, [], dict(tenant_id="t1", principal_id="p1")
    with po(gbr, "check_gemini_bridge_health", side_effect=lambda b=None: (sh.append(b) or {"bridge_url": b or U2})):
        with po(gbr, "_send_with_retry", return_value=cr): cid = gbr.run_gemini_session_create(cl, {"job_id": "j1"}, **kw, prompt_text="q1")["conversation_id"]
        with po(gbr, "_send_with_retry", return_value=sr): gbr.run_gemini_session_send(cl, {"job_id": "j2"}, **kw, conversation_id=cid, prompt_text="q2")
        with cl._connect() as cn:
            assert sh == [None, U2] and len(json.loads(cn.execute(Q, (cid,)).fetchone()[0])) == 4
            cn.execute("UPDATE chatgpt_conversation_snapshots SET messages_json='{bad' WHERE conversation_id=?", (cid,)); cn.commit()
        with po(gbr, "_send_with_retry", return_value=sr), pytest.raises(SOE) as ce: gbr.run_gemini_session_send(cl, {"job_id": "j3"}, **kw, conversation_id=cid, prompt_text="q3")
        with cl._connect() as cn: assert ce.value.code == "INTERNAL" and cn.execute("SELECT messages_json FROM chatgpt_conversation_snapshots WHERE conversation_id=?", (cid,)).fetchone()[0] == "{bad"
    with po(cl, "_active_accounts", return_value=["acct1"]):
        assert cl.enqueue(principal_id="p1", tenant_id="t1", operation="session.send", arguments={"account": "auto", "conversation_id": cid, "prompt": "next"}, idempotency_key=str(uuid.uuid4()))["status"] == "queued"
        for tid, pid, acct, code in (("t2", "p1", "auto", "NOT_FOUND"), ("t1", "p2", "auto", "NOT_FOUND"), ("t1", "p1", "acct1", "CONFLICT")):
            with pytest.raises(SOE) as exc: cl.enqueue(principal_id=pid, tenant_id=tid, operation="session.send", arguments={"account": acct, "conversation_id": cid, "prompt": "x"}, idempotency_key=str(uuid.uuid4()))
            assert exc.value.code == code
    p1, p2 = schemas.TOOL_SCHEMAS["chatgpt.session.create"]["properties"], schemas.TOOL_SCHEMAS["chatgpt.session.send"]["properties"]
    assert p1["provider"]["enum"] == p2["provider"]["enum"] == ["chatgpt", "gemini"] and "prompt" in p1
