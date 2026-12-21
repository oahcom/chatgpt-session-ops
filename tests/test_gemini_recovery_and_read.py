import hashlib, json, os, signal, sqlite3, subprocess, sys, threading, time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient
from src.session_ops.direct_client_pkg.common import SessionOpsError
from src.session_ops.mcp_server_pkg.tool_handlers_sessions_events import _is_gemini_routing_wired

ROOT = Path(__file__).resolve().parents[1]
OWNER = {"tenant_id": "t1", "principal_id": "p1"}

@contextmanager
def bridge():
    s = {"health": {"ok": True, "extensionConnected": True, "memAvailableMB": 2048},
         "posts": [], "received": threading.Event(), "release": threading.Event(),
         "block": False, "send_error": None,
         "submit_running": False, "probes": [], "probe_seen": threading.Event(),
         "probe_responses": [], "probe_default": None}

    class Handler(BaseHTTPRequestHandler):
        def respond(self, data, status=200):
            raw = json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            parsed = urlparse(self.path)
            if parsed.path == "/probe":
                qs = parse_qs(parsed.query)
                s["probes"].append({k: v[0] if len(v) == 1 else v for k, v in qs.items()})
                s["probe_seen"].set()
                if s["probe_responses"]:
                    nxt = s["probe_responses"].pop(0)
                else:
                    nxt = s["probe_default"]
                if nxt == "drop":
                    self.connection.close()
                    return
                status, payload = nxt if nxt is not None else (200, {"ok": True, "status": "running"})
                self.respond(payload, status)
                return
            self.respond(s["health"])

        def do_POST(self):
            parsed = urlparse(self.path)
            b = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if parsed.path == "/probe":
                s["probes"].append(b)
                s["probe_seen"].set()
                if s["probe_responses"]:
                    nxt = s["probe_responses"].pop(0)
                else:
                    nxt = s["probe_default"]
                if nxt == "drop":
                    self.connection.close()
                    return
                status, payload = nxt if nxt is not None else (200, {"ok": True, "status": "running"})
                self.respond(payload, status)
                return
            s["posts"].append(b)
            s["received"].set()
            if s["block"]:
                s["release"].wait(30)
                return
            if s["send_error"]:
                status, payload = s["send_error"]
                self.respond(payload, status)
                return
            conv = b.get("conv", "g-conv-1")
            if s["submit_running"]:
                self.respond({"ok": True, "status": "running", "conv": conv,
                              "url": f"https://gemini.google.com/app/{conv}"})
                return
            self.respond({"ok": True, "reply": "alpha-reply" if b["newChat"] else "beta-reply",
                          "conv": conv, "url": f"https://gemini.google.com/app/{conv}"})

        def log_message(self, *args):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    s["url"] = f"http://127.0.0.1:{srv.server_port}"
    try:
        yield s
    finally:
        s["release"].set()
        srv.shutdown()
        srv.server_close()
        th.join(timeout=3)

def configure(tp, url, policy="gemini_first"):
    for k, v in {"SO_MCP_GEMINI_ENABLED": "1", "SO_MCP_GEMINI_NODES": f"{url}|100|2",
                 "SO_MCP_DEFAULT_ROUTING_POLICY": policy}.items():
        tp.setenv(k, v)

def make_client(tp, db=None):
    a = tp / "empty_accounts"
    a.mkdir(parents=True, exist_ok=True)
    return ChatGPTDirectClient(db or tp / "sessions.db", repository_root=ROOT,
        accounts_dir=a, runtime_dir=tp / "runtime", max_workers=2,
        allow_multi_worker=True, enable_async_harvest=False)

def enqueue(c, op, args, owner=OWNER):
    return c.enqueue(**owner, operation=op, arguments=args,
                     idempotency_key=f"test-{time.time_ns()}")["job_id"]

def wait_job(c, jid, timeout=15):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = c.get_job(job_id=jid, **OWNER)
        if job["status"] in ("succeeded", "failed"):
            return job
        time.sleep(.05)
    pytest.fail(f"job {jid} did not finish: {job}")

def result_of(job):
    v = job.get("result")
    return json.loads(v) if isinstance(v, str) else v

def db_rows(c, sql, args=()):
    with c._connect() as conn:
        return conn.execute(sql, args).fetchall()

def assert_failed_code(job, code):
    assert job["status"] == "failed"
    error = job.get("error") or {}
    assert error.get("code") == code or code in str(error)

def test_real_create_send_read_and_tamper_and_isolation(tmp_path, monkeypatch):
    with bridge() as s:
        configure(monkeypatch, s["url"])
        c = make_client(tmp_path)
        try:
            assert c.supports_gemini_routing is True
            assert c._gemini_router is not None
            assert _is_gemini_routing_wired(c) is True

            jid = enqueue(c, "session.create", {"prompt": "first"})
            job = wait_job(c, jid)
            assert job["status"] == "succeeded"
            assert db_rows(c, "SELECT target_channel FROM chatgpt_jobs WHERE job_id=?", (jid,))[0]["target_channel"] == "gemini_first"
            r = result_of(job)
            assert r["conversation_id"] == "gemini:g-conv-1"
            archive = Path(r["archive_path"])
            assert archive.is_file()
            assert hashlib.sha256(archive.read_bytes()).hexdigest() == r["archive_sha256"]

            jid2 = enqueue(c, "session.send", {"conversation_id": "gemini:g-conv-1", "prompt": "second"})
            job2 = wait_job(c, jid2)
            assert job2["status"] == "succeeded"
            assert s["posts"][0]["newChat"] is True
            assert s["posts"][1]["newChat"] is False
            assert s["posts"][1]["conv"] == "g-conv-1"
            assert db_rows(c, "SELECT target_channel FROM chatgpt_jobs WHERE job_id=?", (jid2,))[0]["target_channel"] == "gemini"

            messages = c.read_session(**OWNER, conversation_id="gemini:g-conv-1")["messages"]
            assert len(messages) == 4
            assert [(m["role"], m["content"]) for m in messages] == [
                ("user", "first"), ("assistant", "alpha-reply"),
                ("user", "second"), ("assistant", "beta-reply")]

            posts = len(s["posts"])
            with pytest.raises(SessionOpsError) as exc:
                c.read_session(tenant_id="t2", principal_id="p2", conversation_id="gemini:g-conv-1")
            assert exc.value.code == "NOT_FOUND"
            assert len(s["posts"]) == posts

            with pytest.raises(SessionOpsError) as exc:
                enqueue(c, "session.send", {"conversation_id": "gemini:g-conv-1", "prompt": "cross-tenant"},
                        {"tenant_id": "t2", "principal_id": "p2"})
            assert exc.value.code == "NOT_FOUND"
            assert len(s["posts"]) == posts

            s["send_error"] = (503, {"pre_submit": True, "error": "busy"})
            jid3 = enqueue(c, "session.send", {"conversation_id": "gemini:g-conv-1", "prompt": "no fallback"})
            job3 = wait_job(c, jid3)
            assert_failed_code(job3, "DEPENDENCY_UNAVAILABLE")
            receipts = db_rows(c, "SELECT resolved_provider,state FROM channel_dispatch_receipts WHERE job_id=?", (jid3,))
            assert any(r["state"] == "NOT_SUBMITTED" for r in receipts)
            assert not any(r["resolved_provider"] == "chatgpt" for r in receipts)
            assert len(s["posts"]) == posts + 1

            raw = bytearray(archive.read_bytes())
            raw[0] ^= 1
            archive.write_bytes(raw)
            with pytest.raises(SessionOpsError):
                c.read_session(**OWNER, conversation_id="gemini:g-conv-1")
        finally:
            c.stop()

def test_opt_in_chatgpt_only_default_keeps_gemini_send_affinity(tmp_path, monkeypatch):
    with bridge() as s:
        configure(monkeypatch, s["url"], "chatgpt_only")
        c = make_client(tmp_path)
        try:
            jid = enqueue(c, "session.create", {"provider": "gemini", "prompt": "first"})
            assert wait_job(c, jid)["status"] == "succeeded"

            jid = enqueue(c, "session.send", {"conversation_id": "gemini:g-conv-1", "prompt": "follow-up"})
            job = wait_job(c, jid)
            assert job["status"] == "succeeded"
            r = result_of(job)
            assert r["conversation_id"] == "gemini:g-conv-1"
            assert s["posts"][1]["newChat"] is False
            assert s["posts"][1]["conv"] == "g-conv-1"

            posts = len(s["posts"])
            jid = enqueue(c, "session.send", {
                "conversation_id": "gemini:g-conv-1", "prompt": "explicit ChatGPT",
                "provider": "chatgpt"})
            job = wait_job(c, jid)
            assert_failed_code(job, "CONFLICT")
            assert len(s["posts"]) == posts
        finally:
            c.stop()

def test_real_subprocess_sigterm_post_started_recovers_fail_closed_zero_replay(tmp_path, monkeypatch):
    with bridge() as s:
        s["block"] = True
        configure(monkeypatch, s["url"])
        db = tmp_path / "crash.db"
        child = """
import os, signal, sys, time
from pathlib import Path
from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient
p, root = Path(sys.argv[1]), Path(sys.argv[2])
a = p.parent / "accounts"
a.mkdir(parents=True, exist_ok=True)
c = ChatGPTDirectClient(p, repository_root=root, accounts_dir=a,
    runtime_dir=p.parent / "runtime", max_workers=2,
    allow_multi_worker=True, enable_async_harvest=False)
signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
j = c.enqueue(tenant_id="t1", principal_id="p1",
    operation="session.create", arguments={"provider":"gemini","prompt":"crash"},
    idempotency_key="crash-test")
print("ENQUEUED " + j["job_id"], flush=True)
while True:
    time.sleep(1)
"""
        env = os.environ.copy()
        env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
        proc = subprocess.Popen([sys.executable, "-c", child, str(db), str(ROOT)],
            cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        recovered = None
        try:
            line = proc.stdout.readline().strip()
            assert line.startswith("ENQUEUED "), proc.stderr.read()
            jid = line.split(" ", 1)[1]
            assert s["received"].wait(10), "POST /send never arrived"
            rows = sqlite3.connect(db).execute(
                "SELECT state,pre_submit FROM channel_dispatch_receipts WHERE job_id=?", (jid,)).fetchall()
            assert rows == [("POST_STARTED", 0)]

            proc.terminate()
            proc.wait(timeout=5)
            recovered = make_client(tmp_path, db)
            job = wait_job(recovered, jid, timeout=10)
            assert job["status"] == "failed"
            assert job["outcome_unknown"] is True or (job.get("error") or {}).get("code") == "OUTCOME_UNKNOWN"
            receipts = db_rows(recovered, "SELECT state FROM channel_dispatch_receipts WHERE job_id=?", (jid,))
            assert [r["state"] for r in receipts] == ["OUTCOME_UNKNOWN"]
            assert len(s["posts"]) == 1
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=5)
            if recovered is not None:
                recovered.stop()


def test_two_phase_submit_and_probe_recovers_across_transient_bridge_failures(tmp_path, monkeypatch):
    with bridge() as s:
        s["submit_running"] = True
        s["probe_responses"] = [
            (503, {"ok": False, "error": "bridge restarting"}),
            (200, {"ok": False, "errorCode": "EXTENSION_DISCONNECTED", "error": "extension offline"}),
            (200, {"ok": True, "status": "running", "conv": "g-conv-1"}),
            (200, {"ok": True, "status": "complete", "reply": "durable-reply", "conv": "g-conv-1"}),
        ]
        configure(monkeypatch, s["url"])
        monkeypatch.setenv("SO_MCP_GEMINI_PROBE_INTERVAL_SEC", "0.05")
        c = make_client(tmp_path)
        try:
            jid = enqueue(c, "session.create", {"prompt": "long-task"})
            job = wait_job(c, jid, timeout=15)
            assert job["status"] == "succeeded", job
            assert len(s["posts"]) == 1
            assert s["posts"][0].get("wait") is False
            assert len(s["probes"]) == 4
            assert all(p.get("conv") == "g-conv-1" for p in s["probes"])
            r = result_of(job)
            assert r["conversation_id"] == "gemini:g-conv-1"
            messages = c.read_session(**OWNER, conversation_id="gemini:g-conv-1")["messages"]
            assert [(m["role"], m["content"]) for m in messages] == [
                ("user", "long-task"),
                ("assistant", "durable-reply"),
            ]
            receipts = db_rows(c, "SELECT state, bridge_chat_id FROM channel_dispatch_receipts WHERE job_id=?", (jid,))
            assert [(row["state"], row["bridge_chat_id"]) for row in receipts] == [("FINALIZED", "g-conv-1")]
        finally:
            c.stop()


def test_real_subprocess_sigterm_after_submitted_resumes_probe_zero_replay(tmp_path, monkeypatch):
    with bridge() as s:
        s["submit_running"] = True
        s["probe_default"] = (200, {"ok": True, "status": "running", "conv": "g-conv-1"})
        configure(monkeypatch, s["url"])
        monkeypatch.setenv("SO_MCP_GEMINI_PROBE_INTERVAL_SEC", "0.05")
        db = tmp_path / "crash_submitted.db"
        child = """
import os, signal, sys, time
from pathlib import Path
from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient
p, root = Path(sys.argv[1]), Path(sys.argv[2])
a = p.parent / "accounts"
a.mkdir(parents=True, exist_ok=True)
c = ChatGPTDirectClient(p, repository_root=root, accounts_dir=a,
    runtime_dir=p.parent / "runtime", max_workers=2,
    allow_multi_worker=True, enable_async_harvest=False)
signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
j = c.enqueue(tenant_id="t1", principal_id="p1",
    operation="session.create", arguments={"provider":"gemini","prompt":"crash-after-submit"},
    idempotency_key="crash-submitted-test")
print("ENQUEUED " + j["job_id"], flush=True)
while True:
    time.sleep(1)
"""
        env = os.environ.copy()
        env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
        proc = subprocess.Popen([sys.executable, "-c", child, str(db), str(ROOT)],
            cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        recovered = None
        try:
            line = proc.stdout.readline().strip()
            assert line.startswith("ENQUEUED "), proc.stderr.read()
            jid = line.split(" ", 1)[1]
            assert s["probe_seen"].wait(10), "GET /probe never arrived after SUBMITTED"
            rows = sqlite3.connect(db).execute(
                "SELECT state, bridge_chat_id FROM channel_dispatch_receipts WHERE job_id=?", (jid,)).fetchall()
            assert rows == [("SUBMITTED", "g-conv-1")], rows

            proc.terminate()
            proc.wait(timeout=5)

            s["probe_responses"] = [
                (503, {"ok": False, "error": "bridge oom restart"}),
                (200, {"ok": True, "status": "complete", "reply": "recovered-after-sigterm", "conv": "g-conv-1"}),
            ]
            recovered = make_client(tmp_path, db)
            job = wait_job(recovered, jid, timeout=15)
            assert job["status"] == "succeeded", job
            assert len(s["posts"]) == 1, f"expected zero replay, got {len(s['posts'])} POSTs"
            messages = recovered.read_session(**OWNER, conversation_id="gemini:g-conv-1")["messages"]
            assert [(m["role"], m["content"]) for m in messages] == [
                ("user", "crash-after-submit"),
                ("assistant", "recovered-after-sigterm"),
            ]
            receipts = db_rows(recovered, "SELECT state FROM channel_dispatch_receipts WHERE job_id=?", (jid,))
            assert [r["state"] for r in receipts] == ["FINALIZED"]
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=5)
            if recovered is not None:
                recovered.stop()


def test_real_subprocess_sigterm_multiturn_send_preserves_prev_model_baseline(tmp_path, monkeypatch):
    with bridge() as s:
        configure(monkeypatch, s["url"])
        monkeypatch.setenv("SO_MCP_GEMINI_PROBE_INTERVAL_SEC", "0.05")
        db = tmp_path / "multiturn_crash.db"
        c1 = make_client(tmp_path, db)
        try:
            j1 = enqueue(c1, "session.create", {"provider": "gemini", "prompt": "turn-1"})
            assert wait_job(c1, j1, timeout=15)["status"] == "succeeded"
        finally:
            c1.stop()

        s["submit_running"] = True
        s["probe_default"] = (200, {"ok": True, "status": "running", "conv": "g-conv-1"})
        child = """
import os, signal, sys, time
from pathlib import Path
from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient
p, root = Path(sys.argv[1]), Path(sys.argv[2])
a = p.parent / "accounts"
a.mkdir(parents=True, exist_ok=True)
c = ChatGPTDirectClient(p, repository_root=root, accounts_dir=a,
    runtime_dir=p.parent / "runtime", max_workers=2,
    allow_multi_worker=True, enable_async_harvest=False)
signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
j = c.enqueue(tenant_id="t1", principal_id="p1",
    operation="session.send", arguments={"conversation_id":"gemini:g-conv-1","prompt":"turn-2"},
    idempotency_key="multiturn-crash-test")
print("ENQUEUED " + j["job_id"], flush=True)
while True:
    time.sleep(1)
"""
        env = os.environ.copy()
        env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
        proc = subprocess.Popen([sys.executable, "-c", child, str(db), str(ROOT)],
            cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        recovered = None
        try:
            line = proc.stdout.readline().strip()
            assert line.startswith("ENQUEUED "), proc.stderr.read()
            jid = line.split(" ", 1)[1]
            assert s["probe_seen"].wait(10), "POST /probe never arrived after SUBMITTED"
            proc.terminate()
            proc.wait(timeout=5)

            s["probes"].clear()
            s["probe_responses"] = [
                (200, {"ok": True, "status": "complete", "reply": "turn-2-reply", "conv": "g-conv-1"}),
            ]
            recovered = make_client(tmp_path, db)
            job = wait_job(recovered, jid, timeout=15)
            assert job["status"] == "succeeded", job
            assert len(s["posts"]) == 2
            assert len(s["probes"]) == 1
            assert s["probes"][0]["prevModelCount"] == 1
            assert s["probes"][0]["prevModelText"] == "alpha-reply"
            messages = recovered.read_session(**OWNER, conversation_id="gemini:g-conv-1")["messages"]
            assert [(m["role"], m["content"]) for m in messages] == [
                ("user", "turn-1"), ("assistant", "alpha-reply"),
                ("user", "turn-2"), ("assistant", "turn-2-reply"),
            ]
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=5)
            if recovered is not None:
                recovered.stop()


def test_probe_permanent_400_fails_fast_without_hanging(tmp_path, monkeypatch):
    with bridge() as s:
        s["submit_running"] = True
        s["probe_responses"] = [
            (400, {"ok": False, "error": "Missing required param: conv"}),
        ]
        configure(monkeypatch, s["url"])
        monkeypatch.setenv("SO_MCP_GEMINI_PROBE_INTERVAL_SEC", "0.05")
        c = make_client(tmp_path)
        try:
            jid = enqueue(c, "session.create", {"prompt": "bad-probe"})
            job = wait_job(c, jid, timeout=10)
            assert job["status"] == "failed"
            assert job["outcome_unknown"] is True or (job.get("error") or {}).get("code") == "OUTCOME_UNKNOWN"
            assert len(s["probes"]) == 1
            receipts = db_rows(c, "SELECT state, error_code FROM channel_dispatch_receipts WHERE job_id=?", (jid,))
            assert [(r["state"], r["error_code"]) for r in receipts] == [("OUTCOME_UNKNOWN", "PROBE_HTTP_400")]
            owners = db_rows(c, "SELECT conversation_id FROM chatgpt_session_owners WHERE conversation_id='gemini:g-conv-1'")
            assert owners == []
        finally:
            c.stop()
