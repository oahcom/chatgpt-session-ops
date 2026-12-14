"""Unit tests for tools/verify_so_mcp_rollout.py cgroup drain and receipt audit gates."""

from __future__ import annotations

import hashlib
import sqlite3
import tempfile
import unittest
from pathlib import Path

from tools.verify_so_mcp_rollout import (
    audit_business_cycle_receipts,
    check_busy_restart_cgroup_drain,
)


class RolloutVerifierTestCase(unittest.TestCase):
    def test_busy_restart_cgroup_drain_success_and_missing_pre_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cg_root = Path(tmp) / "cgroup"
            proc_root = Path(tmp) / "proc"
            cg_dir = cg_root / "system.slice" / "so-mcp-worker.service"
            cg_dir.mkdir(parents=True)
            proc_root.mkdir(parents=True)

            missing = check_busy_restart_cgroup_drain(
                cgroup_root=str(cg_root),
                proc_root=str(proc_root),
                systemctl_show_fn=lambda _u: (1001, "/system.slice/so-mcp-worker.service"),
                restart_fn=lambda _u: None,
                readyz_fn=lambda _url: {"status": "ready"},
                sleep_fn=lambda _s: None,
                timeout_sec=2.0,
            )
            self.assertFalse(missing["ok"])

            (cg_dir / "cgroup.procs").write_text("1001\n1002\n", encoding="utf-8")
            (proc_root / "1001").mkdir()
            (proc_root / "1002").mkdir()
            state = {"pid": 1001}

            def _restart(_unit: str) -> None:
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

    def test_audit_business_cycle_receipts_and_fatal_log(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "work-items.sqlite3"
            arch_path = Path(tmp) / "reply.md"
            arch_bytes = b"verified reply"
            arch_path.write_bytes(arch_bytes)
            arch_sha = hashlib.sha256(arch_bytes).hexdigest()
            conn = sqlite3.connect(str(db_path))
            conn.executescript("""
                CREATE TABLE chatgpt_jobs (job_id TEXT PRIMARY KEY, status TEXT NOT NULL, created_at TEXT NOT NULL);
                CREATE TABLE channel_dispatch_receipts (
                    receipt_id TEXT PRIMARY KEY, job_id TEXT NOT NULL, routing_policy TEXT NOT NULL,
                    state TEXT NOT NULL, conversation_id TEXT, archive_path TEXT, archive_sha256 TEXT,
                    archive_size INTEGER, fallback_from_provider TEXT, created_at TEXT NOT NULL
                );
            """)
            now = "2099-01-01T00:00:00Z"
            conn.execute("INSERT INTO chatgpt_jobs VALUES('cgj_1','succeeded',?)", (now,))
            conn.execute(
                "INSERT INTO channel_dispatch_receipts VALUES('cdr_1','cgj_1','gemini_first','FINALIZED','cid1',?,?,?,NULL,?)",
                (str(arch_path), arch_sha, len(arch_bytes), now),
            )
            conn.commit()
            conn.close()
            self.assertTrue(audit_business_cycle_receipts(db_path, journal_lines=["ok"])["ok"])
            self.assertFalse(audit_business_cycle_receipts(db_path, journal_lines=["Traceback (most recent call last):"])["ok"])


if __name__ == "__main__":
    unittest.main()
