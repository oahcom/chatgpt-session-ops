"""Unit tests for tools/verify_so_mcp_rollout.py cgroup drain and receipt audit gates."""

from __future__ import annotations

import hashlib
import asyncio
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from src.session_ops.deployment_asgi import DeploymentASGI
from tools.verify_so_mcp_rollout import (
    EXIT_RECEIPT_AUDIT_FAILED,
    audit_business_cycle_receipts,
    check_busy_restart_cgroup_drain,
    main as rollout_main,
    run_probe_verification,
)


def _asgi_readyz(worker: dict[str, object]) -> dict[str, object]:
    app = DeploymentASGI(
        lambda *_a: None,
        issuer="https://i.test",
        audience="https://m.test/mcp",
        readiness_snapshot=lambda: {"role": "gateway", "store": {"outbox": {}}, "worker": worker},
    )
    body: list[bytes] = []
    async def _send(msg: dict[str, object]) -> None:
        if msg.get("type") == "http.response.body":
            body.append(msg.get("body", b""))  # type: ignore[arg-type]
    asyncio.run(app({"type": "http", "method": "GET", "path": "/readyz"}, lambda: None, _send))
    return json.loads(b"".join(body).decode("utf-8"))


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

            ready_payload = _asgi_readyz({"present": True, "stale": False, "pid": 2001})
            self.assertNotIn("worker", ready_payload)
            self.assertEqual(ready_payload["events"]["worker"]["pid"], 2001)  # type: ignore[index]
            res = check_busy_restart_cgroup_drain(
                cgroup_root=str(cg_root),
                proc_root=str(proc_root),
                systemctl_show_fn=lambda _u: (state["pid"], "/system.slice/so-mcp-worker.service"),
                restart_fn=_restart,
                readyz_fn=lambda _url: ready_payload,
                sleep_fn=lambda _s: None,
                timeout_sec=5.0,
            )
            self.assertTrue(res["ok"], res)

            for label, bad_payload in (
                ("stale_worker", _asgi_readyz({"present": True, "stale": True, "pid": 2001})),
                ("wrong_pid", _asgi_readyz({"present": True, "stale": False, "pid": 9999})),
                ("missing_events_worker", {"status": "ready", "events": {"enabled": True, "role": "gateway"}}),
            ):
                (cg_dir / "cgroup.procs").write_text("1001\n", encoding="utf-8")
                (proc_root / "1001").mkdir(); (proc_root / "1002").mkdir()
                state["pid"] = 1001
                bad_res = check_busy_restart_cgroup_drain(
                    cgroup_root=str(cg_root),
                    proc_root=str(proc_root),
                    systemctl_show_fn=lambda _u: (state["pid"], "/system.slice/so-mcp-worker.service"),
                    restart_fn=_restart,
                    readyz_fn=lambda _url, p=bad_payload: p,
                    sleep_fn=lambda _s: None,
                    timeout_sec=1.0,
                )
                self.assertFalse(bad_res["ok"], label)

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

    @unittest.skipUnless(hasattr(os, "geteuid"), "POSIX euid required")
    def test_probe_fails_closed_on_euid_mismatch_and_sets_umask(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "work-items.sqlite3"
            db_path.write_bytes(b"")
            old_umask = os.umask(0o022)
            try:
                res = run_probe_verification(db_path, geteuid_fn=lambda: os.geteuid() + 1)
                applied = os.umask(old_umask)
            finally:
                os.umask(old_umask)
            self.assertFalse(res["ok"])
            self.assertEqual(res["error"], "euid_mismatch")
            self.assertEqual(res["expected_uid"], os.geteuid())
            self.assertEqual(applied, 0o077)

    @unittest.skipUnless(hasattr(os, "geteuid"), "POSIX euid required")
    def test_main_rejects_combined_root_cgroup_and_probe_before_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "work-items.sqlite3"
            db_path.write_bytes(b"")
            with mock.patch("os.geteuid", return_value=os.geteuid() + 1), mock.patch(
                "tools.verify_so_mcp_rollout.check_busy_restart_cgroup_drain"
            ) as mock_drain:
                rc = rollout_main(["--db", str(db_path), "--check-cgroup-restart", "--mode", "probe"])
            self.assertEqual(rc, EXIT_RECEIPT_AUDIT_FAILED)
            mock_drain.assert_not_called()

    def test_main_split_cgroup_restart_mode_none(self) -> None:
        with mock.patch(
            "tools.verify_so_mcp_rollout.check_busy_restart_cgroup_drain",
            return_value={"ok": True, "old_main_pid": 100, "new_main_pid": 200},
        ) as mock_drain, mock.patch("tools.verify_so_mcp_rollout.run_probe_verification") as mock_probe:
            rc = rollout_main(["--check-cgroup-restart", "--mode", "none"])
        self.assertEqual(rc, 0)
        mock_drain.assert_called_once()
        mock_probe.assert_not_called()


if __name__ == "__main__":
    unittest.main()
