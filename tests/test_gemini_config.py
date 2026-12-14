"""Unit tests for Fail-Closed Gemini channel config bounds and SSRF guards."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from src.session_ops.direct_client_pkg.gemini_config import (
    GeminiConfigError,
    _load_bridge_token,
    load_gemini_config_from_env,
    resolve_routing_policy,
    validate_loopback_bridge_url,
)


class GeminiConfigBoundsTestCase(unittest.TestCase):
    def test_default_disabled_config_loads_cleanly(self) -> None:
        cfg = load_gemini_config_from_env({}, chatgpt_workers=16)
        self.assertFalse(cfg.enabled)
        self.assertEqual(cfg.nodes, ())
        self.assertEqual(cfg.default_routing_policy, "chatgpt_only")

    def test_disabled_mode_ignores_stale_bridge_token_file(self) -> None:
        for token_path in ("/nonexistent/stale/bridge.token", "relative/stale.token"):
            with self.subTest(token_path=token_path):
                cfg = load_gemini_config_from_env(
                    {
                        "SO_MCP_GEMINI_ENABLED": "0",
                        "SO_MCP_GEMINI_BRIDGE_TOKEN_FILE": token_path,
                    },
                    chatgpt_workers=16,
                )
                self.assertFalse(cfg.enabled)
                self.assertIsNone(cfg.bridge_token)
                self.assertIsNone(cfg.bridge_token_file)

    def test_enabled_requires_nodes_and_combined_worker_cap(self) -> None:
        with self.assertRaises(GeminiConfigError):
            load_gemini_config_from_env({"SO_MCP_GEMINI_ENABLED": "1"}, chatgpt_workers=16)
        with self.assertRaises(GeminiConfigError):
            load_gemini_config_from_env(
                {
                    "SO_MCP_GEMINI_ENABLED": "1",
                    "SO_MCP_GEMINI_NODES": "http://127.0.0.1:3394|100|8",
                    "SO_MCP_GEMINI_MAX_WORKERS": "12",
                },
                chatgpt_workers=18,
            )
        cfg_ok = load_gemini_config_from_env(
            {
                "SO_MCP_GEMINI_ENABLED": "1",
                "SO_MCP_GEMINI_NODES": "http://127.0.0.1:3394|100|8",
                "SO_MCP_GEMINI_MAX_WORKERS": "8",
            },
            chatgpt_workers=16,
        )
        self.assertTrue(cfg_ok.enabled)
        self.assertEqual(len(cfg_ok.nodes), 1)

    def test_valid_nhong_and_vm43_nodes(self) -> None:
        cfg = load_gemini_config_from_env(
            {
                "SO_MCP_GEMINI_ENABLED": "1",
                "SO_MCP_GEMINI_NODES": "http://127.0.0.1:3394|100|8,http://127.0.0.1:3393|20|1",
                "SO_MCP_GEMINI_MAX_WORKERS": "8",
                "SO_MCP_GEMINI_MAX_QUEUE_SIZE": "24",
            },
            chatgpt_workers=16,
        )
        self.assertTrue(cfg.enabled)
        self.assertEqual(len(cfg.nodes), 2)
        self.assertEqual(cfg.nodes[0].port, 3394)
        self.assertEqual(cfg.nodes[1].max_concurrency, 1)

    def test_vm43_local_port_hard_concurrency_cap(self) -> None:
        with self.assertRaises(GeminiConfigError):
            load_gemini_config_from_env(
                {"SO_MCP_GEMINI_ENABLED": "1", "SO_MCP_GEMINI_NODES": "http://127.0.0.1:3393|20|3"},
                chatgpt_workers=8,
            )

    def test_ssrf_and_non_loopback_urls_fail_closed(self) -> None:
        for url in (
            "http://localhost:3394", "https://127.0.0.1:3394", "http://0.0.0.0:3394",
            "http://169.254.169.254:3394", "http://[::ffff:127.0.0.1]:3394", "http://2130706433:3394",
            "http://user:pass@127.0.0.1:3394", "http://127.0.0.1:3394/send", "http://127.0.0.1:8791",
        ):
            with self.subTest(url=url):
                with self.assertRaises(GeminiConfigError):
                    validate_loopback_bridge_url(url)

    def test_out_of_bounds_and_policy_fail_closed(self) -> None:
        for env in (
            {"SO_MCP_GEMINI_MAX_WORKERS": "0"}, {"SO_MCP_GEMINI_MAX_WORKERS": "99"},
            {"SO_MCP_GEMINI_CONNECT_TIMEOUT_SEC": "nan"}, {"SO_MCP_DEFAULT_ROUTING_POLICY": "gemini_only"},
            {"SO_MCP_PORT": "bad"},
        ):
            with self.subTest(env=env):
                with self.assertRaises(GeminiConfigError):
                    load_gemini_config_from_env(env, chatgpt_workers=8)
        self.assertEqual(resolve_routing_policy(provider="gemini", routing_policy=None), ("gemini_only", "gemini"))
        self.assertEqual(resolve_routing_policy(provider="gemini", routing_policy="gemini_first"), ("gemini_first", "gemini_first"))

    def test_bridge_token_file_security_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            valid_file = tmp_dir / "bridge.token"
            valid_file.write_text("  secret-token-value \n", encoding="utf-8")
            os.chmod(valid_file, 0o600)

            token, path_str = _load_bridge_token({"SO_MCP_GEMINI_BRIDGE_TOKEN_FILE": str(valid_file)})
            self.assertEqual(token, "secret-token-value")
            self.assertEqual(path_str, str(valid_file))

            cfg = load_gemini_config_from_env(
                {
                    "SO_MCP_GEMINI_ENABLED": "1",
                    "SO_MCP_GEMINI_NODES": "http://127.0.0.1:3394|100|8",
                    "SO_MCP_GEMINI_BRIDGE_TOKEN_FILE": str(valid_file),
                },
                chatgpt_workers=8,
            )
            self.assertEqual(cfg.bridge_token, "secret-token-value")
            self.assertEqual(cfg.bridge_token_file, str(valid_file))

            with self.assertRaises(GeminiConfigError):
                _load_bridge_token({"SO_MCP_GEMINI_BRIDGE_TOKEN_FILE": "relative/bridge.token"})

            empty_file = tmp_dir / "empty.token"
            empty_file.write_text("   \n", encoding="utf-8")
            os.chmod(empty_file, 0o600)
            with self.assertRaises(GeminiConfigError):
                _load_bridge_token({"SO_MCP_GEMINI_BRIDGE_TOKEN_FILE": str(empty_file)})

            if os.name != "nt":
                loose_file = tmp_dir / "loose.token"
                loose_file.write_text("secret", encoding="utf-8")
                os.chmod(loose_file, 0o644)
                with self.assertRaises(GeminiConfigError):
                    _load_bridge_token({"SO_MCP_GEMINI_BRIDGE_TOKEN_FILE": str(loose_file)})

                link_file = tmp_dir / "link.token"
                link_file.symlink_to(valid_file)
                with self.assertRaises(GeminiConfigError):
                    _load_bridge_token({"SO_MCP_GEMINI_BRIDGE_TOKEN_FILE": str(link_file)})

    def test_resolve_routing_policy_rejects_invalid_default_routing_policy(self) -> None:
        for invalid_default in ("bogus", "", None, 123):
            with self.subTest(default_routing_policy=invalid_default):
                with self.assertRaises(ValueError):
                    resolve_routing_policy(
                        provider=None,
                        routing_policy=None,
                        default_routing_policy=invalid_default,  # type: ignore[arg-type]
                    )
                with self.assertRaises(ValueError):
                    resolve_routing_policy(
                        provider="auto",
                        routing_policy=None,
                        default_routing_policy=invalid_default,  # type: ignore[arg-type]
                    )


if __name__ == "__main__":
    unittest.main()
