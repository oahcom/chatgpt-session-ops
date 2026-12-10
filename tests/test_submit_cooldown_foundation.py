"""Submit-only 429 cooldown schema, persistence, and CLI callback contracts."""
from pathlib import Path
import sqlite3, tempfile, time, unittest
from unittest import mock
from scripts import chatgpt_send as sender
from tests.test_chatgpt_direct_client import make_client
from tests.test_chatgpt_requirements_failure import RequirementsFailureAPI


class TestSubmitCooldownFoundation(unittest.TestCase):
    def test_submit_cooldown_schema_and_harvest_independence(self):
        with tempfile.TemporaryDirectory() as d:
            c = make_client(Path(d) / "s")
            try:
                with c._connect() as conn:
                    tbl = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                self.assertIn("chatgpt_submit_account_cooldowns", tbl)
                self.assertIn("chatgpt_account_cooldowns", tbl)
                dl = time.time() + 90.0
                self.assertTrue(c._record_submit_rate_limit("acct1", dl))
                self.assertGreaterEqual(c._get_submit_cooldown_until("acct1"), dl - 1.0)
                self.assertEqual(c._get_harvest_cooldown_until("acct1"), 0.0)
                newer = dl + 60.0
                with c._harvest_rate_limit_lock:
                    c._submit_account_cooldowns["acct1"] = newer
                self.assertGreaterEqual(c._get_submit_cooldown_until("acct1"), newer - 1.0)
                with c._connect() as conn:
                    self.assertTrue(conn.execute("SELECT cooldown_until FROM chatgpt_submit_account_cooldowns WHERE account='acct1'").fetchone()[0])
                    self.assertIsNone(conn.execute("SELECT cooldown_until FROM chatgpt_account_cooldowns WHERE account='acct1'").fetchone())
            finally:
                c.stop()

    def test_submit_cooldown_sqlite_failure_isolated(self):
        with tempfile.TemporaryDirectory() as d:
            c = make_client(Path(d) / "f")
            try:
                with c._connect() as conn:
                    conn.execute("DROP TABLE chatgpt_submit_account_cooldowns")
                dl = time.time() + 90.0
                self.assertFalse(c._record_submit_rate_limit("acct1", dl))
                self.assertGreaterEqual(c._get_submit_cooldown_until("acct1"), dl - 1.0)
                self.assertEqual(c._get_harvest_cooldown_until("acct1"), 0.0)
                with c._connect() as conn:
                    self.assertIsNone(conn.execute("SELECT 1 FROM chatgpt_account_cooldowns WHERE account='acct1'").fetchone())
            finally:
                c.stop()

    def test_harvest_cooldown_persist_failure_quarantines(self):
        with tempfile.TemporaryDirectory() as d:
            c = make_client(Path(d) / "h")
            q = []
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

    def test_work_item_create_429_callback_persists_submit_lane(self):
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

    def test_cli_429_helper_persists_and_rejects_invalid(self):
        with tempfile.TemporaryDirectory() as d:
            db = Path(d) / "cli.sqlite3"
            class Store:
                def _connect(self): return sqlite3.connect(db)
            self.assertTrue(sender._persist_cli_submit_cooldown(Store(), "acct1", 75))
            self.assertTrue(sender._persist_cli_submit_cooldown(db, "acct2", 75))
            with sqlite3.connect(db) as conn:
                for a in ("acct1", "acct2"):
                    self.assertTrue(conn.execute("SELECT cooldown_until FROM chatgpt_submit_account_cooldowns WHERE account=?", (a,)).fetchone()[0])
            self.assertFalse(sender._persist_cli_submit_cooldown(None, "acct1", 75))
            self.assertFalse(sender._persist_cli_submit_cooldown(":memory:", "", 75))
            self.assertFalse(sender._persist_cli_submit_cooldown(Path(d) / "x.sqlite3", "acct1", "bad"))

    def test_callback_failure_fallback_quarantine_and_lock_timeout(self):
        for mode, sub in (("returns_false", False), ("raises", True), ("lock_timeout", False)):
            with self.subTest(mode=mode):
                api = RequirementsFailureAPI(429, "rate limited", retry_after=75)
                st_map, att = {"failures": {}, "unavailable": {}}, []
                def fsend(*a, **kw):
                    api.last_failure_stage = "conversation" if sub else "requirements"
                    api.last_failure_submitted = sub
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

    def test_get_submit_cooldown_until_reacquires_lock_on_all_db_paths(self):
        for mode in ("empty", "invalid", "error"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as d:
                c = make_client(Path(d) / mode)
                try:
                    newer = time.time() + 240.0
                    if mode == "invalid":
                        with c._connect() as conn:
                            conn.execute(
                                "INSERT INTO chatgpt_submit_account_cooldowns(account, cooldown_until, updated_at) VALUES (?, ?, ?)",
                                ("acct1", "not-an-iso-ts", time.time()),
                            )
                    orig_connect = c._connect

                    class RaceConn:
                        def __enter__(self):
                            self._cm = orig_connect()
                            return self._cm.__enter__()

                        def __exit__(self, *a):
                            try:
                                return self._cm.__exit__(*a)
                            finally:
                                with c._harvest_rate_limit_lock:
                                    c._submit_account_cooldowns["acct1"] = newer

                    def fail_after_update():
                        with c._harvest_rate_limit_lock:
                            c._submit_account_cooldowns["acct1"] = newer
                        raise RuntimeError("io")

                    c._connect = fail_after_update if mode == "error" else (lambda: RaceConn())
                    self.assertGreaterEqual(c._get_submit_cooldown_until("acct1"), newer - 1.0)
                finally:
                    c.stop()
