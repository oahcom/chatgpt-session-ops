import contextlib
import hashlib
import json
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from src.session_ops.direct_client_pkg.gemini_dispatch import (
    GeminiDispatchMixin, SessionOpsError,
)
from src.session_ops.direct_client_pkg.gemini_schema import ensure_channel_dispatch_schema
from src.session_ops.direct_client_pkg.gemini_config import GeminiConfigError, load_gemini_config_from_env


class Client(GeminiDispatchMixin):
    def __init__(self, tmp_path):
        self.runtime_dir = tmp_path / "rt"
        self.runtime_dir.mkdir()
        self.db_path = tmp_path / "dispatch.db"
        self._db_lock = threading.Lock()
        self.max_workers = 2
        with self._connect() as c:
            c.executescript("""
                CREATE TABLE chatgpt_jobs (
                    id TEXT PRIMARY KEY, status TEXT NOT NULL,
                    session_id TEXT, channel TEXT, routing_policy TEXT,
                    created_at TEXT NOT NULL DEFAULT '2026-01-01T00:00:00Z'
                );
                CREATE TABLE chatgpt_session_owners (
                    session_id TEXT PRIMARY KEY, owner TEXT NOT NULL,
                    updated_at TEXT
                );
            """)
            ensure_channel_dispatch_schema(c)

    def _connect(self):
        c = sqlite3.connect(self.db_path, timeout=10)
        c.row_factory = sqlite3.Row
        return c

    def _store_owner(self, conversation_id, tenant_id, principal_id, account):
        with self._connect() as c:
            c.execute("INSERT OR REPLACE INTO chatgpt_session_owners (session_id,owner) VALUES (?,?)",
                      (conversation_id, f"{tenant_id}:{principal_id}:{account}"))

    def job(self, policy="gemini_first"):
        with self._connect() as c:
            c.execute("INSERT INTO chatgpt_jobs (id,status) VALUES (?,'running')", ("job-1",))
        return {"job_id": "job-1", "tenant_id": "t1", "principal_id": "p1",
                "operation": "session.create", "conversation_id": None, "prompt_path": None,
                "arguments_json": json.dumps({"prompt": "hello gemini", "routing_policy": policy})}

    def receipts(self, job_id="job-1"):
        with self._connect() as c:
            return c.execute("SELECT * FROM channel_dispatch_receipts WHERE job_id=? ORDER BY attempt_seq",
                             (job_id,)).fetchall()


def json_handler(payload, status=200, *, health_payload=None, health_status=200):
    class Handler(BaseHTTPRequestHandler):
        def _respond(self, body, code):
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def do_GET(self):
            self._respond(health_payload if health_payload is not None else
                          {"ok": True, "extensionConnected": True, "memAvailableMB": 2048},
                          health_status)

        def do_POST(self):
            self._respond(payload, status)

        def log_message(self, *args):
            pass
    return Handler


@contextlib.contextmanager
def run_env(tmp_path, monkeypatch, *handlers):
    client, servers = Client(tmp_path), []
    try:
        for factory in handlers:
            server = ThreadingHTTPServer(("127.0.0.1", 0), factory(client))
            server.daemon_threads = True
            server.url = f"http://127.0.0.1:{server.server_port}"
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            servers.append((server, thread))
        monkeypatch.setenv("SO_MCP_GEMINI_ENABLED", "1")
        monkeypatch.setenv("SO_MCP_GEMINI_NODES", ",".join(
            f"{s.url}|{w}|2" for (s, _), w in zip(servers, (100, 20))))
        monkeypatch.setenv("SO_MCP_DEFAULT_ROUTING_POLICY", "gemini_first")
        monkeypatch.setenv("SO_MCP_GEMINI_TOTAL_TIMEOUT_SEC", "3600")
        client._init_gemini_routing()
        yield client, [s for s, _ in servers]
    finally:
        client._stop_gemini_routing()
        for server, thread in servers:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


def test_commit_before_transmit_and_finalized_archive(tmp_path, monkeypatch):
    observed = []
    response = {"ok": True, "reply": "gemini-answer-42", "conv": "c-42",
                "url": "https://gemini.google.com/app/c-42"}

    def handler(client):
        class Handler(json_handler(response)):
            def do_POST(self):
                with client._connect() as c:
                    r = c.execute("SELECT * FROM channel_dispatch_receipts WHERE job_id='job-1' "
                                  "ORDER BY attempt_seq DESC LIMIT 1").fetchone()
                    assert r["state"] == "POST_STARTED"
                    assert r["pre_submit"] == 0
                    assert r["node_url"] == self.server.url
                    observed.append(dict(r))
                super().do_POST()
        return Handler

    with run_env(tmp_path, monkeypatch, handler) as (client, servers):
        server = servers[0]
        result = client._maybe_dispatch_gemini(client.job())
        assert observed
        assert result["conversation_id"] == "gemini:c-42"
        assert result["reply"] == response["reply"]
        assert result["node_url"] == server.url
        assert result["receipt_id"]
        archive = Path(result["archive_path"])
        assert archive.is_file()
        data = archive.read_bytes()
        assert result["archive_sha256"] == hashlib.sha256(data).hexdigest()
        assert result["archive_size"] == len(data) > 0
        assert client.receipts()[0]["state"] == "FINALIZED"
        with client._connect() as c:
            with pytest.raises(sqlite3.IntegrityError):
                c.execute("DELETE FROM channel_dispatch_receipts WHERE job_id='job-1'")
            with pytest.raises(sqlite3.IntegrityError):
                c.execute("UPDATE channel_dispatch_receipts SET resolved_provider='chatgpt' WHERE job_id='job-1'")
            with pytest.raises(sqlite3.IntegrityError):
                c.execute("UPDATE channel_dispatch_receipts SET archive_sha256='bad' WHERE job_id='job-1'")


def test_gemini_first_pre_submit_fallback_creates_new_chatgpt_receipt(tmp_path, monkeypatch):
    with run_env(tmp_path, monkeypatch,
                 lambda _: json_handler({"ok": False}, health_payload={"ok": False})) as (c, _):
        assert c._maybe_dispatch_gemini(c.job()) is None
        first, second = c.receipts()
        assert (first["attempt_seq"], first["resolved_provider"]) == (1, "gemini")
        assert (first["state"], first["pre_submit"]) == ("FALLBACK_TRIGGERED", 1)
        assert (second["attempt_seq"], second["resolved_provider"]) == (2, "chatgpt")
        assert second["state"] == "PREPARED"
        assert second["fallback_from_provider"] == "gemini"


def test_gemini_only_pre_submit_failure_never_falls_back(tmp_path, monkeypatch):
    with run_env(tmp_path, monkeypatch,
                 lambda _: json_handler({"ok": False}, health_payload={"ok": False})) as (c, _):
        with pytest.raises(Exception) as exc:
            c._maybe_dispatch_gemini(c.job("gemini_only"))
        assert exc.value.code == "DEPENDENCY_UNAVAILABLE"
        assert len(c.receipts()) == 1
        assert c.receipts()[0]["state"] == "NOT_SUBMITTED"


def test_post_submit_error_marks_outcome_unknown_no_fallback(tmp_path, monkeypatch):
    posts = []

    def handler(_):
        class Handler(json_handler({"error": "boom"}, 500)):
            def do_POST(self):
                posts.append(1)
                super().do_POST()
        return Handler

    with run_env(tmp_path, monkeypatch, handler) as (c, _):
        with pytest.raises(Exception) as exc:
            c._maybe_dispatch_gemini(c.job())
        assert exc.value.code == "OUTCOME_UNKNOWN"
        receipts = c.receipts()
        assert len(receipts) == 1
        assert receipts[0]["state"] == "OUTCOME_UNKNOWN"
        assert receipts[0]["pre_submit"] == 0
        assert receipts[0]["resolved_provider"] == "gemini"
        assert posts == [1]


def test_session_send_stays_on_chatgpt_path(tmp_path, monkeypatch):
    posts = []

    def handler(_):
        class Handler(json_handler({"ok": True})):
            def do_POST(self):
                posts.append(1)
                super().do_POST()
        return Handler

    with run_env(tmp_path, monkeypatch, handler) as (c, _):
        row = c.job()
        row["operation"] = "session.send"
        assert c._maybe_dispatch_gemini(row) is None
        assert posts == []
        assert c.receipts() == []


def test_disabled_dispatch_does_not_read_missing_arguments(tmp_path, monkeypatch):
    monkeypatch.setenv("SO_MCP_GEMINI_ENABLED", "0")
    c = Client(tmp_path)
    c._init_gemini_routing()
    assert c._maybe_dispatch_gemini({"operation": "session.create"}) is None
    for args in ({"provider": "gemini"}, {"routing_policy": "gemini_only"}):
        with pytest.raises(SessionOpsError) as exc:
            c._maybe_dispatch_gemini({
                "operation": "session.create",
                "arguments_json": json.dumps(args),
            })
        assert exc.value.code == "DEPENDENCY_UNAVAILABLE"
    assert c.receipts() == []


def test_invalid_arguments_json_fails_closed(tmp_path, monkeypatch):
    posts = []

    def handler(_):
        class Handler(json_handler({"ok": True})):
            def do_POST(self):
                posts.append(1)
                super().do_POST()
        return Handler

    with run_env(tmp_path, monkeypatch, handler) as (c, _):
        row = c.job()
        for raw in ("not json", "[]"):
            row["arguments_json"] = raw
            with pytest.raises(SessionOpsError) as exc:
                c._maybe_dispatch_gemini(row)
            assert exc.value.code == "INVALID_ARGUMENT"
        assert posts == []
        assert c.receipts() == []


def test_multi_node_failover_records_each_node_attempt(tmp_path, monkeypatch):
    posts_a, posts_b = [], []
    response = {"ok": True, "reply": "from-node-b", "conv": "failover-42"}

    def node_a(_):
        class Handler(json_handler({"pre_submit": True}, 503)):
            def do_POST(self):
                posts_a.append(1)
                super().do_POST()
        return Handler

    def node_b(_):
        class Handler(json_handler(response)):
            def do_POST(self):
                posts_b.append(1)
                super().do_POST()
        return Handler

    with run_env(tmp_path, monkeypatch, node_a, node_b) as (c, servers):
        a, b = servers
        result = c._maybe_dispatch_gemini(c.job())
        assert result["node_url"] == b.url
        first, second = c.receipts()
        assert first["attempt_seq"] == 1
        assert first["state"] == "NOT_SUBMITTED"
        assert first["pre_submit"] == 1
        assert first["node_url"] == a.url
        assert second["attempt_seq"] == 2
        assert second["state"] == "FINALIZED"
        assert second["node_url"] == b.url
        assert posts_a == posts_b == [1]


def test_total_timeout_3600_accepted_by_config():
    config = load_gemini_config_from_env({"SO_MCP_GEMINI_TOTAL_TIMEOUT_SEC": "3600"})
    assert config.total_timeout_sec == 3600.0
    with pytest.raises(GeminiConfigError):
        load_gemini_config_from_env({"SO_MCP_GEMINI_TOTAL_TIMEOUT_SEC": "3601"})
