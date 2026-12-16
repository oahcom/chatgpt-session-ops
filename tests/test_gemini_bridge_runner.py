import inspect
import json
import os
import signal
import subprocess
import sys
import threading
from pathlib import Path
from urllib.parse import urlsplit
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from src.session_ops.direct_client_pkg.gemini_config import (
    GeminiNodeConfig, GeminiRuntimeConfig, load_gemini_config_from_env,
)
from src.session_ops.direct_client_pkg.gemini_bridge_runner import (
    GeminiBridgeError, GeminiChannelRouter, GeminiDispatchResult,
)


def node(url, priority):
    parsed = urlsplit(url)
    return GeminiNodeConfig(
        url=url, host=parsed.hostname, port=parsed.port,
        priority=priority, max_concurrency=2,
    )


def config(nodes, **overrides):
    values = dict(enabled=True, nodes=tuple(nodes), max_workers=2,
                  max_queue_size=8, connect_timeout_sec=1.0,
                  first_byte_timeout_sec=1.0, total_timeout_sec=2.0,
                  queue_wait_timeout_sec=1.0, fallback_wait_sec=1.0,
                  health_interval_sec=30.0, health_timeout_sec=1.0,
                  cb_failure_threshold=2, cb_cooldown_sec=30.0,
                  local_min_free_mb=512, max_reply_bytes=1024,
                  default_routing_policy="gemini_first",
                  forbidden_port=8791)
    values.update(overrides)
    return GeminiRuntimeConfig(**values)


class Server:
    def __init__(self, behavior=None, token=None):
        self.posts = 0
        self.before = None
        self.authorization = []
        self.behavior = behavior or (lambda h, data: (200, {
            "ok": True, "reply": "hello", "conv": "chat-1",
            "url": "http://chat/1"}))
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def send_json(self, status, data):
                raw = json.dumps(data).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                self.send_json(200, {
                    "ok": True, "extensionConnected": True,
                    "memAvailableMB": 2048,
                })

            def do_POST(self):
                outer.posts += 1
                assert outer.before is None or outer.before.is_set()
                outer.authorization.append(self.headers.get("Authorization"))
                data = json.loads(self.rfile.read(
                    int(self.headers.get("Content-Length", 0))))
                assert "prompt" in data and "text" not in data
                status, body = outer.behavior(self, data)
                if status == "DROP":
                    self.connection.shutdown(2)
                    self.connection.close()
                    return
                self.send_json(status, body)

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.http.daemon_threads = True
        self.thread = threading.Thread(target=self.http.serve_forever,
                                       daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.http.server_port}"

    def close(self):
        self.http.shutdown()
        self.http.server_close()
        self.thread.join(timeout=2)


@pytest.fixture
def servers():
    items = []

    def create(behavior=None):
        s = Server(behavior)
        items.append(s)
        return s

    yield create
    for s in items:
        s.close()


def dispatch(nodes, **kw):
    return GeminiChannelRouter(config(nodes, **kw))


def test_primary_success_and_before_send_order(servers):
    s = servers()
    s.before = threading.Event()

    def callback(url):
        assert url == s.url
        assert s.posts == 0
        s.before.set()

    r = dispatch([node(s.url, 100)])
    try:
        result = r.send("hello", on_before_send=callback)
        assert isinstance(result, GeminiDispatchResult)
        assert result.reply == "hello"
        assert result.bridge_chat_id == "chat-1"
        assert result.bridge_chat_url == "http://chat/1"
        assert result.node_url == s.url
        assert s.posts == 1
    finally:
        r.close()


def test_before_send_callback_error_aborts_pre_submit(servers):
    a, b = servers(), servers()
    r = dispatch([node(a.url, 100), node(b.url, 20)])
    try:
        with pytest.raises(GeminiBridgeError) as exc:
            r.send("hello", on_before_send=lambda _: (
                (_ for _ in ()).throw(RuntimeError("db fail"))))
        assert exc.value.pre_submit is True
        assert a.posts == b.posts == 0
    finally:
        r.close()


def test_pre_submit_failover_to_standby(servers):
    a = servers(lambda h, d: (503, {"pre_submit": True, "error": "busy"}))
    b = servers()
    r = dispatch([node(a.url, 100), node(b.url, 20)])
    try:
        result = r.send("hello")
        assert isinstance(result, GeminiDispatchResult)
        assert result.reply == "hello"
        assert result.node_url == b.url
        assert a.posts == b.posts == 1
    finally:
        r.close()


@pytest.mark.parametrize("behavior", [
    lambda h, d: (500, {"error": "internal"}),
    lambda h, d: (200, {"reply": "x" * 2048}),
    lambda h, d: ("DROP", {}),
])
def test_post_submit_errors_never_failover(servers, behavior):
    a = servers(behavior)
    b = servers()
    r = dispatch([node(a.url, 100), node(b.url, 20)],
                 max_reply_bytes=1024)
    try:
        with pytest.raises(GeminiBridgeError) as exc:
            r.send("hello")
        assert exc.value.pre_submit is False
        assert a.posts == 1
        assert b.posts == 0
    finally:
        r.close()


def test_bearer_token_sent_and_redacted(servers):
    token = "super-secret-xyz"
    s = servers(lambda h, d: (500, {"error": token}))
    r = dispatch([node(s.url, 100)], bridge_token=token)
    try:
        with pytest.raises(GeminiBridgeError) as exc:
            r.send("hello")
        assert s.authorization == [f"Bearer {token}"]
        assert token not in str(exc.value)
    finally:
        r.close()


def test_real_subprocess_sigterm_clean_exit():
    code = """
import signal
from src.session_ops.direct_client_pkg.gemini_config import load_gemini_config_from_env
from src.session_ops.direct_client_pkg.gemini_bridge_runner import GeminiChannelRouter

router = GeminiChannelRouter(load_gemini_config_from_env({}))
def stop(signum, frame):
    router.close()
    raise SystemExit(0)
signal.signal(signal.SIGTERM, stop)
print("READY", flush=True)
signal.pause()
"""
    proc = subprocess.Popen(
        [sys.executable, "-c", code],
        stdout=subprocess.PIPE,
        text=True,
        env={**os.environ, "PYTHONPATH": str(
            Path(__file__).resolve().parents[1])},
    )
    try:
        assert proc.stdout.readline().strip() == "READY"
        proc.terminate()
        assert proc.wait(timeout=5) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
