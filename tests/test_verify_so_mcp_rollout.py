"""Tests for tools/verify_so_mcp_rollout.py."""

from __future__ import annotations

import asyncio, hashlib, json, os, sqlite3, unittest
from pathlib import Path
from tempfile import TemporaryDirectory as TD
from types import SimpleNamespace as NS
from typing import Any
from unittest import mock

from src.session_ops.deployment_asgi import DeploymentASGI
from tools import verify_so_mcp_rollout as mod
drain, probe = mod.check_busy_restart_cgroup_drain, mod.run_probe_verification

_R, _J = "channel_dispatch_receipts", "chatgpt_jobs"
_DDL = (
    f"CREATE TABLE {_R}(receipt_id TEXT PRIMARY KEY,job_id TEXT NOT NULL REFERENCES {_J}(job_id) ON DELETE RESTRICT,"
    "attempt_seq INTEGER NOT NULL DEFAULT 1 CHECK(attempt_seq>=1),tenant_id TEXT NOT NULL DEFAULT 't',principal_id TEXT NOT NULL DEFAULT 'p',"
    "operation TEXT NOT NULL DEFAULT 'session.create' CHECK(operation IN ('session.create','session.send')),"
    "requested_provider TEXT NOT NULL DEFAULT 'gemini' CHECK(requested_provider IN ('chatgpt','gemini','auto')),"
    "routing_policy TEXT NOT NULL DEFAULT 'gemini_only' CHECK(routing_policy IN ('chatgpt_only','gemini_only','gemini_first')),"
    "resolved_provider TEXT NOT NULL DEFAULT 'gemini' CHECK(resolved_provider IN ('chatgpt','gemini')),node_url TEXT,"
    "state TEXT NOT NULL CHECK(state IN ('PREPARED','POST_STARTED','SUBMITTED','FINALIZED','NOT_SUBMITTED','OUTCOME_UNKNOWN','FALLBACK_TRIGGERED')),"
    "pre_submit INTEGER,http_status INTEGER,error_code TEXT,conversation_id TEXT,bridge_chat_id TEXT,bridge_chat_url TEXT,"
    "archive_path TEXT,archive_sha256 TEXT,archive_size INTEGER,fallback_from_provider TEXT,latency_ms INTEGER,"
    "created_at TEXT NOT NULL DEFAULT '2099-01-01T00:00:00Z',updated_at TEXT NOT NULL DEFAULT '2099-01-01T00:00:00Z',UNIQUE(job_id,attempt_seq),"
    "CHECK(state!='FINALIZED' OR (conversation_id IS NOT NULL AND length(trim(conversation_id))>0 AND archive_path IS NOT NULL AND length(trim(archive_path))>0 AND archive_sha256 IS NOT NULL AND length(trim(archive_sha256))>0 AND archive_size IS NOT NULL AND archive_size>0)));"
)
_JOBS = f"CREATE TABLE {_J}(job_id TEXT PRIMARY KEY,status TEXT NOT NULL,target_channel TEXT NOT NULL DEFAULT 'chatgpt' CHECK(target_channel IN ('chatgpt','gemini','gemini_first')),created_at TEXT NOT NULL);"
_OLD_DDL = f"CREATE TABLE {_R}(receipt_id TEXT PRIMARY KEY,job_id TEXT,routing_policy TEXT,state TEXT,conversation_id TEXT,archive_path TEXT,archive_sha256 TEXT,archive_size INTEGER,fallback_from_provider TEXT,created_at TEXT);"
_SVC, _NEW, _OLD = "/system.slice/so-mcp-worker.service", "2099-01-01T00:00:00Z", "2020-01-01T00:00:00Z"
_FE = "src.session_ops.chatgpt_direct_client.ChatGPTDirectClient.from_env"
_INS = f"INSERT INTO {_R}"


def _rz(w: dict[str, Any]) -> dict[str, Any]:
    app = DeploymentASGI(lambda *_a: None, issuer="https://i.test", audience="https://m.test/mcp", readiness_snapshot=lambda: {"role": "gateway", "store": {"outbox": {}}, "worker": w})
    b: list[bytes] = []
    async def _send(m: dict[str, Any]) -> None:
        if m.get("type") == "http.response.body":
            b.append(m.get("body", b""))
    asyncio.run(app({"type": "http", "method": "GET", "path": "/readyz"}, lambda: None, _send))
    return json.loads(b"".join(b).decode())


def _aud(p: Path, **kw: Any) -> dict[str, Any]:
    kw.setdefault("journal_lines", ["ok"])
    return mod.audit_business_cycle_receipts(p, **kw)


class RolloutVerifierTestCase(unittest.TestCase):
    def test_busy_restart_cgroup_drain(self):
        with TD() as t:
            cg, pr = Path(t) / "cg", Path(t) / "proc"
            d = cg / "system.slice" / "so-mcp-worker.service"
            d.mkdir(parents=True)
            pr.mkdir(parents=True)
            kw: dict[str, Any] = dict(cgroup_root=str(cg), proc_root=str(pr), sleep_fn=lambda _s: None)
            self.assertFalse(drain(systemctl_show_fn=lambda _u: (1001, _SVC), restart_fn=lambda _u: None, readyz_fn=lambda _u: {"status": "ready"}, timeout_sec=1.0, **kw)["ok"])
            st = {"pid": 1001}
            def _rst(_u: str) -> None:
                (d / "cgroup.procs").write_text("2001\n")
                for p in ("1001", "1002"):
                    (pr / p).rmdir()
                st["pid"] = 2001
            def _arm(procs: str) -> None:
                (d / "cgroup.procs").write_text(procs)
                for p in ("1001", "1002"):
                    (pr / p).mkdir()
                st["pid"] = 1001
            kw.update(systemctl_show_fn=lambda _u: (st["pid"], _SVC), restart_fn=_rst)
            ok_p = _rz({"present": True, "stale": False, "pid": 2001})
            self.assertEqual(ok_p["events"]["worker"]["pid"], 2001)
            _arm("1001\n1002\n")
            self.assertTrue(drain(readyz_fn=lambda _u: ok_p, timeout_sec=5.0, **kw)["ok"])
            for lbl, bp in (("stale", _rz({"present": True, "stale": True, "pid": 2001})), ("pid", _rz({"present": True, "stale": False, "pid": 9999})), ("missing", {"status": "ready", "events": {"enabled": True}})):
                _arm("1001\n")
                self.assertFalse(drain(readyz_fn=lambda _u, p=bp: p, timeout_sec=1.0, **kw)["ok"], lbl)

    def test_audit_and_isolation(self):
        with TD() as t:
            db, arch = Path(t) / "w.sqlite3", Path(t) / "r.md"
            arch.write_bytes(b"ok")
            sha = hashlib.sha256(b"ok").hexdigest()
            c = sqlite3.connect(str(db))
            c.executescript(_JOBS + _DDL)
            c.execute(f"INSERT INTO {_J} VALUES('j0','queued','chatgpt',?)", (_OLD,))
            c.commit()
            self.assertTrue(_aud(db)["ok"])
            self.assertFalse(_aud(db, min_finalized_receipts=1)["ok"])
            with self.assertRaises(sqlite3.IntegrityError):
                c.execute(f"{_INS}(receipt_id,job_id,state) VALUES('x','j0','FAILED')")
            for rid, st, ts in (("u", "OUTCOME_UNKNOWN", _NEW), ("n", "NOT_SUBMITTED", _NEW), ("p", "POST_STARTED", _OLD)):
                c.execute(f"DELETE FROM {_R}")
                c.execute(f"{_INS}(receipt_id,job_id,state,created_at) VALUES(?,'j0',?,?)", (rid, st, ts))
                c.commit()
                self.assertFalse(_aud(db)["ok"], st)
            c.execute(f"DELETE FROM {_R}")
            c.execute(f"{_INS}(receipt_id,job_id,routing_policy,state,conversation_id,archive_path,archive_sha256,archive_size) VALUES('r1','j1','gemini_first','FINALIZED','c1',?,?,2)", (str(arch), sha))
            c.commit()
            self.assertTrue(_aud(db)["ok"])
            self.assertFalse(_aud(db, journal_lines=["Traceback (most recent call last):"])["ok"])
            c.execute(f"INSERT INTO {_J} VALUES('jg','running','gemini',?)", (_OLD,))
            c.commit()
            self.assertFalse(_aud(db)["ok"])
            c.close()

    def test_legacy_ws_rejected(self):
        with TD() as t:
            db, arch = Path(t) / "old.sqlite3", Path(t) / "r.md"
            arch.write_bytes(b"ok")
            sha = hashlib.sha256(b"ok").hexdigest()
            with sqlite3.connect(str(db)) as c:
                c.executescript(_OLD_DDL)
                c.execute(f"{_INS} VALUES('r_ws','j1','gemini_only','FINALIZED','   ',?,?,2,NULL,?)", (str(arch), sha, _NEW))
            r = _aud(db)
            self.assertFalse(r["ok"])
            self.assertTrue(any("incomplete FINALIZED r_ws" in i for i in r["issues"]), r)

    def test_missing_channel_jobs(self):
        with TD() as t:
            for name, ddl, key in (("a.sqlite3", f"CREATE TABLE {_J}(job_id TEXT PRIMARY KEY,status TEXT NOT NULL,created_at TEXT NOT NULL);INSERT INTO {_J} VALUES('o','queued','{_OLD}');" + _DDL, "target_channel"), ("b.sqlite3", _DDL, _J)):
                p = Path(t) / name
                with sqlite3.connect(str(p)) as cn:
                    cn.executescript(ddl)
                r = _aud(p)
                self.assertTrue(r["ok"] and any(key in n for n in r["notes"]), r)

    @unittest.skipUnless(hasattr(os, "geteuid"), "POSIX euid required")
    def test_probe_euid_umask_guard(self):
        with TD() as t:
            db = Path(t) / "w.sqlite3"
            db.write_bytes(b"")
            old = os.umask(0o022)
            try:
                res = probe(db, geteuid_fn=lambda: os.geteuid() + 1)
                ap = os.umask(old)
            finally:
                os.umask(old)
            self.assertEqual((res["ok"], res["error"], ap), (False, "euid_mismatch", 0o077))
            with mock.patch("os.geteuid", return_value=os.geteuid() + 1), mock.patch.object(mod, "check_busy_restart_cgroup_drain") as md:
                self.assertEqual(mod.main(["--db", str(db), "--check-cgroup-restart", "--mode", "probe"]), mod.EXIT_RECEIPT_AUDIT_FAILED)
                md.assert_not_called()

    def test_probe_cap_paths(self):
        with TD() as t:
            db, arch = Path(t) / "w.sqlite3", Path(t) / "p.md"
            c = sqlite3.connect(str(db))
            c.executescript(_DDL)
            c.commit()
            uf = lambda: os.lstat(db).st_uid
            def _run(cli: Any) -> dict[str, Any]:
                cli.stop = mock.Mock()
                with mock.patch(_FE, return_value=cli):
                    out = probe(db, geteuid_fn=uf)
                cli.stop.assert_called_once()
                return out
            unw = NS(enqueue=mock.Mock(), get_job=mock.Mock())
            res = _run(unw)
            self.assertEqual((res["ok"], res["error"]), (False, "gemini_runtime_not_enabled"))
            unw.enqueue.assert_not_called()
            cap: dict[str, str] = {}
            def _enq(**kw: Any) -> dict[str, str]:
                nonce = kw["arguments"]["prompt"].split("token ")[1].split(" ")[0]
                data = f"reply {nonce}".encode()
                arch.write_bytes(data)
                sha = hashlib.sha256(data).hexdigest()
                c.execute(f"INSERT OR REPLACE INTO {_R}(receipt_id,job_id,state,conversation_id,archive_path,archive_sha256,archive_size) VALUES('cdr_p','cgj_p','FINALIZED','cid_p',?,?,?)", (str(arch), sha, len(data)))
                c.commit()
                cap["sha"] = sha
                return {"job_id": "cgj_p"}
            ok = _run(NS(_gemini_config=NS(enabled=True), enqueue=_enq, get_job=lambda **_kw: {"status": "succeeded", "result": {"archive_path": str(arch), "archive_sha256": cap["sha"], "node_url": "http://127.0.0.1:3394"}}))
            self.assertTrue(ok["ok"] and ok["receipt_id"] == "cdr_p", ok)
            self.assertFalse(_run(NS(_gemini_router=object(), enqueue=lambda **_kw: {"job_id": "cgj_f"}, get_job=lambda **_kw: {"status": "failed", "error": "boom"}))["ok"])
            c.close()

    def test_main_mode_none(self):
        with mock.patch.object(mod, "check_busy_restart_cgroup_drain", return_value={"ok": True, "old_main_pid": 100, "new_main_pid": 200}) as md, mock.patch.object(mod, "run_probe_verification") as mp:
            self.assertEqual(mod.main(["--check-cgroup-restart", "--mode", "none"]), 0)
        md.assert_called_once()
        mp.assert_not_called()
