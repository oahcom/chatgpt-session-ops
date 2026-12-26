"""Two-phase Gemini transport, config guard, and schema migration tests (Part 1)."""

from __future__ import annotations

import json
import sqlite3
import threading
import unittest
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from src.session_ops.direct_client_pkg.gemini_bridge_runner import (
    GeminiBridgeError,
    GeminiChannelRouter,
    GeminiSubmitResult,
)
from src.session_ops.direct_client_pkg.gemini_config import (
    GeminiConfigError,
    GeminiNodeConfig,
    GeminiRuntimeConfig,
    load_gemini_config_from_env,
)
from src.session_ops.direct_client_pkg.gemini_schema import ensure_channel_dispatch_schema


def _iso(offset_sec: float = 0.0) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=offset_sec)).isoformat(timespec="seconds").replace("+00:00", "Z")


def _cfg(url: str, *, probe_interval: float = 12.0, total_timeout: float = 3600.0) -> GeminiRuntimeConfig:
    node = GeminiNodeConfig(url=url, host="127.0.0.1", port=int(url.rsplit(":", 1)[1]), priority=100, max_concurrency=2)
    return GeminiRuntimeConfig(
        enabled=True, nodes=(node,), max_workers=2, max_queue_size=8,
        connect_timeout_sec=3.0, first_byte_timeout_sec=5.0,
        total_timeout_sec=total_timeout, queue_wait_timeout_sec=5.0,
        fallback_wait_sec=5.0, health_interval_sec=10.0, health_timeout_sec=3.0,
        cb_failure_threshold=3, cb_cooldown_sec=5.0, local_min_free_mb=256,
        max_reply_bytes=1048576, default_routing_policy="gemini_only",
        probe_interval_sec=probe_interval,
    )


@contextmanager
def _bridge(handler_fn):
    seen: list[tuple[str, dict]] = []

    class Handler(BaseHTTPRequestHandler):
        def _send(self, code: int, obj: dict) -> None:
            raw = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            self._send(200, {"ok": True, "extensionConnected": True, "memAvailableMB": 2048})

        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or "0") or b"{}"))
            seen.append((self.path, body))
            self._send(*handler_fn(self.path, body, len(seen)))

        def log_message(self, *args) -> None:
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        yield f"http://127.0.0.1:{srv.server_port}", seen
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=3)


class TwoPhaseGeminiPart1Tests(unittest.TestCase):
    def test_01_config_probe_interval_bounds(self) -> None:
        with self.assertRaises(GeminiConfigError):
            load_gemini_config_from_env({"SO_MCP_GEMINI_PROBE_INTERVAL_SEC": "0.05"})
        self.assertEqual(load_gemini_config_from_env({"SO_MCP_GEMINI_PROBE_INTERVAL_SEC": "1.0"}).probe_interval_sec, 1.0)
        self.assertEqual(load_gemini_config_from_env({}).probe_interval_sec, 12.0)

    def test_02_submit_loopback_contract_and_prev_model_count_validation(self) -> None:
        cases = iter([
            (200, {"ok": True, "reply": "instant", "conv": "c_sync"}),
            (200, {"ok": True, "status": "running", "conv": "c_run", "prevModelCount": 2}),
            (200, {"ok": True, "status": "running", "conv": "c_b", "prevModelCount": True}),
            (200, {"ok": True, "status": "running", "conv": "c_n", "prevModelCount": -1}),
            (200, {"ok": True, "status": "running", "conv": "c_s", "prevModelCount": "bad"}),
            (503, {"pre_submit": True, "error": "busy"}),
            (502, {"error": "ambiguous"}),
        ])
        with _bridge(lambda p, b, n: next(cases)) as (url, seen):
            router = GeminiChannelRouter(_cfg(url))
            orig_req, timeouts = router._request, []

            def _spy(u, m, *, body=None, timeout, limit):
                if u.endswith("/send"):
                    timeouts.append(timeout)
                return orig_req(u, m, body=body, timeout=timeout, limit=limit)

            with mock.patch.object(router, "_request", side_effect=_spy):
                r_sync = router.submit("hi", new_chat=True)
                self.assertEqual((r_sync.status, r_sync.reply), ("complete", "instant"))
                r_run = router.submit("hi", new_chat=False, conv="c_run")
                self.assertIsInstance(r_run, GeminiSubmitResult)
                self.assertEqual((r_run.status, r_run.bridge_chat_id, r_run.prev_model_count), ("running", "c_run", 2))
                for _ in range(3):
                    with self.assertRaises(GeminiBridgeError) as ctx:
                        router.submit("hi")
                    self.assertEqual((ctx.exception.code, ctx.exception.pre_submit), ("OUTCOME_UNKNOWN", False))
                router._reset_failure(url)
                with self.assertRaises(GeminiBridgeError) as ctx_pre:
                    router.submit("hi")
                self.assertEqual((ctx_pre.exception.code, ctx_pre.exception.pre_submit), ("NO_HEALTHY_NODES", True))
                router._reset_failure(url)
                with self.assertRaises(GeminiBridgeError) as ctx_amb:
                    router.submit("hi")
                self.assertEqual((ctx_amb.exception.code, ctx_amb.exception.pre_submit), ("OUTCOME_UNKNOWN", False))
            self.assertIs(seen[0][1]["wait"], False)
            self.assertEqual(timeouts[0], 145.0)
            router.close()

    def test_03_probe_loopback_contract_and_error_classification(self) -> None:
        replies = iter([
            (200, {"ok": True, "status": "complete", "reply": "done"}),
            (404, {"error": "Not found: POST /probe"}),
            (503, {"error": "overloaded"}),
        ])
        with _bridge(lambda p, b, n: next(replies)) as (url, seen):
            router = GeminiChannelRouter(_cfg(url))
            orig_req, timeouts = router._request, []

            def _spy(u, m, *, body=None, timeout, limit):
                timeouts.append(timeout)
                return orig_req(u, m, body=body, timeout=timeout, limit=limit)

            with mock.patch.object(router, "_request", side_effect=_spy):
                self.assertEqual(router.probe(url, "c_p", prev_model_count=3, prev_model_text="x" * 70000)["status"], "complete")
                with self.assertRaises(GeminiBridgeError) as c404:
                    router.probe(url, "c_p")
                self.assertFalse(c404.exception.retryable)
                with self.assertRaises(GeminiBridgeError) as c503:
                    router.probe(url, "c_p")
                self.assertTrue(c503.exception.retryable)
            self.assertEqual((seen[0][0], seen[0][1]["prevModelCount"], len(seen[0][1]["prevModelText"]), timeouts[0]), ("/probe", 3, 65536, 75.0))
            router.close()

    def test_04_schema_idempotent_prev_model_count_migration(self) -> None:
        with TemporaryDirectory() as tmp, closing(sqlite3.connect(Path(tmp) / "old.db")) as conn:
            conn.executescript("""
                CREATE TABLE chatgpt_jobs (job_id TEXT PRIMARY KEY, status TEXT NOT NULL, created_at TEXT NOT NULL);
                CREATE TABLE channel_dispatch_receipts (
                    receipt_id TEXT PRIMARY KEY, job_id TEXT NOT NULL, attempt_seq INTEGER NOT NULL,
                    tenant_id TEXT NOT NULL, principal_id TEXT NOT NULL, operation TEXT NOT NULL,
                    requested_provider TEXT NOT NULL, routing_policy TEXT NOT NULL, resolved_provider TEXT NOT NULL,
                    node_url TEXT, state TEXT NOT NULL, pre_submit INTEGER, http_status INTEGER, error_code TEXT,
                    conversation_id TEXT, bridge_chat_id TEXT, bridge_chat_url TEXT, archive_path TEXT,
                    archive_sha256 TEXT, archive_size INTEGER, fallback_from_provider TEXT, latency_ms INTEGER,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
            """)
            ensure_channel_dispatch_schema(conn, allow_alter=True)
            ensure_channel_dispatch_schema(conn, allow_alter=True)
            cols = {r[1]: r[4] for r in conn.execute("PRAGMA table_info(channel_dispatch_receipts)").fetchall()}
            self.assertEqual(cols["prev_model_count"], "0")


if __name__ == "__main__":
    unittest.main()
