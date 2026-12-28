import asyncio
import json
import os
import sqlite3
import sys
import tempfile
import types
import unittest
from pathlib import Path


def _install_missing_sibling_stubs_if_needed() -> None:
    """Allow running this test file in minimal checkouts missing sibling modules."""
    if "src.session_ops.authority" not in sys.modules:
        try:
            import src.session_ops.authority  # noqa: F401
        except ModuleNotFoundError:
            mod = types.ModuleType("src.session_ops.authority")
            mod.SecureWorkItemStore = object
            mod.authorize_event_resources = lambda *args, **kwargs: False
            sys.modules["src.session_ops.authority"] = mod
    if "src.session_ops.scopes" not in sys.modules:
        try:
            import src.session_ops.scopes  # noqa: F401
        except ModuleNotFoundError:
            mod = types.ModuleType("src.session_ops.scopes")
            mod.SUPPORTED_SCOPES = ["session_ops.read"]
            sys.modules["src.session_ops.scopes"] = mod
    if "src.session_ops.server_config" not in sys.modules:
        try:
            import src.session_ops.server_config  # noqa: F401
        except ModuleNotFoundError:
            mod = types.ModuleType("src.session_ops.server_config")
            mod.DEFAULT_SHUTDOWN_WAIT_TIMEOUT_SEC = 5.0
            sys.modules["src.session_ops.server_config"] = mod


_install_missing_sibling_stubs_if_needed()

from src.session_ops.deployment_asgi import (
    DeploymentASGI,
    _PROVENANCE_WORKER_EXISTS_SQL,
)

CHATGPT_JOBS_DDL = """
CREATE TABLE IF NOT EXISTS chatgpt_jobs (
    job_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    principal_id TEXT NOT NULL,
    operation TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('queued','running','succeeded','failed')),
    conversation_id TEXT,
    requested_account TEXT,
    resolved_account TEXT,
    prompt_path TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    completed_at TEXT,
    result_json TEXT,
    error_json TEXT,
    outcome_unknown INTEGER NOT NULL DEFAULT 0,
    terminal_version INTEGER NOT NULL DEFAULT 0 CHECK(terminal_version >= 0),
    arguments_json TEXT NOT NULL DEFAULT '{}',
    UNIQUE(tenant_id, principal_id, operation, idempotency_key)
);
CREATE INDEX IF NOT EXISTS idx_chatgpt_jobs_provenance_send
    ON chatgpt_jobs(conversation_id)
    WHERE operation = 'session.send' AND status = 'succeeded';
"""

CONV_SUCCEEDED_SEND = "11111111-1111-4111-8111-111111111111"
CONV_FAILED_SEND = "22222222-2222-4222-8222-222222222222"
CONV_QUEUED_SEND = "33333333-3333-4333-8333-333333333333"
CONV_SUCCEEDED_CREATE = "44444444-4444-4444-8444-444444444444"
CONV_MISSING = "55555555-5555-4555-8555-555555555555"


async def _dummy_inner(scope, receive, send):
    body = b'{"inner":true}'
    await send(
        {
            "type": "http.response.start",
            "status": 200,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


def _call_asgi(
    app: DeploymentASGI,
    *,
    method: str = "GET",
    path: str = "/internal/provenance/worker-exists",
    query_string: bytes = b"",
    client: tuple[str, int] | None = ("127.0.0.1", 54321),
    headers: list[tuple[bytes, bytes]] | None = None,
) -> tuple[int, dict[bytes, bytes], bytes]:
    if headers is None:
        headers = [(b"host", b"127.0.0.1:8791")]
    scope: dict = {
        "type": "http",
        "method": method,
        "path": path,
        "query_string": query_string,
        "headers": headers,
    }
    if client is not None:
        scope["client"] = client

    messages: list[dict] = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        messages.append(message)

    asyncio.run(app(scope, receive, send))
    start = next(m for m in messages if m["type"] == "http.response.start")
    body = b"".join(
        m.get("body", b"") for m in messages if m["type"] == "http.response.body"
    )
    header_map = {k.lower(): v for k, v in start.get("headers", [])}
    return start["status"], header_map, body


def _seed_wal_db(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(CHATGPT_JOBS_DDL)
        rows = [
            ("job-1", "t1", "p1", "session.send", "k1", "succeeded", CONV_SUCCEEDED_SEND, "2026-12-28T00:00:00Z"),
            ("job-2", "t1", "p1", "session.send", "k2", "failed", CONV_FAILED_SEND, "2026-12-28T00:01:00Z"),
            ("job-3", "t1", "p1", "session.send", "k3", "queued", CONV_QUEUED_SEND, "2026-12-28T00:02:00Z"),
            ("job-4", "t1", "p1", "session.create", "k4", "succeeded", CONV_SUCCEEDED_CREATE, "2026-12-28T00:03:00Z"),
        ]
        conn.executemany(
            """
            INSERT INTO chatgpt_jobs(
                job_id, tenant_id, principal_id, operation,
                idempotency_key, status, conversation_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        conn.commit()
    finally:
        conn.close()


class TestInternalProvenanceEndpoint(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "so_mcp.db"
        _seed_wal_db(self.db_path)
        self.app = DeploymentASGI(
            _dummy_inner,
            issuer="https://issuer.example.com",
            audience="https://mcp.example.com/mcp",
            provenance_db_path=self.db_path,
        )
        self._saved_timeout = os.environ.pop("SO_MCP_PROVENANCE_DB_TIMEOUT_S", None)

    def tearDown(self) -> None:
        if self._saved_timeout is not None:
            os.environ["SO_MCP_PROVENANCE_DB_TIMEOUT_S"] = self._saved_timeout
        else:
            os.environ.pop("SO_MCP_PROVENANCE_DB_TIMEOUT_S", None)
        self._tmpdir.cleanup()

    def test_hit_succeeded_session_send_returns_200_true(self) -> None:
        status, headers, body = _call_asgi(
            self.app,
            query_string=f"conversation_id={CONV_SUCCEEDED_SEND}".encode("ascii"),
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get(b"content-type"), b"application/json")
        self.assertEqual(headers.get(b"cache-control"), b"no-store")
        self.assertEqual(
            json.loads(body),
            {"ok": True, "exists": True, "conversation_id": CONV_SUCCEEDED_SEND},
        )

    def test_misses_return_200_false(self) -> None:
        for conv_id in (
            CONV_MISSING,
            CONV_FAILED_SEND,
            CONV_QUEUED_SEND,
            CONV_SUCCEEDED_CREATE,
        ):
            with self.subTest(conv_id=conv_id):
                status, headers, body = _call_asgi(
                    self.app,
                    query_string=f"conversation_id={conv_id}".encode("ascii"),
                )
                self.assertEqual(status, 200)
                self.assertEqual(headers.get(b"cache-control"), b"no-store")
                self.assertEqual(
                    json.loads(body),
                    {"ok": True, "exists": False, "conversation_id": conv_id},
                )

    def test_invalid_missing_or_duplicate_conversation_id_returns_400(self) -> None:
        bad_queries = [
            b"",
            b"conversation_id=",
            b"conversation_id=not-a-uuid",
            b"conversation_id=AAAAAAAA-1111-4111-8111-111111111111",
            f"conversation_id={CONV_SUCCEEDED_SEND}&conversation_id={CONV_FAILED_SEND}".encode("ascii"),
            f"conversation_id={CONV_SUCCEEDED_SEND}&extra=1".encode("ascii"),
            f"conversation_id={CONV_SUCCEEDED_SEND}%0a".encode("ascii"),
            b"conversation_id=" + b"a" * 100,
        ]
        for query in bad_queries:
            with self.subTest(query=query):
                status, _, body = _call_asgi(self.app, query_string=query)
                self.assertEqual(status, 400)
                self.assertEqual(
                    json.loads(body),
                    {"ok": False, "error": "invalid_conversation_id"},
                )

    def test_non_get_method_returns_405_with_allow_get(self) -> None:
        for method in ("POST", "PUT", "DELETE", "HEAD"):
            with self.subTest(method=method):
                status, headers, body = _call_asgi(
                    self.app,
                    method=method,
                    query_string=f"conversation_id={CONV_SUCCEEDED_SEND}".encode("ascii"),
                )
                self.assertEqual(status, 405)
                self.assertEqual(headers.get(b"allow"), b"GET")
                if method != "HEAD":
                    self.assertEqual(
                        json.loads(body),
                        {"ok": False, "error": "method_not_allowed"},
                    )

    def test_non_loopback_or_missing_client_returns_403(self) -> None:
        for bad_client in (("10.0.0.5", 12345), ("192.168.1.10", 80), None):
            with self.subTest(client=bad_client):
                status, _, body = _call_asgi(
                    self.app,
                    client=bad_client,
                    query_string=f"conversation_id={CONV_SUCCEEDED_SEND}".encode("ascii"),
                )
                self.assertEqual(status, 403)
                self.assertEqual(json.loads(body), {"ok": False, "error": "forbidden"})

    def test_loopback_client_variants_accepted(self) -> None:
        for client_ip in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
            with self.subTest(client_ip=client_ip):
                status, _, body = _call_asgi(
                    self.app,
                    client=(client_ip, 55555),
                    query_string=f"conversation_id={CONV_SUCCEEDED_SEND}".encode("ascii"),
                )
                self.assertEqual(status, 200)
                self.assertTrue(json.loads(body)["exists"])

    def test_proxy_forwarding_headers_rejected_with_403(self) -> None:
        proxy_headers = [
            (b"x-forwarded-for", b"203.0.113.10"),
            (b"X-Real-IP", b"203.0.113.10"),
            (b"Forwarded", b"for=203.0.113.10"),
            (b"CF-Connecting-IP", b"203.0.113.10"),
            (b"X-Forwarded-Host", b"so-mcp.example.com"),
            (b"X-Forwarded-Proto", b"https"),
            (b"X-Forwarded-Port", b"443"),
            (b"X-Forwarded-Prefix", b"/api"),
            (b"X-Original-Forwarded-For", b"203.0.113.10"),
            (b"True-Client-IP", b"203.0.113.10"),
            (b"Via", b"1.1 proxy.example.com"),
            (b"X-Envoy-External-Address", b"203.0.113.10"),
            (b"X-Client-IP", b"203.0.113.10"),
        ]
        for header in proxy_headers:
            with self.subTest(header=header[0]):
                status, _, body = _call_asgi(
                    self.app,
                    headers=[(b"host", b"127.0.0.1:8791"), header],
                    query_string=f"conversation_id={CONV_SUCCEEDED_SEND}".encode("ascii"),
                )
                self.assertEqual(status, 403)
                self.assertEqual(json.loads(body), {"ok": False, "error": "forbidden"})

    def test_host_header_validation(self) -> None:
        for bad_headers in (
            [(b"host", b"so-mcp.example.com")],
            [(b"host", b"so-mcp.example.com:8791")],
            [],
            [(b"host", b"127.0.0.1:8791"), (b"host", b"localhost:8791")],
            [(b"host", b"127.0.0.1.evil.com:8791")],
            [(b"host", b"127.0.0.1:\xb2")],
            [(b"host", b"127.0.0.1:\xb3")],
            [(b"host", b"localhost:\xb9")],
            [(b"host", b"127.0.0.1:0")],
            [(b"host", b"127.0.0.1:65536")],
            [(b"host", b"127.0.0.1:123456")],
        ):
            with self.subTest(headers=bad_headers):
                status, _, body = _call_asgi(
                    self.app,
                    headers=bad_headers,
                    query_string=f"conversation_id={CONV_SUCCEEDED_SEND}".encode("ascii"),
                )
                self.assertEqual(status, 403)
                self.assertEqual(json.loads(body), {"ok": False, "error": "forbidden"})

        for good_host in (
            b"127.0.0.1:8791",
            b"127.0.0.1",
            b"localhost:8791",
            b"localhost",
            b"[::1]:8791",
            b"[::1]",
        ):
            with self.subTest(good_host=good_host):
                status, _, body = _call_asgi(
                    self.app,
                    headers=[(b"host", good_host)],
                    query_string=f"conversation_id={CONV_SUCCEEDED_SEND}".encode("ascii"),
                )
                self.assertEqual(status, 200)
                self.assertTrue(json.loads(body)["exists"])

    def test_draining_returns_503(self) -> None:
        self.app._draining = True
        status, _, body = _call_asgi(
            self.app,
            query_string=f"conversation_id={CONV_SUCCEEDED_SEND}".encode("ascii"),
        )
        self.assertEqual(status, 503)
        self.assertEqual(json.loads(body), {"ok": False, "error": "draining"})

    def test_unconfigured_or_missing_db_returns_503_without_leaking_path(self) -> None:
        unconfigured = DeploymentASGI(
            _dummy_inner,
            issuer="https://issuer.example.com",
            audience="https://mcp.example.com/mcp",
        )
        status, _, body = _call_asgi(
            unconfigured,
            query_string=f"conversation_id={CONV_SUCCEEDED_SEND}".encode("ascii"),
        )
        self.assertEqual(status, 503)
        self.assertEqual(
            json.loads(body),
            {"ok": False, "error": "provenance_unavailable"},
        )

        missing_path = Path(self._tmpdir.name) / "does_not_exist.db"
        missing_app = DeploymentASGI(
            _dummy_inner,
            issuer="https://issuer.example.com",
            audience="https://mcp.example.com/mcp",
            provenance_db_path=missing_path,
        )
        with self.assertLogs("so-mcp", level="WARNING") as cm:
            status, _, body = _call_asgi(
                missing_app,
                query_string=f"conversation_id={CONV_SUCCEEDED_SEND}".encode("ascii"),
            )
        self.assertEqual(status, 503)
        self.assertEqual(
            json.loads(body),
            {"ok": False, "error": "provenance_db_error"},
        )
        self.assertNotIn(str(missing_path).encode("utf-8"), body)
        self.assertFalse(missing_path.exists())
        log_output = "\n".join(cm.output)
        self.assertIn("error_type=", log_output)
        self.assertNotIn(str(missing_path), log_output)

    def test_symlink_db_path_returns_503_without_leaking_path(self) -> None:
        symlink_path = Path(self._tmpdir.name) / "so_mcp_link.db"
        symlink_path.symlink_to(self.db_path)
        symlink_app = DeploymentASGI(
            _dummy_inner,
            issuer="https://issuer.example.com",
            audience="https://mcp.example.com/mcp",
            provenance_db_path=symlink_path,
        )
        with self.assertLogs("so-mcp", level="WARNING") as cm:
            status, _, body = _call_asgi(
                symlink_app,
                query_string=f"conversation_id={CONV_SUCCEEDED_SEND}".encode("ascii"),
            )
        self.assertEqual(status, 503)
        self.assertEqual(
            json.loads(body),
            {"ok": False, "error": "provenance_db_error"},
        )
        self.assertNotIn(str(symlink_path).encode("utf-8"), body)
        self.assertNotIn(str(self.db_path).encode("utf-8"), body)
        log_output = "\n".join(cm.output)
        self.assertIn("error_type=PermissionError", log_output)
        self.assertNotIn(str(symlink_path), log_output)
        self.assertNotIn(str(self.db_path), log_output)

    def test_provenance_query_uses_partial_index(self) -> None:
        conn = sqlite3.connect(str(self.db_path))
        try:
            plan_rows = conn.execute(
                f"EXPLAIN QUERY PLAN {_PROVENANCE_WORKER_EXISTS_SQL}",
                (CONV_SUCCEEDED_SEND,),
            ).fetchall()
        finally:
            conn.close()
        plan_text = "\n".join(str(row[3]) for row in plan_rows)
        self.assertIn("idx_chatgpt_jobs_provenance_send", plan_text)
        self.assertNotIn("SCAN chatgpt_jobs", plan_text)

    def test_invalid_timeout_env_fails_closed_with_503(self) -> None:
        for bad_val in ("0.01", "999", "nan", "abc"):
            with self.subTest(timeout_env=bad_val):
                os.environ["SO_MCP_PROVENANCE_DB_TIMEOUT_S"] = bad_val
                with self.assertLogs("so-mcp", level="WARNING") as cm:
                    status, _, body = _call_asgi(
                        self.app,
                        query_string=f"conversation_id={CONV_SUCCEEDED_SEND}".encode("ascii"),
                    )
                self.assertEqual(status, 503)
                self.assertEqual(
                    json.loads(body),
                    {"ok": False, "error": "provenance_unavailable"},
                )
                log_output = "\n".join(cm.output)
                self.assertIn("error_type=ValueError", log_output)
                self.assertNotIn(str(self.db_path), log_output)

    def test_wal_concurrent_writer_read_only_sees_committed_row(self) -> None:
        new_conv = "66666666-6666-4666-8666-666666666666"
        writer = sqlite3.connect(str(self.db_path))
        try:
            writer.execute(
                """
                INSERT INTO chatgpt_jobs(
                    job_id, tenant_id, principal_id, operation,
                    idempotency_key, status, conversation_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                ("job-5", "t1", "p1", "session.send", "k5", "succeeded", new_conv, "2026-12-28T00:05:00Z"),
            )
            writer.commit()
            # Hold an open write transaction while provenance performs its read.
            writer.execute("BEGIN IMMEDIATE")
            status, _, body = _call_asgi(
                self.app,
                query_string=f"conversation_id={new_conv}".encode("ascii"),
            )
            self.assertEqual(status, 200)
            self.assertEqual(
                json.loads(body),
                {"ok": True, "exists": True, "conversation_id": new_conv},
            )
            writer.rollback()
        finally:
            writer.close()

    def test_existing_endpoints_unaffected(self) -> None:
        status, _, body = _call_asgi(self.app, path="/healthz")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"status": "ok"})

        status, _, body = _call_asgi(self.app, path="/readyz")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["status"], "ready")

        status, _, body = _call_asgi(self.app, path="/mcp")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"inner": True})


if __name__ == "__main__":
    unittest.main()
