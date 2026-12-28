import asyncio, json, os, sqlite3, sys, tempfile, types, unittest
from pathlib import Path


def _install_missing_sibling_stubs_if_needed() -> None:
    """Install minimal stubs when running without sibling modules."""
    for name, attrs in (
        ("src.session_ops.authority", {"SecureWorkItemStore": object, "authorize_event_resources": lambda *a, **kw: False}),
        ("src.session_ops.scopes", {"SUPPORTED_SCOPES": ["session_ops.read"]}),
        ("src.session_ops.server_config", {"DEFAULT_SHUTDOWN_WAIT_TIMEOUT_SEC": 5.0}),
    ):
        if name not in sys.modules:
            try:
                __import__(name)
            except ModuleNotFoundError:
                mod = types.ModuleType(name)
                for k, v in attrs.items():
                    setattr(mod, k, v)
                sys.modules[name] = mod


_install_missing_sibling_stubs_if_needed()
from src.session_ops.deployment_asgi import DeploymentASGI, _PROVENANCE_WORKER_EXISTS_SQL

CHATGPT_JOBS_DDL = (
    "CREATE TABLE IF NOT EXISTS chatgpt_jobs("
    "job_id TEXT PRIMARY KEY,tenant_id TEXT NOT NULL,principal_id TEXT NOT NULL,"
    "operation TEXT NOT NULL,idempotency_key TEXT NOT NULL,"
    "status TEXT NOT NULL CHECK(status IN ('queued','running','succeeded','failed')),"
    "conversation_id TEXT,requested_account TEXT,resolved_account TEXT,prompt_path TEXT,"
    "created_at TEXT NOT NULL,started_at TEXT,completed_at TEXT,result_json TEXT,"
    "error_json TEXT,outcome_unknown INTEGER NOT NULL DEFAULT 0,"
    "terminal_version INTEGER NOT NULL DEFAULT 0 CHECK(terminal_version>=0),"
    "arguments_json TEXT NOT NULL DEFAULT '{}',"
    "UNIQUE(tenant_id,principal_id,operation,idempotency_key));"
    "CREATE INDEX IF NOT EXISTS idx_chatgpt_jobs_provenance_send "
    "ON chatgpt_jobs(conversation_id) WHERE operation='session.send' AND status='succeeded';"
)

C_OK = "11111111-1111-4111-8111-111111111111"
C_FAIL = "22222222-2222-4222-8222-222222222222"
C_QUEUE = "33333333-3333-4333-8333-333333333333"
C_CREATE = "44444444-4444-4444-8444-444444444444"
C_MISS = "55555555-5555-4555-8555-555555555555"
_INS = (
    "INSERT INTO chatgpt_jobs(job_id,tenant_id,principal_id,operation,"
    "idempotency_key,status,conversation_id,created_at) VALUES(?,?,?,?,?,?,?,?)"
)
_Q = f"conversation_id={C_OK}".encode("ascii")
_ERR = lambda e: {"ok": False, "error": e}


async def _dummy_inner(scope, receive, send):
    body = b'{"inner":true}'
    await send({"type": "http.response.start", "status": 200, "headers": [
        (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode("ascii"))
    ]})
    await send({"type": "http.response.body", "body": body})


def _call_asgi(
    app: DeploymentASGI, *, method="GET", path="/internal/provenance/worker-exists",
    query_string=b"", client=("127.0.0.1", 54321), headers=None,
):
    scope = {"type": "http", "method": method, "path": path, "query_string": query_string,
             "headers": [(b"host", b"127.0.0.1:8791")] if headers is None else headers}
    if client is not None:
        scope["client"] = client
    msgs = []

    async def recv(): return {"type": "http.request", "body": b"", "more_body": False}
    async def send(m): msgs.append(m)

    asyncio.run(app(scope, recv, send))
    start = next(m for m in msgs if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in msgs if m["type"] == "http.response.body")
    return start["status"], {k.lower(): v for k, v in start.get("headers", [])}, body


def _make_app(db_path):
    return DeploymentASGI(
        _dummy_inner, issuer="https://issuer.example.com",
        audience="https://mcp.example.com/mcp", provenance_db_path=db_path,
    )


def _seed_wal_db(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(CHATGPT_JOBS_DDL)
        conn.executemany(_INS, [
            ("job-1", "t1", "p1", "session.send", "k1", "succeeded", C_OK, "2026-12-28T00:00:00Z"),
            ("job-2", "t1", "p1", "session.send", "k2", "failed", C_FAIL, "2026-12-28T00:01:00Z"),
            ("job-3", "t1", "p1", "session.send", "k3", "queued", C_QUEUE, "2026-12-28T00:02:00Z"),
            ("job-4", "t1", "p1", "session.create", "k4", "succeeded", C_CREATE, "2026-12-28T00:03:00Z"),
        ])
        conn.commit()
    finally:
        conn.close()


class TestInternalProvenanceEndpoint(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "so_mcp.db"
        _seed_wal_db(self.db_path)
        self.app = _make_app(self.db_path)
        self._saved_timeout = os.environ.pop("SO_MCP_PROVENANCE_DB_TIMEOUT_S", None)

    def tearDown(self) -> None:
        if self._saved_timeout is not None:
            os.environ["SO_MCP_PROVENANCE_DB_TIMEOUT_S"] = self._saved_timeout
        else:
            os.environ.pop("SO_MCP_PROVENANCE_DB_TIMEOUT_S", None)
        self._tmpdir.cleanup()

    def test_hit_succeeded_session_send_returns_200_true(self) -> None:
        s, h, b = _call_asgi(self.app, query_string=_Q)
        self.assertEqual((s, h.get(b"content-type"), h.get(b"cache-control")), (200, b"application/json", b"no-store"))
        self.assertEqual(json.loads(b), {"ok": True, "exists": True, "conversation_id": C_OK})

    def test_misses_return_200_false(self) -> None:
        for cid in (C_MISS, C_FAIL, C_QUEUE, C_CREATE):
            with self.subTest(conv_id=cid):
                s, h, b = _call_asgi(self.app, query_string=f"conversation_id={cid}".encode("ascii"))
                self.assertEqual((s, h.get(b"cache-control")), (200, b"no-store"))
                self.assertEqual(json.loads(b), {"ok": True, "exists": False, "conversation_id": cid})

    def test_invalid_missing_or_duplicate_conversation_id_returns_400(self) -> None:
        for q in (
            b"", b"conversation_id=", b"conversation_id=not-a-uuid",
            b"conversation_id=AAAAAAAA-1111-4111-8111-111111111111",
            f"conversation_id={C_OK}&conversation_id={C_FAIL}".encode("ascii"),
            f"conversation_id={C_OK}&extra=1".encode("ascii"),
            f"conversation_id={C_OK}%0a".encode("ascii"),
            b"conversation_id=" + b"a" * 100,
        ):
            with self.subTest(query=q):
                s, _, b = _call_asgi(self.app, query_string=q)
                self.assertEqual((s, json.loads(b)), (400, _ERR("invalid_conversation_id")))

    def test_non_get_method_returns_405_with_allow_get(self) -> None:
        for m in ("POST", "PUT", "DELETE", "HEAD"):
            with self.subTest(method=m):
                s, h, b = _call_asgi(self.app, method=m, query_string=_Q)
                self.assertEqual((s, h.get(b"allow")), (405, b"GET"))
                if m != "HEAD":
                    self.assertEqual(json.loads(b), _ERR("method_not_allowed"))

    def test_non_loopback_or_missing_client_returns_403(self) -> None:
        for c in (("10.0.0.5", 12345), ("192.168.1.10", 80), None):
            with self.subTest(client=c):
                s, _, b = _call_asgi(self.app, client=c, query_string=_Q)
                self.assertEqual((s, json.loads(b)), (403, _ERR("forbidden")))

    def test_loopback_client_variants_accepted(self) -> None:
        for ip in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
            with self.subTest(client_ip=ip):
                s, _, b = _call_asgi(self.app, client=(ip, 55555), query_string=_Q)
                self.assertEqual(s, 200)
                self.assertTrue(json.loads(b)["exists"])

    def test_proxy_forwarding_headers_rejected_with_403(self) -> None:
        for hdr in (
            (b"x-forwarded-for", b"203.0.113.10"), (b"X-Real-IP", b"203.0.113.10"),
            (b"Forwarded", b"for=203.0.113.10"), (b"CF-Connecting-IP", b"203.0.113.10"),
            (b"X-Forwarded-Host", b"so-mcp.example.com"), (b"X-Forwarded-Proto", b"https"),
            (b"X-Forwarded-Port", b"443"), (b"X-Forwarded-Prefix", b"/api"),
            (b"X-Original-Forwarded-For", b"203.0.113.10"), (b"True-Client-IP", b"203.0.113.10"),
            (b"Via", b"1.1 proxy.example.com"), (b"X-Envoy-External-Address", b"203.0.113.10"),
            (b"X-Client-IP", b"203.0.113.10"),
        ):
            with self.subTest(header=hdr[0]):
                s, _, b = _call_asgi(self.app, headers=[(b"host", b"127.0.0.1:8791"), hdr], query_string=_Q)
                self.assertEqual((s, json.loads(b)), (403, _ERR("forbidden")))

    def test_host_header_validation(self) -> None:
        for bad in (
            [(b"host", b"so-mcp.example.com")], [(b"host", b"so-mcp.example.com:8791")], [],
            [(b"host", b"127.0.0.1:8791"), (b"host", b"localhost:8791")],
            [(b"host", b"127.0.0.1.evil.com:8791")], [(b"host", b"127.0.0.1:\xb2")],
            [(b"host", b"127.0.0.1:\xb3")], [(b"host", b"localhost:\xb9")],
            [(b"host", b"127.0.0.1:0")], [(b"host", b"127.0.0.1:65536")], [(b"host", b"127.0.0.1:123456")],
        ):
            with self.subTest(headers=bad):
                s, _, b = _call_asgi(self.app, headers=bad, query_string=_Q)
                self.assertEqual((s, json.loads(b)), (403, _ERR("forbidden")))
        for good in (b"127.0.0.1:8791", b"127.0.0.1", b"localhost:8791", b"localhost", b"[::1]:8791", b"[::1]"):
            with self.subTest(good_host=good):
                s, _, b = _call_asgi(self.app, headers=[(b"host", good)], query_string=_Q)
                self.assertEqual(s, 200)
                self.assertTrue(json.loads(b)["exists"])

    def test_draining_returns_503(self) -> None:
        self.app._draining = True
        s, _, b = _call_asgi(self.app, query_string=_Q)
        self.assertEqual((s, json.loads(b)), (503, _ERR("draining")))

    def test_unconfigured_or_missing_db_returns_503_without_leaking_path(self) -> None:
        s, _, b = _call_asgi(_make_app(None), query_string=_Q)
        self.assertEqual((s, json.loads(b)), (503, _ERR("provenance_unavailable")))
        missing = Path(self._tmpdir.name) / "does_not_exist.db"
        with self.assertLogs("so-mcp", level="WARNING") as cm:
            s, _, b = _call_asgi(_make_app(missing), query_string=_Q)
        self.assertEqual((s, json.loads(b)), (503, _ERR("provenance_db_error")))
        self.assertNotIn(str(missing).encode("utf-8"), b)
        self.assertFalse(missing.exists())
        log = "\n".join(cm.output)
        self.assertIn("error_type=", log)
        self.assertNotIn(str(missing), log)

    def test_symlink_db_path_returns_503_without_leaking_path(self) -> None:
        link = Path(self._tmpdir.name) / "so_mcp_link.db"
        link.symlink_to(self.db_path)
        with self.assertLogs("so-mcp", level="WARNING") as cm:
            s, _, b = _call_asgi(_make_app(link), query_string=_Q)
        self.assertEqual((s, json.loads(b)), (503, _ERR("provenance_db_error")))
        log = "\n".join(cm.output)
        self.assertIn("error_type=PermissionError", log)
        for p in (link, self.db_path):
            self.assertNotIn(str(p).encode("utf-8"), b)
            self.assertNotIn(str(p), log)

    def test_provenance_query_uses_partial_index(self) -> None:
        conn = sqlite3.connect(str(self.db_path))
        try:
            rows = conn.execute(f"EXPLAIN QUERY PLAN {_PROVENANCE_WORKER_EXISTS_SQL}", (C_OK,)).fetchall()
        finally:
            conn.close()
        plan = "\n".join(str(r[3]) for r in rows)
        self.assertIn("idx_chatgpt_jobs_provenance_send", plan)
        self.assertNotIn("SCAN chatgpt_jobs", plan)

    def test_invalid_timeout_env_fails_closed_with_503(self) -> None:
        for val in ("0.01", "999", "nan", "abc"):
            with self.subTest(timeout_env=val):
                os.environ["SO_MCP_PROVENANCE_DB_TIMEOUT_S"] = val
                with self.assertLogs("so-mcp", level="WARNING") as cm:
                    s, _, b = _call_asgi(self.app, query_string=_Q)
                self.assertEqual((s, json.loads(b)), (503, _ERR("provenance_unavailable")))
                log = "\n".join(cm.output)
                self.assertIn("error_type=ValueError", log)
                self.assertNotIn(str(self.db_path), log)

    def test_wal_concurrent_writer_read_only_sees_committed_row(self) -> None:
        new_c = "66666666-6666-4666-8666-666666666666"
        w = sqlite3.connect(str(self.db_path))
        try:
            w.execute(_INS, ("job-5", "t1", "p1", "session.send", "k5", "succeeded", new_c, "2026-12-28T00:05:00Z"))
            w.commit()
            w.execute("BEGIN IMMEDIATE")
            s, _, b = _call_asgi(self.app, query_string=f"conversation_id={new_c}".encode("ascii"))
            self.assertEqual((s, json.loads(b)), (200, {"ok": True, "exists": True, "conversation_id": new_c}))
            w.rollback()
        finally:
            w.close()

    def test_existing_endpoints_unaffected(self) -> None:
        for path, exp in (("/healthz", {"status": "ok"}), ("/mcp", {"inner": True})):
            s, _, b = _call_asgi(self.app, path=path)
            self.assertEqual((s, json.loads(b)), (200, exp))
        s, _, b = _call_asgi(self.app, path="/readyz")
        self.assertEqual((s, json.loads(b)["status"]), (200, "ready"))


if __name__ == "__main__":
    unittest.main()
