"""Unit tests for Gemini bridge runner (Issue #450)."""
import importlib, io, json, os, sqlite3, threading
from contextlib import contextmanager
from unittest import mock
from urllib import error as uerr
import pytest
from src.session_ops.chatgpt_direct_client import SessionOpsError
from src.session_ops.direct_client_pkg import gemini_bridge_runner as gbr
from src.session_ops.mcp_server_pkg import schemas

U1, U2, U9, G = "http://127.0.0.1:3391", "http://127.0.0.1:3392", "http://127.0.0.1:3399", "https://gemini.google.com"


class _DB:
    def __init__(self):
        self._db_lock, self._conn = threading.Lock(), sqlite3.connect(":memory:", check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(
            "CREATE TABLE chatgpt_session_owners(conversation_id TEXT PRIMARY KEY,tenant_id TEXT,principal_id TEXT,account TEXT,created_at TEXT);"
            "CREATE TABLE chatgpt_conversation_snapshots(conversation_id TEXT PRIMARY KEY,tenant_id TEXT,principal_id TEXT,account TEXT,"
            "schema_version INT,snapshot_epoch INT,snapshot_seq INT,messages_json TEXT,complete INT,source TEXT,source_job_id TEXT,captured_at TEXT);"
        )

    @contextmanager
    def _connect(self):
        yield self._conn
        self._conn.commit()


def test_urls_and_dedup():
    assert gbr._parse_bridge_urls("") == gbr._parse_bridge_urls(" , ") == list(gbr._FALLBACK_URLS)
    with mock.patch.dict(os.environ, {"GEMINI_BRIDGE_URLS": " "}):
        assert importlib.reload(gbr).DEFAULT_GEMINI_BRIDGE_URL == gbr._FALLBACK_URLS[0]
    ok = {"ok": True, "extensionConnected": True, "clients": 1}
    rs = {U1: {**ok, "instanceId": "i1", "port": 3391}, U9: {**ok, "instanceId": "i1", "port": 3399}, "http://ha:3392": {**ok, "port": 3392}, "http://hb:3392": {**ok, "port": 3392}}
    with mock.patch.object(gbr, "DEFAULT_GEMINI_BRIDGE_URLS", list(rs)), mock.patch.object(gbr, "_http_json", side_effect=lambda p, timeout, base_url: rs[base_url]):
        assert [n["bridge_url"] for n in gbr.list_healthy_gemini_bridges()] == [U1, "http://ha:3392", "http://hb:3392"]


def test_errors_502_retry_and_diag():
    e = uerr.HTTPError("http://x/send", 502, "BG", {}, io.BytesIO(b'{"error":"Timeout waiting for Extension Action"}'))
    with mock.patch.object(gbr.ureq, "urlopen", side_effect=e), pytest.raises(SessionOpsError) as ei:
        gbr._http_json("/send", method="POST", body={"prompt": "hi"})
    assert (ei.value.code, ei.value.retryable) == ("TIMEOUT", False) and "[BRIDGE_ACTION_TIMEOUT]" in str(ei.value)
    nf, btn = gbr._classify_bridge_error("", "No tab with id: 9"), gbr._classify_bridge_error("", "Send button not found or remained disabled")
    rep, dis = gbr._classify_bridge_error("", "Timed out waiting for Gemini reply"), gbr._classify_bridge_error("EXTENSION_DISCONNECTED", "disconnected")
    assert (nf.code, nf.retryable) == ("NOT_FOUND", False) and (btn.code, btn.retryable) == ("TRANSIENT_FAILURE", True)
    assert (rep.code, rep.retryable) == ("TIMEOUT", False) and (dis.code, dis.retryable) == ("DEPENDENCY_UNAVAILABLE", True)
    sl, n = [], [0]
    def fb(*a, **k):
        n[0] += 1
        if n[0] < 3: raise btn
        return {"ok": True, "reply": "ok"}
    with mock.patch.object(gbr, "_http_json", side_effect=fb), mock.patch.object(gbr.time, "sleep", side_effect=sl.append):
        assert gbr._send_with_retry(U2, {"prompt": "hi"})["reply"] == "ok" and n[0] == 3 and sl == [1.5, 3.0]
    tc = [0]
    def ft(p, **k):
        if p.startswith("/state"): return {"ok": True, "uiVariant": "neon", "turns": [1], "isGenerating": True, "errorBanner": "quota"}
        tc[0] += 1; raise rep
    with mock.patch.object(gbr, "_http_json", side_effect=ft), pytest.raises(SessionOpsError) as ti:
        gbr._send_with_retry(U2, {"prompt": "hi", "conv": "c1"})
    assert tc[0] == 1 and not ti.value.retryable and "ui=neon" in str(ti.value) and "errorBanner=quota" in str(ti.value)


def test_ids_empty_turns_and_schemas():
    g1, g2 = gbr._extract_gemini_conv_id(f"{G}/", None), gbr._extract_gemini_conv_id("", None)
    assert "tab-None" not in g1 and g1 != g2 and gbr._extract_gemini_conv_id(f"{G}/app/a1", 9) == "a1"
    c, cr, sr = _DB(), {"url": f"{G}/app/c42", "tabId": 7, "account": "u@e", "reply": "r1", "turns": [{"role": "user", "text": "q1"}, {"role": "model", "text": "r1"}]}, {"url": f"{G}/app/c42", "tabId": 7, "reply": "r2", "turns": []}
    with mock.patch.object(gbr, "check_gemini_bridge_health", return_value={"bridge_url": U2}):
        with mock.patch.object(gbr, "_send_with_retry", return_value=cr):
            cid = gbr.run_gemini_session_create(c, {"job_id": "j1"}, tenant_id="t1", principal_id="p1", prompt_text="q1")["conversation_id"]
        with mock.patch.object(gbr, "_send_with_retry", return_value=sr):
            gbr.run_gemini_session_send(c, {"job_id": "j2"}, tenant_id="t1", principal_id="p1", conversation_id=cid, prompt_text="q2")
    ms = json.loads(c._conn.execute("SELECT messages_json FROM chatgpt_conversation_snapshots WHERE conversation_id=?", (cid,)).fetchone()["messages_json"])
    assert [m["content"] for m in ms] == ["q1", "r1", "q2", "r2"] and len({m["message_id"] for m in ms}) == 4
    p1, p2 = schemas.TOOL_SCHEMAS["chatgpt.session.create"]["properties"], schemas.TOOL_SCHEMAS["chatgpt.session.send"]["properties"]
    assert p1["provider"]["enum"] == p2["provider"]["enum"] == ["chatgpt", "gemini"] and "prompt" in p1
