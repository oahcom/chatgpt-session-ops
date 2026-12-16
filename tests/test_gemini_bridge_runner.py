import inspect
import json
import os
import signal
import subprocess
import sys
import threading
import time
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


def node(url, priority, max_concurrency=2):
    parsed = urlsplit(url)
    return GeminiNodeConfig(
        url=url, host=parsed.hostname, port=parsed.port,
        priority=priority, max_concurrency=max_concurrency,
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
    def __init__(self, behavior=None, health_mem=2048):
        self.posts = 0
        self.before = None
        self.authorization = []
        self.health_mem = health_mem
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
                    "memAvailableMB": outer.health_mem,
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

    def create(behavior=None, health_mem=2048):
        s = Server(behavior, health_mem)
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
    s = servers()
    r = dispatch([node(s.url, 100)], bridge_token=token)
    try:
        result = r.send("hello")
        assert result.reply == "hello"
        assert s.authorization == [f"Bearer {token}"]
        with pytest.raises(GeminiBridgeError) as exc:
            r.send("hello", on_before_send=lambda _: (
                (_ for _ in ()).throw(RuntimeError(
                    f"auth failed with {token}"))))
        assert exc.value.pre_submit is True
        assert token not in str(exc.value)
        assert token not in exc.value.message
        assert s.posts == 1
    finally:
        r.close()


def test_health_low_mem_fails_over(servers):
    a = servers(health_mem=100)
    b = servers(health_mem=2048)
    r = dispatch([node(a.url, 100), node(b.url, 20)])
    try:
        result = r.send("hello")
        assert result.node_url == b.url
        assert a.posts == 0
        assert b.posts == 1
    finally:
        r.close()


def test_local_saturation_does_not_trip_cooldown(servers):
    entered, release = threading.Event(), threading.Event()

    def hold(h, data):
        entered.set()
        assert release.wait(3)
        return 200, {"ok": True, "reply": "held"}

    a = servers(hold)
    b = servers()
    r = dispatch(
        [node(a.url, 100, 1), node(b.url, 20)],
        cb_failure_threshold=1, queue_wait_timeout_sec=0.15,
    )
    results = []
    t = threading.Thread(target=lambda: results.append(r.send("hold")))
    try:
        t.start()
        assert entered.wait(2)
        second = r.send("queued")
        assert second.node_url == b.url
        release.set()
        t.join(2)
        assert not t.is_alive()
        third = r.send("third")
        assert third.node_url == a.url
        assert a.posts == 2
        assert b.posts == 1
    finally:
        release.set()
        t.join(2)
        r.close()


def test_cb_cooldown_skips_failed_node(servers):
    a = servers(lambda h, d: (503, {"pre_submit": True}))
    b = servers()
    r = dispatch(
        [node(a.url, 100), node(b.url, 20)],
        cb_failure_threshold=1, cb_cooldown_sec=30.0,
    )
    try:
        assert r.send("first").node_url == b.url
        assert a.posts == 1
        assert r.send("second").node_url == b.url
        assert a.posts == 1
        assert b.posts == 2
    finally:
        r.close()


def test_real_subprocess_sigterm_clean_exit():
    code = """
import json
import signal
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from src.session_ops.direct_client_pkg.gemini_config import (
    GeminiNodeConfig, GeminiRuntimeConfig,
)
from src.session_ops.direct_client_pkg.gemini_bridge_runner import (
    GeminiChannelRouter, GeminiBridgeError,
)

entered, release = threading.Event(), threading.Event()
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass
    def do_GET(self):
        body = json.dumps({"ok": True, "extensionConnected": True,
                           "memAvailableMB": 2048}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def do_POST(self):
        entered.set()
        assert release.wait(5)
        body = json.dumps({"ok": True, "reply": "hello"}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
server.daemon_threads = True
st = threading.Thread(target=server.serve_forever, daemon=True)
st.start()
url = "http://127.0.0.1:" + str(server.server_port)
node = GeminiNodeConfig(url=url, host="127.0.0.1",
                        port=server.server_port, priority=100,
                        max_concurrency=1)
cfg = GeminiRuntimeConfig(
    enabled=True, nodes=(node,), max_workers=2, max_queue_size=8,
    connect_timeout_sec=1.0, first_byte_timeout_sec=1.0,
    total_timeout_sec=5.0, queue_wait_timeout_sec=30.0,
    fallback_wait_sec=1.0, health_interval_sec=30.0,
    health_timeout_sec=1.0, cb_failure_threshold=2,
    cb_cooldown_sec=30.0, local_min_free_mb=512,
    max_reply_bytes=1024, default_routing_policy="gemini_first",
    forbidden_port=8791,
)
router = GeminiChannelRouter(cfg)
queued = []
def send_queued():
    try:
        router.send("queued")
    except GeminiBridgeError as exc:
        queued.append(exc)

first = threading.Thread(target=lambda: router.send("hold"))
first.start()
assert entered.wait(3)
second = threading.Thread(target=send_queued)
second.start()
# Allow the second sender to enter the real semaphore wait.
import time
time.sleep(0.25)
def stop(signum, frame):
    router.close()
    release.set()
    second.join(2)
    first.join(2)
    server.shutdown()
    server.server_close()
    assert queued and queued[0].code == "ROUTER_CLOSED"
    assert queued[0].pre_submit is True
    assert not second.is_alive()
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
