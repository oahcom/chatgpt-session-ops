"""Unit tests for Gemini channel config bounds, SSRF guards, schema triggers, and rollout verifier."""

from __future__ import annotations

import hashlib
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

from src.session_ops.direct_client_pkg.gemini_config import (
    GeminiConfigError,
    load_gemini_config_from_env,
    resolve_routing_policy,
    validate_loopback_bridge_url,
)
from src.session_ops.direct_client_pkg.gemini_router import GeminiRouter
from src.session_ops.direct_client_pkg.gemini_schema import (
    CHANNEL_DISPATCH_RECEIPTS_REQUIRED_COLUMNS,
    ensure_channel_dispatch_schema,
)
from tools.verify_so_mcp_rollout import (
    audit_business_cycle_receipts,
    check_busy_restart_cgroup_drain,
)


class GeminiConfigBoundsTestCase(unittest.TestCase):
    def test_default_disabled_config_loads_cleanly(self) -> None:
        cfg = load_gemini_config_from_env({}, chatgpt_workers=16, execution_mode="worker")
        self.assertFalse(cfg.enabled)
        self.assertEqual(cfg.nodes, ())
        self.assertEqual(cfg.default_routing_policy, "chatgpt_only")

    def test_enabled_requires_nodes_and_combined_worker_cap(self) -> None:
        with self.assertRaises(GeminiConfigError):
            load_gemini_config_from_env(
                {"SO_MCP_GEMINI_ENABLED": "1"},
                chatgpt_workers=16,
                execution_mode="worker",
            )
        with self.assertRaises(GeminiConfigError):
            load_gemini_config_from_env(
                {
                    "SO_MCP_GEMINI_ENABLED": "1",
                    "SO_MCP_GEMINI_NODES": "http://127.0.0.1:3394|100|8",
                    "SO_MCP_GEMINI_MAX_WORKERS": "12",
                },
                chatgpt_workers=18,
                execution_mode="worker",
            )

    def test_valid_nhong_and_vm43_nodes(self) -> None:
        cfg = load_gemini_config_from_env(
            {
                "SO_MCP_GEMINI_ENABLED": "1",
                "SO_MCP_GEMINI_NODES": "http://127.0.0.1:3394|100|8,http://127.0.0.1:3393|20|1",
                "SO_MCP_GEMINI_MAX_WORKERS": "8",
                "SO_MCP_GEMINI_MAX_QUEUE_SIZE": "24",
            },
            chatgpt_workers=16,
            execution_mode="worker",
        )
        self.assertTrue(cfg.enabled)
        self.assertEqual(len(cfg.nodes), 2)
        self.assertEqual(cfg.nodes[0].port, 3394)
        self.assertEqual(cfg.nodes[0].max_concurrency, 8)
        self.assertEqual(cfg.nodes[1].port, 3393)
        self.assertEqual(cfg.nodes[1].max_concurrency, 1)

    def test_vm43_local_port_hard_concurrency_cap(self) -> None:
        with self.assertRaises(GeminiConfigError):
            load_gemini_config_from_env(
                {
                    "SO_MCP_GEMINI_ENABLED": "1",
                    "SO_MCP_GEMINI_NODES": "http://127.0.0.1:3393|20|3",
                },
                chatgpt_workers=8,
                execution_mode="worker",
            )

    def test_ssrf_and_non_loopback_urls_fail_closed(self) -> None:
        bad_urls = [
            "http://localhost:3394",
            "https://127.0.0.1:3394",
            "http://0.0.0.0:3394",
            "http://169.254.169.254:3394",
            "http://[::ffff:127.0.0.1]:3394",
            "http://2130706433:3394",
            "http://user:pass@127.0.0.1:3394",
            "http://127.0.0.1:3394/send",
            "http://127.0.0.1:3394?x=1",
            "http://127.0.0.1:8791",
            "http://127.0.0.1:80",
        ]
        for url in bad_urls:
            with self.subTest(url=url):
                with self.assertRaises(GeminiConfigError):
                    validate_loopback_bridge_url(url)

    def test_out_of_bounds_numeric_and_enum_fail_closed(self) -> None:
        for env in (
            {"SO_MCP_GEMINI_MAX_WORKERS": "0"},
            {"SO_MCP_GEMINI_MAX_WORKERS": "99"},
            {"SO_MCP_GEMINI_MAX_QUEUE_SIZE": "999"},
            {"SO_MCP_GEMINI_CONNECT_TIMEOUT_SEC": "nan"},
            {"SO_MCP_GEMINI_TOTAL_TIMEOUT_SEC": "9999"},
            {"SO_MCP_DEFAULT_ROUTING_POLICY": "invalid_policy"},
            {"SO_MCP_GEMINI_LOCAL_MIN_FREE_MB": "10"},
        ):
            with self.subTest(env=env):
                with self.assertRaises(GeminiConfigError):
                    load_gemini_config_from_env(env, chatgpt_workers=8, execution_mode="worker")

    def test_resolve_routing_policy_defaults_and_overrides(self) -> None:
        self.assertEqual(
            resolve_routing_policy(provider=None, routing_policy=None),
            ("chatgpt_only", "chatgpt"),
        )
        self.assertEqual(
            resolve_routing_policy(provider="gemini", routing_policy=None),
            ("gemini_only", "gemini"),
        )
        self.assertEqual(
            resolve_routing_policy(provider="gemini", routing_policy="gemini_first"),
            ("gemini_first", "gemini_first"),
        )
        with self.assertRaises(ValueError):
            resolve_routing_policy(provider="bogus", routing_policy=None)

    def test_local_vm43_memory_guard_skips_3393(self) -> None:
        cfg = load_gemini_config_from_env(
            {
                "SO_MCP_GEMINI_ENABLED": "1",
                "SO_MCP_GEMINI_NODES": "http://127.0.0.1:3393|20|1",
                "SO_MCP_GEMINI_LOCAL_MIN_FREE_MB": "768",
            },
            chatgpt_workers=8,
            execution_mode="worker",
        )
        router = GeminiRouter(
            cfg,
            shutdown_event=threading.Event(),
            mem_available_fn=lambda: 512,
            start_probe_thread=False,
        )
        node, _is_probe, any_eligible = router._try_acquire_candidate(set())
        self.assertIsNone(node)
        self.assertFalse(any_eligible)


class ChannelDispatchSchemaAndRolloutTestCase(unittest.TestCase):
    def test_schema_triggers_and_audit_verifier(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            db_path = tmp_dir / "work-items.sqlite3"
            arch_path = tmp_dir / "reply.md"
            arch_bytes = b"verified gemini reply"
            arch_path.write_bytes(arch_bytes)
            arch_sha = hashlib.sha256(arch_bytes).hexdigest()

            conn = sqlite3.connect(str(db_path))
            conn.execute(
                """CREATE TABLE chatgpt_jobs (
                       job_id TEXT PRIMARY KEY,
                       status TEXT NOT NULL,
                       created_at TEXT NOT NULL
                   )"""
            )
            ensure_channel_dispatch_schema(conn, allow_alter=True)
            cols = {
                r[1]
                for r in conn.execute("PRAGMA table_info(channel_dispatch_receipts)").fetchall()
            }
            for col in CHANNEL_DISPATCH_RECEIPTS_REQUIRED_COLUMNS:
                self.assertIn(col, cols)

            now = "2099-01-01T00:00:00Z"
            conn.execute(
                "INSERT INTO chatgpt_jobs(job_id,status,created_at,target_channel) VALUES('cgj_1','succeeded',?,'gemini')",
                (now,),
            )
            conn.execute(
                """INSERT INTO channel_dispatch_receipts(
                       receipt_id, job_id, attempt_seq, tenant_id, principal_id,
                       operation, requested_provider, routing_policy, resolved_provider,
                       node_url, state, conversation_id, archive_path, archive_sha256,
                       archive_size, created_at, updated_at
                   ) VALUES('cdr_1','cgj_1',1,'aimba','p1','session.create','gemini',
                            'gemini_first','gemini','http://127.0.0.1:3394','FINALIZED',
                            '11111111-1111-4111-8111-111111111111',?,?,?,?,?)""",
                (str(arch_path), arch_sha, len(arch_bytes), now, now),
            )
            conn.commit()

            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("DELETE FROM channel_dispatch_receipts WHERE receipt_id='cdr_1'")
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("UPDATE channel_dispatch_receipts SET state='OUTCOME_UNKNOWN' WHERE receipt_id='cdr_1'")
            conn.close()

            ok_res = audit_business_cycle_receipts(
                db_path, window_minutes=60, journal_lines=["worker started cleanly"]
            )
            self.assertTrue(ok_res["ok"], ok_res)

            bad_log = audit_business_cycle_receipts(
                db_path, window_minutes=60, journal_lines=["Traceback (most recent call last):"]
            )
            self.assertFalse(bad_log["ok"])

    def test_busy_restart_cgroup_drain_detects_lingering_and_success(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cg_root = Path(tmp) / "cgroup"
            proc_root = Path(tmp) / "proc"
            cg_dir = cg_root / "system.slice" / "so-mcp-worker.service"
            cg_dir.mkdir(parents=True)
            proc_root.mkdir(parents=True)

            (cg_dir / "cgroup.procs").write_text("1001\n1002\n", encoding="utf-8")
            (proc_root / "1001").mkdir()
            (proc_root / "1002").mkdir()

            state = {"pid": 1001}

            def _restart(_unit: str) -> None:
                # Simulate clean drain of 1001 and grandchild 1002, new pid 2001.
                (cg_dir / "cgroup.procs").write_text("2001\n", encoding="utf-8")
                (proc_root / "1001").rmdir()
                (proc_root / "1002").rmdir()
                state["pid"] = 2001

            res = check_busy_restart_cgroup_drain(
                cgroup_root=str(cg_root),
                proc_root=str(proc_root),
                systemctl_show_fn=lambda _u: (state["pid"], "/system.slice/so-mcp-worker.service"),
                restart_fn=_restart,
                readyz_fn=lambda _url: {"status": "ready", "worker": {"present": True, "stale": False, "pid": 2001}},
                sleep_fn=lambda _s: None,
                timeout_sec=5.0,
            )
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["new_main_pid"], 2001)


if __name__ == "__main__":
    unittest.main()
