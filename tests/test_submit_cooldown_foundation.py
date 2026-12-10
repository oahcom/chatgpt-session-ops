"""Submit-only 429 cooldown schema, persistence, and CLI callback contracts."""
from pathlib import Path
import sqlite3, tempfile, time, unittest
from unittest import mock
from scripts import chatgpt_send as sender
from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient
from tests.test_chatgpt_direct_client import make_client
from tests.test_chatgpt_requirements_failure import RequirementsFailureAPI


TBL_S = "chatgpt_submit_account_cooldowns"
TBL_H = "chatgpt_account_cooldowns"

class TestSubmitCooldownFoundation(unittest.TestCase):
    def test_submit_schema_and_harvest_isolation(self):
        with tempfile.TemporaryDirectory() as d:
            c = make_client(Path(d) / "s")
            try:
                with c._connect() as conn:
                    tbl = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                self.assertTrue({TBL_S, TBL_H} <= tbl)
                dl = time.time() + 90.0
                self.assertTrue(c._record_submit_rate_limit("acct1", dl))
                self.assertGreaterEqual(c._get_submit_cooldown_until("acct1"), dl - 1.0)
                self.assertEqual(c._get_harvest_cooldown_until("acct1"), 0.0)
                newer = dl + 60.0
                with c._harvest_rate_limit_lock:
                    c._submit_account_cooldowns["acct1"] = newer
                self.assertGreaterEqual(c._get_submit_cooldown_until("acct1"), newer - 1.0)
                with c._connect() as conn:
                    self.assertTrue(conn.execute(f"SELECT cooldown_until FROM {TBL_S} WHERE account='acct1'").fetchone()[0])
                    self.assertIsNone(conn.execute(f"SELECT cooldown_until FROM {TBL_H} WHERE account='acct1'").fetchone())
            finally:
                c.stop()

    def test_submit_sqlite_failure_isolated_fail_closed(self):
        with tempfile.TemporaryDirectory() as d:
            c = make_client(Path(d) / "f")
            try:
                with c._connect() as conn:
                    conn.execute(f"DROP TABLE {TBL_S}")
                dl = time.time() + 90.0
                self.assertFalse(c._record_submit_rate_limit("acct1", dl))
                self.assertGreaterEqual(c._get_submit_cooldown_until("acct1"), dl - 1.0)
                self.assertGreater(c._get_submit_cooldown_until("acct2"), time.time())
                self.assertEqual(c._get_harvest_cooldown_until("acct1"), 0.0)
                with c._connect() as conn:
                    self.assertIsNone(conn.execute(f"SELECT 1 FROM {TBL_H} WHERE account='acct1'").fetchone())
            finally:
                c.stop()

    def test_submit_monotonic_persist_after_outage(self):
        with tempfile.TemporaryDirectory() as d:
            c = make_client(Path(d) / "m")
            newer, older = time.time() + 240.0, time.time() + 90.0
            try:
                orig = c._connect
                c._connect = lambda: (_ for _ in ()).throw(OSError("db down"))
                self.assertFalse(c._record_submit_rate_limit("acct1", newer))
                c._connect = orig
                self.assertTrue(c._record_submit_rate_limit("acct1", older))
                kw = dict(repository_root=c.repository_root, accounts_dir=c.accounts_dir, runtime_dir=c.runtime_dir)
                db = c.database_path
            finally:
                c.stop()
            r = ChatGPTDirectClient(db, **kw)
            try:
                self.assertGreaterEqual(r._get_submit_cooldown_until("acct1"), newer - 1.0)
            finally:
                r.stop()

    def test_harvest_persist_failure_quarantines(self):
        with tempfile.TemporaryDirectory() as d:
            c, q = make_client(Path(d) / "h"), []
            try:
                c._jitter_fn = lambda lo, hi: lo
                c._persist_account_cooldown = lambda *a, **kw: None
                c._quarantine_account = lambda acct, reason, **kw: q.append((acct, reason))
                _u, secs = c._record_harvest_rate_limit("acct1")
                self.assertGreaterEqual(secs, 60.0)
                self.assertEqual(q[0][0], "acct1")
                self.assertIn("persistence failed", q[0][1])
            finally:
                c.stop()

    def test_work_item_429_callback_persists_submit(self):
        for stage, sub in (("requirements", False), ("conversation", True)):
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as d:
                c = make_client(Path(d) / stage)
                api = RequirementsFailureAPI(429, "rate limited", retry_after=75)
                st_map, att = {"failures": {}, "unavailable": {}}, []
                def fsend(*a, **kw):
                    api.last_failure_stage, api.last_failure_submitted = stage, sub
                    return 429, None, None
                try:
                    with mock.patch.object(sender, "ChatGPTAPI", return_value=api), \
                            mock.patch.object(sender, "send_prompt", side_effect=fsend), \
                            mock.patch.object(sender, "mutate_rotation", side_effect=lambda fn: (fn(st_map), st_map)[1]):
                        res = sender._attempt_create(
                            st_map, "acct1", "p.md", att,
                            work_item_context={"on_rate_limited": lambda a, s: c._record_submit_rate_limit(a, time.time() + s)},
                        )
                    self.assertEqual(res, (429, None))
                    self.assertTrue(att[0]["cooldown_persisted"])
                    self.assertEqual(st_map["unavailable"], {})
                    self.assertGreater(c._get_submit_cooldown_until("acct1"), time.time())
                    self.assertLessEqual(c._get_harvest_cooldown_until("acct1"), 0)
                finally:
                    c.stop()

    def test_cli_429_helper_and_explicit_dual_write(self):
        with tempfile.TemporaryDirectory() as d:
            db, pf = Path(d) / "cli.sqlite3", Path(d) / "p.md"
            pf.write_text("hi", encoding="utf-8")
            class Store:
                def _connect(self): return sqlite3.connect(db)
            self.assertTrue(sender._persist_cli_submit_cooldown(Store(), "acct1", 75))
            self.assertTrue(sender._persist_cli_submit_cooldown(db, "acct2", 75))
            self.assertFalse(sender._persist_cli_submit_cooldown(None, "acct1", 75))
            self.assertFalse(sender._persist_cli_submit_cooldown(":memory:", "", 75))
            self.assertFalse(sender._persist_cli_submit_cooldown(Path(d) / "x.sqlite3", "acct1", "bad"))
            st_map = {"failures": {}, "unavailable": {}}
            with mock.patch.dict("os.environ", {"SO_MCP_DB": str(db)}), \
                    mock.patch.object(sender.sys, "argv", ["chatgpt_send.py", "--account", "acct3", "--new", str(pf)]), \
                    mock.patch.object(sender, "ChatGPTAPI", return_value=RequirementsFailureAPI(429, "rl")), \
                    mock.patch.object(sender, "send_prompt", return_value=(429, None, None)), \
                    mock.patch.object(sender, "mutate_rotation", side_effect=lambda fn: (fn(st_map), st_map)[1]):
                self.assertEqual(sender.main(), 1)
            self.assertIn("acct3", st_map["unavailable"])
            with sqlite3.connect(db) as conn:
                for a in ("acct1", "acct2", "acct3"):
                    self.assertTrue(conn.execute(f"SELECT cooldown_until FROM {TBL_S} WHERE account=?", (a,)).fetchone()[0])

    def test_callback_failure_fallback_and_lock_timeout(self):
        for mode, sub in (("returns_false", False), ("raises", True), ("lock_timeout", False)):
            with self.subTest(mode=mode):
                api = RequirementsFailureAPI(429, "rate limited", retry_after=75)
                st_map, att = {"failures": {}, "unavailable": {}}, []
                def fsend(*a, **kw):
                    api.last_failure_stage, api.last_failure_submitted = ("conversation" if sub else "requirements"), sub
                    return 429, None, None
                def fmut(fn):
                    return {"failures": {}, "unavailable": {}} if mode == "lock_timeout" else (fn(st_map), st_map)[1]
                def fcb(a, s):
                    if mode == "raises": raise RuntimeError("sqlite down")
                    return False
                with mock.patch.object(sender, "ChatGPTAPI", return_value=api), \
                        mock.patch.object(sender, "send_prompt", side_effect=fsend), \
                        mock.patch.object(sender, "mutate_rotation", side_effect=fmut):
                    res = sender._attempt_create(st_map, "acct1", "p.md", att, work_item_context={"on_rate_limited": fcb})
                self.assertEqual(res, ("COOLDOWN_PERSISTENCE_FAILED", None))
                exp_q = mode != "lock_timeout"
                self.assertIs(att[0]["fallback_quarantined"], exp_q)
                self.assertIs(("acct1" in st_map["unavailable"]), exp_q)
                self.assertIs(sender.LAST_CREATE_FAILURE["submitted"], sub)

    def test_get_submit_cooldown_reacquires_lock(self):
        for mode in ("empty", "invalid", "error"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as d:
                c = make_client(Path(d) / mode)
                try:
                    newer, orig = time.time() + 240.0, c._connect
                    if mode == "invalid":
                        with c._connect() as conn:
                            conn.execute(f"INSERT INTO {TBL_S}(account,cooldown_until,updated_at) VALUES(?,?,?)", ("acct1", "bad-ts", time.time()))
                    class RaceConn:
                        def __enter__(self):
                            self._cm = orig()
                            return self._cm.__enter__()
                        def __exit__(self, *a):
                            try: return self._cm.__exit__(*a)
                            finally:
                                with c._harvest_rate_limit_lock:
                                    c._submit_account_cooldowns["acct1"] = newer
                    def fail_after():
                        with c._harvest_rate_limit_lock:
                            c._submit_account_cooldowns["acct1"] = newer
                        raise RuntimeError("io")
                    c._connect = fail_after if mode == "error" else (lambda: RaceConn())
                    self.assertGreaterEqual(c._get_submit_cooldown_until("acct1"), newer - 1.0)
                finally:
                    c.stop()
