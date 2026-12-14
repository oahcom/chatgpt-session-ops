"""Unit tests for tools/verify_so_mcp_rollout.py cgroup drain and receipt audit gates."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from src.session_ops.deployment_asgi import DeploymentASGI
from tools.verify_so_mcp_rollout import (
    EXIT_RECEIPT_AUDIT_FAILED,
    audit_business_cycle_receipts,
    check_busy_restart_cgroup_drain,
    main as rollout_main,
    run_probe_verification,
)

_RECEIPTS_DDL = """
CREATE TABLE channel_dispatch_receipts (
    receipt_id TEXT PRIMARY KEY, job_id TEXT NOT NULL, routing_policy TEXT NOT NULL DEFAULT 'gemini_only',
    state TEXT NOT NULL, conversation_id TEXT, archive_path TEXT, archive_sha256 TEXT,
    archive_size INTEGER, fallback_from_provider TEXT, created_at TEXT NOT NULL DEFAULT '2099-01-01T00:00:00Z'
);
"""


def _asgi_readyz(worker: dict[str, object]) -> dict[str, object]:
    app = DeploymentASGI(lambda *_a: None, issuer="https://i.test", audience="https://m.test/mcp",
                         readiness_snapshot=lambda: {"role": "gateway", "store": {"outbox": {}}, "worker": worker})
    body: list[bytes] = []

    async def _send(msg: dict[str, object]) -> None:
        if msg.get("type") == "http.response.body":
            body.append(msg.get("body", b""))  # type: ignore[arg-type]

    asyncio.run(app({"type": "http", "method": "GET", "path": "/readyz"}, lambda: None, _send))
    return json.loads(b"".join(body).decode("utf-8"))


class RolloutVerifierTestCase(unittest.TestCase):
    def test_busy_restart_cgroup_drain_success_and_failures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cg_root, proc_root = Path(tmp) / "cg", Path(tmp) / "proc"
            cg_dir = cg_root / "system.slice" / "so-mcp-worker.service"
            cg_dir.mkdir(parents=True)
            proc_root.mkdir(parents=True)
            kw = dict(cgroup_root=str(cg_root), proc_root=str(proc_root), sleep_fn=lambda _s: None)
            self.assertFalse(check_busy_restart_cgroup_drain(systemctl_show_fn=lambda _u: (1001, "/system.slice/so-mcp-worker.service"), restart_fn=lambda _u: None, readyz_fn=lambda _u: {"status": "ready"}, timeout_sec=1.0, **kw)["ok"])
            (cg_dir / "cgroup.procs").write_text("1001\n1002\n", encoding="utf-8")
            (proc_root / "1001").mkdir()
            (proc_root / "1002").mkdir()
            state = {"pid": 1001}

            def _restart(_u: str) -> None:
                (cg_dir / "cgroup.procs").write_text("2001\n", encoding="utf-8")
                (proc_root / "1001").rmdir()
                (proc_root / "1002").rmdir()
                state["pid"] = 2001

            ok_p = _asgi_readyz({"present": True, "stale": False, "pid": 2001})
            self.assertEqual(ok_p["events"]["worker"]["pid"], 2001)  # type: ignore[index]
            self.assertTrue(check_busy_restart_cgroup_drain(systemctl_show_fn=lambda _u: (state["pid"], "/system.slice/so-mcp-worker.service"), restart_fn=_restart, readyz_fn=lambda _u: ok_p, timeout_sec=5.0, **kw)["ok"])
            for label, bad_p in (
                ("stale", _asgi_readyz({"present": True, "stale": True, "pid": 2001})),
                ("pid", _asgi_readyz({"present": True, "stale": False, "pid": 9999})),
                ("missing", {"status": "ready", "events": {"enabled": True, "role": "gateway"}}),
            ):
                (cg_dir / "cgroup.procs").write_text("1001\n", encoding="utf-8")
                (proc_root / "1001").mkdir()
                (proc_root / "1002").mkdir()
                state["pid"] = 1001
                self.assertFalse(check_busy_restart_cgroup_drain(systemctl_show_fn=lambda _u: (state["pid"], "/system.slice/so-mcp-worker.service"), restart_fn=_restart, readyz_fn=lambda _u, p=bad_p: p, timeout_sec=1.0, **kw)["ok"], label)

    def test_audit_receipts_zero_traffic_channel_isolation_and_fatal_log(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db, arch = Path(tmp) / "w.sqlite3", Path(tmp) / "r.md"
            data = b"verified reply"
            arch.write_bytes(data)
            sha = hashlib.sha256(data).hexdigest()
            conn = sqlite3.connect(str(db))
            conn.executescript("CREATE TABLE chatgpt_jobs (job_id TEXT PRIMARY KEY, status TEXT NOT NULL, target_channel TEXT NOT NULL, created_at TEXT NOT NULL);" + _RECEIPTS_DDL)
            conn.execute("INSERT INTO chatgpt_jobs VALUES('cgj_cgpt','queued','chatgpt','2020-01-01T00:00:00Z')")
            conn.commit()
            # Zero-traffic window passes with default min=0 even with stale ChatGPT job, fails when min=1
            self.assertTrue(audit_business_cycle_receipts(db, journal_lines=["ok"])["ok"])
            self.assertFalse(audit_business_cycle_receipts(db, min_finalized_receipts=1, journal_lines=["ok"])["ok"])
            # FAILED receipt fails closed even at min=0
            conn.execute("INSERT INTO channel_dispatch_receipts(receipt_id,job_id,state) VALUES('cdr_f','cgj_cgpt','FAILED')")
            conn.commit()
            self.assertFalse(audit_business_cycle_receipts(db, journal_lines=["ok"])["ok"])
            # Valid FINALIZED receipt passes; fatal log fails
            conn.execute("DELETE FROM channel_dispatch_receipts")
            conn.execute("INSERT INTO channel_dispatch_receipts VALUES('cdr_1','cgj_1','gemini_first','FINALIZED','cid1',?,?,?,NULL,'2099-01-01T00:00:00Z')", (str(arch), sha, len(data)))
            conn.commit()
            self.assertTrue(audit_business_cycle_receipts(db, journal_lines=["ok"])["ok"])
            self.assertFalse(audit_business_cycle_receipts(db, journal_lines=["Traceback (most recent call last):"])["ok"])
            # Stale Gemini job fails closed
            conn.execute("INSERT INTO chatgpt_jobs VALUES('cgj_gem','running','gemini','2020-01-01T00:00:00Z')")
            conn.commit()
            self.assertFalse(audit_business_cycle_receipts(db, journal_lines=["ok"])["ok"])
            conn.close()

    @unittest.skipUnless(hasattr(os, "geteuid"), "POSIX euid required")
    def test_probe_euid_mismatch_umask_and_main_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "w.sqlite3"
            db.write_bytes(b"")
            old = os.umask(0o022)
            try:
                res = run_probe_verification(db, geteuid_fn=lambda: os.geteuid() + 1)
                applied = os.umask(old)
            finally:
                os.umask(old)
            self.assertEqual((res["ok"], res["error"], applied), (False, "euid_mismatch", 0o077))
            with mock.patch("os.geteuid", return_value=os.geteuid() + 1), mock.patch("tools.verify_so_mcp_rollout.check_busy_restart_cgroup_drain") as md:
                self.assertEqual(rollout_main(["--db", str(db), "--check-cgroup-restart", "--mode", "probe"]), EXIT_RECEIPT_AUDIT_FAILED)
                md.assert_not_called()

    def test_probe_capability_guard_and_success_failure_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db, arch = Path(tmp) / "w.sqlite3", Path(tmp) / "probe.md"
            conn = sqlite3.connect(str(db))
            conn.executescript(_RECEIPTS_DDL)
            conn.commit()
            uid_fn = lambda: os.lstat(db).st_uid
            unwired = SimpleNamespace(enqueue=mock.Mock(), get_job=mock.Mock())
            with mock.patch("src.session_ops.chatgpt_direct_client.ChatGPTDirectClient.from_env", return_value=unwired):
                res = run_probe_verification(db, geteuid_fn=uid_fn)
            self.assertEqual((res["ok"], res["error"]), (False, "gemini_runtime_not_enabled"))
            unwired.enqueue.assert_not_called()
            cap: dict[str, str] = {}

            def _enqueue(**kw: object) -> dict[str, str]:
                nonce = kw["arguments"]["prompt"].split("token ")[1].split(" ")[0]  # type: ignore[index]
                data = f"reply {nonce}".encode()
                arch.write_bytes(data)
                sha = hashlib.sha256(data).hexdigest()
                conn.execute("INSERT OR REPLACE INTO channel_dispatch_receipts(receipt_id,job_id,state,conversation_id,archive_path,archive_sha256,archive_size) VALUES('cdr_p','cgj_p','FINALIZED','cid_p',?,?,?)", (str(arch), sha, len(data)))
                conn.commit()
                cap["sha"] = sha
                return {"job_id": "cgj_p"}

            wired = SimpleNamespace(_gemini_config=SimpleNamespace(enabled=True), enqueue=_enqueue, get_job=lambda **_kw: {"status": "succeeded", "result": {"archive_path": str(arch), "archive_sha256": cap["sha"], "node_url": "http://127.0.0.1:3394"}})
            with mock.patch("src.session_ops.chatgpt_direct_client.ChatGPTDirectClient.from_env", return_value=wired):
                ok_res = run_probe_verification(db, geteuid_fn=uid_fn)
            self.assertTrue(ok_res["ok"], ok_res)
            self.assertEqual(ok_res["receipt_id"], "cdr_p")
            failed = SimpleNamespace(_gemini_router=object(), enqueue=lambda **_kw: {"job_id": "cgj_f"}, get_job=lambda **_kw: {"status": "failed", "error": "boom"})
            with mock.patch("src.session_ops.chatgpt_direct_client.ChatGPTDirectClient.from_env", return_value=failed):
                self.assertFalse(run_probe_verification(db, geteuid_fn=uid_fn)["ok"])
            conn.close()

    def test_main_split_cgroup_restart_mode_none(self) -> None:
        with mock.patch("tools.verify_so_mcp_rollout.check_busy_restart_cgroup_drain", return_value={"ok": True, "old_main_pid": 100, "new_main_pid": 200}) as md, mock.patch("tools.verify_so_mcp_rollout.run_probe_verification") as mp:
            self.assertEqual(rollout_main(["--check-cgroup-restart", "--mode", "none"]), 0)
        md.assert_called_once()
        mp.assert_not_called()


if __name__ == "__main__":
    unittest.main()
