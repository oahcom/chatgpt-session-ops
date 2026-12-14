"""Unit tests for tools/verify_so_mcp_rollout.py cgroup drain and receipt audit gates."""

from __future__ import annotations

import asyncio, hashlib, json, os, sqlite3, tempfile, unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from src.session_ops.deployment_asgi import DeploymentASGI
from tools.verify_so_mcp_rollout import (
    EXIT_RECEIPT_AUDIT_FAILED,
    audit_business_cycle_receipts as audit_receipts,
    check_busy_restart_cgroup_drain as check_drain,
    main as rollout_main,
    run_probe_verification as run_probe,
)

_DDL = (
    "CREATE TABLE channel_dispatch_receipts ("
    "receipt_id TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES chatgpt_jobs(job_id) ON DELETE RESTRICT, "
    "attempt_seq INTEGER NOT NULL DEFAULT 1 CHECK(attempt_seq>=1), tenant_id TEXT NOT NULL DEFAULT 't', "
    "principal_id TEXT NOT NULL DEFAULT 'p', operation TEXT NOT NULL DEFAULT 'session.create' CHECK(operation IN ('session.create','session.send')), "
    "requested_provider TEXT NOT NULL DEFAULT 'gemini', routing_policy TEXT NOT NULL DEFAULT 'gemini_only' CHECK(routing_policy IN ('chatgpt_only','gemini_only','gemini_first')), "
    "resolved_provider TEXT NOT NULL DEFAULT 'gemini' CHECK(resolved_provider IN ('chatgpt','gemini')), node_url TEXT, "
    "state TEXT NOT NULL CHECK(state IN ('PREPARED','POST_STARTED','SUBMITTED','FINALIZED','NOT_SUBMITTED','OUTCOME_UNKNOWN','FALLBACK_TRIGGERED')), "
    "pre_submit INTEGER, http_status INTEGER, error_code TEXT, conversation_id TEXT, bridge_chat_id TEXT, bridge_chat_url TEXT, "
    "archive_path TEXT, archive_sha256 TEXT, archive_size INTEGER, fallback_from_provider TEXT, latency_ms INTEGER, "
    "created_at TEXT NOT NULL DEFAULT '2099-01-01T00:00:00Z', updated_at TEXT NOT NULL DEFAULT '2099-01-01T00:00:00Z', "
    "UNIQUE(job_id, attempt_seq), CHECK (state!='FINALIZED' OR (conversation_id IS NOT NULL AND archive_path IS NOT NULL AND archive_sha256 IS NOT NULL AND archive_size IS NOT NULL AND archive_size>0)));"
)
_JOBS = "CREATE TABLE chatgpt_jobs (job_id TEXT PRIMARY KEY, status TEXT NOT NULL, target_channel TEXT NOT NULL, created_at TEXT NOT NULL);"


def _readyz(worker: dict[str, object]) -> dict[str, object]:
    app = DeploymentASGI(lambda *_a: None, issuer="https://i.test", audience="https://m.test/mcp", readiness_snapshot=lambda: {"role": "gateway", "store": {"outbox": {}}, "worker": worker})
    body: list[bytes] = []

    async def _send(msg: dict[str, object]) -> None:
        if msg.get("type") == "http.response.body":
            body.append(msg.get("body", b""))  # type: ignore[arg-type]

    asyncio.run(app({"type": "http", "method": "GET", "path": "/readyz"}, lambda: None, _send))
    return json.loads(b"".join(body).decode("utf-8"))


class RolloutVerifierTestCase(unittest.TestCase):
    def test_busy_restart_cgroup_drain(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cg, pr = Path(tmp) / "cg", Path(tmp) / "proc"
            d = cg / "system.slice" / "so-mcp-worker.service"
            d.mkdir(parents=True)
            pr.mkdir(parents=True)
            kw = dict(cgroup_root=str(cg), proc_root=str(pr), sleep_fn=lambda _s: None)
            self.assertFalse(check_drain(systemctl_show_fn=lambda _u: (1001, "/system.slice/so-mcp-worker.service"), restart_fn=lambda _u: None, readyz_fn=lambda _u: {"status": "ready"}, timeout_sec=1.0, **kw)["ok"])
            st = {"pid": 1001}

            def _rst(_u: str) -> None:
                (d / "cgroup.procs").write_text("2001\n", encoding="utf-8")
                (pr / "1001").rmdir()
                (pr / "1002").rmdir()
                st["pid"] = 2001

            show = lambda _u: (st["pid"], "/system.slice/so-mcp-worker.service")
            ok_p = _readyz({"present": True, "stale": False, "pid": 2001})
            self.assertEqual(ok_p["events"]["worker"]["pid"], 2001)  # type: ignore[index]
            (d / "cgroup.procs").write_text("1001\n1002\n", encoding="utf-8")
            (pr / "1001").mkdir()
            (pr / "1002").mkdir()
            self.assertTrue(check_drain(systemctl_show_fn=show, restart_fn=_rst, readyz_fn=lambda _u: ok_p, timeout_sec=5.0, **kw)["ok"])
            for lbl, bp in (("stale", _readyz({"present": True, "stale": True, "pid": 2001})), ("pid", _readyz({"present": True, "stale": False, "pid": 9999})), ("missing", {"status": "ready", "events": {"enabled": True}})):
                (d / "cgroup.procs").write_text("1001\n", encoding="utf-8")
                (pr / "1001").mkdir()
                (pr / "1002").mkdir()
                st["pid"] = 1001
                self.assertFalse(check_drain(systemctl_show_fn=show, restart_fn=_rst, readyz_fn=lambda _u, p=bp: p, timeout_sec=1.0, **kw)["ok"], lbl)

    def test_audit_receipts_real_ddl_and_channel_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db, arch = Path(tmp) / "w.sqlite3", Path(tmp) / "r.md"
            data = b"verified reply"
            arch.write_bytes(data)
            sha = hashlib.sha256(data).hexdigest()
            c = sqlite3.connect(str(db))
            c.executescript(_JOBS + _DDL)
            c.execute("INSERT INTO chatgpt_jobs VALUES('cgj_c','queued','chatgpt','2020-01-01T00:00:00Z')")
            c.commit()
            self.assertTrue(audit_receipts(db, journal_lines=["ok"])["ok"])
            self.assertFalse(audit_receipts(db, min_finalized_receipts=1, journal_lines=["ok"])["ok"])
            with self.assertRaises(sqlite3.IntegrityError):
                c.execute("INSERT INTO channel_dispatch_receipts(receipt_id,job_id,state) VALUES('x','cgj_c','FAILED')")
            for rid, st, ts in (("u", "OUTCOME_UNKNOWN", "2099-01-01T00:00:00Z"), ("n", "NOT_SUBMITTED", "2099-01-01T00:00:00Z"), ("p", "POST_STARTED", "2020-01-01T00:00:00Z")):
                c.execute("DELETE FROM channel_dispatch_receipts")
                c.execute("INSERT INTO channel_dispatch_receipts(receipt_id,job_id,state,created_at) VALUES(?,'cgj_c',?,?)", (rid, st, ts))
                c.commit()
                self.assertFalse(audit_receipts(db, journal_lines=["ok"])["ok"], st)
            c.execute("DELETE FROM channel_dispatch_receipts")
            c.execute("INSERT INTO channel_dispatch_receipts(receipt_id,job_id,routing_policy,state,conversation_id,archive_path,archive_sha256,archive_size) VALUES('r1','cgj_1','gemini_first','FINALIZED','c1',?,?,?)", (str(arch), sha, len(data)))
            c.commit()
            self.assertTrue(audit_receipts(db, journal_lines=["ok"])["ok"])
            self.assertFalse(audit_receipts(db, journal_lines=["Traceback (most recent call last):"])["ok"])
            c.execute("INSERT INTO chatgpt_jobs VALUES('cgj_g','running','gemini','2020-01-01T00:00:00Z')")
            c.commit()
            self.assertFalse(audit_receipts(db, journal_lines=["ok"])["ok"])
            c.close()

    def test_audit_missing_target_channel_and_jobs_table(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for name, ddl, key in (
                ("a.sqlite3", "CREATE TABLE chatgpt_jobs (job_id TEXT PRIMARY KEY, status TEXT NOT NULL, created_at TEXT NOT NULL);INSERT INTO chatgpt_jobs VALUES('o','queued','2020-01-01T00:00:00Z');" + _DDL, "target_channel"),
                ("b.sqlite3", _DDL, "chatgpt_jobs"),
            ):
                p = Path(tmp) / name
                with sqlite3.connect(str(p)) as cn:
                    cn.executescript(ddl)
                r = audit_receipts(p, journal_lines=["ok"])
                self.assertTrue(r["ok"] and any(key in n for n in r["notes"]), r)

    @unittest.skipUnless(hasattr(os, "geteuid"), "POSIX euid required")
    def test_probe_euid_umask_and_main_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "w.sqlite3"
            db.write_bytes(b"")
            old = os.umask(0o022)
            try:
                res = run_probe(db, geteuid_fn=lambda: os.geteuid() + 1)
                applied = os.umask(old)
            finally:
                os.umask(old)
            self.assertEqual((res["ok"], res["error"], applied), (False, "euid_mismatch", 0o077))
            with mock.patch("os.geteuid", return_value=os.geteuid() + 1), mock.patch("tools.verify_so_mcp_rollout.check_busy_restart_cgroup_drain") as md:
                self.assertEqual(rollout_main(["--db", str(db), "--check-cgroup-restart", "--mode", "probe"]), EXIT_RECEIPT_AUDIT_FAILED)
                md.assert_not_called()

    def test_probe_capability_and_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db, arch = Path(tmp) / "w.sqlite3", Path(tmp) / "p.md"
            c = sqlite3.connect(str(db))
            c.executescript(_DDL)
            c.commit()
            uid_fn = lambda: os.lstat(db).st_uid
            unw = SimpleNamespace(enqueue=mock.Mock(), get_job=mock.Mock())
            with mock.patch("src.session_ops.chatgpt_direct_client.ChatGPTDirectClient.from_env", return_value=unw):
                res = run_probe(db, geteuid_fn=uid_fn)
            self.assertEqual((res["ok"], res["error"]), (False, "gemini_runtime_not_enabled"))
            unw.enqueue.assert_not_called()
            cap: dict[str, str] = {}

            def _enq(**kw: object) -> dict[str, str]:
                nonce = kw["arguments"]["prompt"].split("token ")[1].split(" ")[0]  # type: ignore[index]
                data = f"reply {nonce}".encode()
                arch.write_bytes(data)
                sha = hashlib.sha256(data).hexdigest()
                c.execute("INSERT OR REPLACE INTO channel_dispatch_receipts(receipt_id,job_id,state,conversation_id,archive_path,archive_sha256,archive_size) VALUES('cdr_p','cgj_p','FINALIZED','cid_p',?,?,?)", (str(arch), sha, len(data)))
                c.commit()
                cap["sha"] = sha
                return {"job_id": "cgj_p"}

            wired = SimpleNamespace(_gemini_config=SimpleNamespace(enabled=True), enqueue=_enq, get_job=lambda **_kw: {"status": "succeeded", "result": {"archive_path": str(arch), "archive_sha256": cap["sha"], "node_url": "http://127.0.0.1:3394"}})
            with mock.patch("src.session_ops.chatgpt_direct_client.ChatGPTDirectClient.from_env", return_value=wired):
                ok = run_probe(db, geteuid_fn=uid_fn)
            self.assertTrue(ok["ok"] and ok["receipt_id"] == "cdr_p", ok)
            fail = SimpleNamespace(_gemini_router=object(), enqueue=lambda **_kw: {"job_id": "cgj_f"}, get_job=lambda **_kw: {"status": "failed", "error": "boom"})
            with mock.patch("src.session_ops.chatgpt_direct_client.ChatGPTDirectClient.from_env", return_value=fail):
                self.assertFalse(run_probe(db, geteuid_fn=uid_fn)["ok"])
            c.close()

    def test_main_split_mode_none(self) -> None:
        with mock.patch("tools.verify_so_mcp_rollout.check_busy_restart_cgroup_drain", return_value={"ok": True, "old_main_pid": 100, "new_main_pid": 200}) as md, mock.patch("tools.verify_so_mcp_rollout.run_probe_verification") as mp:
            self.assertEqual(rollout_main(["--check-cgroup-restart", "--mode", "none"]), 0)
        md.assert_called_once()
        mp.assert_not_called()


if __name__ == "__main__":
    unittest.main()
