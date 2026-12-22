"""Contract tests for GeminiChannelRouter two-phase submit() and /probe."""

from __future__ import annotations

import io
import json
import unittest
import urllib.error
from unittest import mock

from src.session_ops.direct_client_pkg.gemini_bridge_runner import (
    GeminiBridgeError,
    GeminiChannelRouter,
    GeminiSubmitResult,
)
from src.session_ops.direct_client_pkg.gemini_config import load_gemini_config_from_env


def _make_router(total_timeout_sec: float = 3600.0) -> GeminiChannelRouter:
    cfg = load_gemini_config_from_env({
        "SO_MCP_GEMINI_ENABLED": "true",
        "SO_MCP_GEMINI_NODES": "http://127.0.0.1:3394",
        "SO_MCP_GEMINI_TOTAL_TIMEOUT_SEC": str(int(total_timeout_sec)),
    })
    return GeminiChannelRouter(cfg)


class GeminiTwoPhaseTransportTests(unittest.TestCase):
    def test_submit_uses_wait_false_and_timeout_above_server_subtimeout(self):
        router = _make_router(total_timeout_sec=3600.0)
        captured: dict = {}

        def _fake_request(url, method, *, body=None, timeout=None, limit=None):
            captured["url"] = url
            captured["method"] = method
            captured["body"] = json.loads(body.decode("utf-8"))
            captured["timeout"] = timeout
            resp = {"ok": True, "status": "running", "conv": "c_abc123", "url": "https://gemini.google.com/app/c_abc123", "prevModelCount": 2}
            return json.dumps(resp).encode("utf-8"), 200

        with (
            mock.patch.object(router, "is_node_healthy", return_value=True),
            mock.patch.object(router, "_request", side_effect=_fake_request),
        ):
            res = router.submit("hello", new_chat=False, conv="c_abc123")

        self.assertIsInstance(res, GeminiSubmitResult)
        self.assertEqual(res.status, "running")
        self.assertEqual(res.bridge_chat_id, "c_abc123")
        self.assertEqual(res.prev_model_count, 2)
        self.assertIs(captured["body"]["wait"], False)
        self.assertEqual(captured["body"]["conv"], "c_abc123")
        # Must strictly exceed nhong server.mjs subTimeout (130s)
        self.assertGreater(captured["timeout"], 130.0)
        self.assertEqual(captured["timeout"], 145.0)

    def test_submit_pre_submit_error_fails_over_while_non_pre_submit_raises_outcome_unknown(self):
        router = _make_router()

        def _make_http_err(code: int, payload: dict) -> urllib.error.HTTPError:
            return urllib.error.HTTPError(
                "http://127.0.0.1:3394/send",
                code,
                "Service Unavailable",
                hdrs={},
                fp=io.BytesIO(json.dumps(payload).encode("utf-8")),
            )

        # Real nhong pre-submit payload (with pre_submit=True) -> classified as pre_submit failover -> NO_HEALTHY_NODES
        pre_err = _make_http_err(
            503,
            {"ok": False, "errorCode": "GEMINI_EDITOR_BLOCKED", "error": "blocked", "retryable": True, "pre_submit": True},
        )
        with (
            mock.patch.object(router, "is_node_healthy", return_value=True),
            mock.patch.object(router, "_request", side_effect=pre_err),
        ):
            with self.assertRaises(GeminiBridgeError) as ctx:
                router.submit("hi")
        self.assertEqual(ctx.exception.code, "NO_HEALTHY_NODES")
        self.assertTrue(ctx.exception.pre_submit)

        # Non-pre-submit payload (no pre_submit flag) -> OUTCOME_UNKNOWN with pre_submit=False
        amb_err = _make_http_err(
            502,
            {"ok": False, "errorCode": "BRIDGE_ACTION_TIMEOUT", "error": "timeout"},
        )
        with (
            mock.patch.object(router, "is_node_healthy", return_value=True),
            mock.patch.object(router, "_request", side_effect=amb_err),
        ):
            with self.assertRaises(GeminiBridgeError) as ctx2:
                router.submit("hi")
        self.assertEqual(ctx2.exception.code, "OUTCOME_UNKNOWN")
        self.assertFalse(ctx2.exception.pre_submit)

    def test_probe_truncates_prev_model_text_and_classifies_http_errors(self):
        router = _make_router()
        captured: dict = {}

        def _fake_probe(url, method, *, body=None, timeout=None, limit=None):
            captured["url"] = url
            captured["body"] = json.loads(body.decode("utf-8"))
            captured["timeout"] = timeout
            return json.dumps({"ok": True, "status": "complete", "reply": "done"}).encode("utf-8"), 200

        with mock.patch.object(router, "_request", side_effect=_fake_probe):
            out = router.probe(
                "http://127.0.0.1:3394",
                "c_xyz",
                prev_model_count=3,
                prev_model_text="x" * 70000,
            )

        self.assertEqual(out["status"], "complete")
        self.assertEqual(captured["body"]["prevModelCount"], 3)
        self.assertEqual(len(captured["body"]["prevModelText"]), 65536)
        self.assertEqual(captured["timeout"], 75.0)

        err_404 = urllib.error.HTTPError(
            "http://127.0.0.1:3394/probe", 404, "Not Found", hdrs={}, fp=io.BytesIO(b'{"error":"missing"}')
        )
        with mock.patch.object(router, "_request", side_effect=err_404):
            with self.assertRaises(GeminiBridgeError) as ctx:
                router.probe("http://127.0.0.1:3394", "c_xyz")
        self.assertEqual(ctx.exception.code, "PROBE_HTTP_404")
        self.assertFalse(ctx.exception.retryable)

    def test_submit_invalid_prev_model_count_raises_outcome_unknown(self):
        router = _make_router()
        bad_payload = json.dumps({
            "ok": True,
            "status": "running",
            "chatId": "c_bad",
            "prevModelCount": "not-an-int",
        }).encode("utf-8")
        with mock.patch.object(router, "_request", return_value=(bad_payload, 200)):
            with self.assertRaises(GeminiBridgeError) as ctx:
                router.submit("hi", new_chat=True)
        self.assertEqual(ctx.exception.code, "OUTCOME_UNKNOWN")
        self.assertFalse(ctx.exception.pre_submit)


if __name__ == "__main__":
    unittest.main()
