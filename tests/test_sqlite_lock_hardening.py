"""Regression tests for SQLite lock hardening (#500)."""
from __future__ import annotations
import os, sqlite3, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
import scripts.chatgpt_send as cs
from src.session_ops import sqlite_security as ss
from src.session_ops.authority import SecureWorkItemStore
from src.session_ops.mcp_events import MCPEventsStore
from src.session_ops.work_items_store import WorkItemStore

OpErr = sqlite3.OperationalError

def _boom(e: BaseException):
    def _f(): raise e
    return _f

class SqliteLockHardeningTests(unittest.TestCase):
    def test_busy_timeout_stores_and_startup_retry(self):
        eq = self.assertEqual
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(ss.SQLITE_BUSY_TIMEOUT_ENV, None)
            eq((ss.sqlite_busy_timeout_ms(), ss.sqlite_connect_timeout_seconds()), (ss.DEFAULT_SQLITE_BUSY_TIMEOUT_MS, 30.0))
        for v, e in [("45000", 45000), ("bad", 30000), ("50", ss.MIN_SQLITE_BUSY_TIMEOUT_MS), ("9999999", ss.MAX_SQLITE_BUSY_TIMEOUT_MS)]:
            with patch.dict(os.environ, {ss.SQLITE_BUSY_TIMEOUT_ENV: v}): eq(ss.sqlite_busy_timeout_ms(), e)
        with tempfile.TemporaryDirectory() as t:
            d = Path(t) / "p"; d.mkdir(mode=0o700); os.chmod(d, 0o700); db = d / "w.sqlite3"
            def wrap(k, orig):
                c = [0]
                def f(*a, **kw):
                    c[0] += 1
                    if c[0] < k: raise OpErr("database is locked")
                    return orig(*a, **kw)
                return c, f
            wi, au = WorkItemStore(db), SecureWorkItemStore(db)
            c1, f1 = wrap(3, WorkItemStore._initialize_once)
            with patch.object(WorkItemStore, "_initialize_once", f1), patch("src.session_ops.sqlite_security.time.sleep") as sl: wi.initialize()
            eq((c1[0], sl.call_count), (3, 2))
            au.initialize()
            c2, f2 = wrap(2, MCPEventsStore._initialize_events_schema)
            with patch.object(MCPEventsStore, "_initialize_events_schema", f2), patch("src.session_ops.sqlite_security.time.sleep") as sl:
                ev = MCPEventsStore(str(db), encryption_key=b"k" * 32)
            eq((c2[0], sl.call_count), (2, 1))
            for s in (wi, au, ev):
                with s._connect() as c:
                    p = lambda q: c.execute(f"PRAGMA {q}").fetchone()[0]
                    eq((p("busy_timeout"), p("synchronous"), p("journal_mode").lower()), (30000, 1, "wal"))
            with ev._readonly_db() as c:
                eq((c.execute("PRAGMA busy_timeout").fetchone()[0], c.execute("PRAGMA query_only").fetchone()[0]), (30000, 1))

    def test_retry_backoff_and_passthrough(self):
        slp, n, eq = [], [0], self.assertEqual
        r = lambda fn, **kw: ss.run_with_sqlite_lock_retry(fn, sleep_fn=slp.append, **kw)
        def flaky():
            n[0] += 1
            if n[0] < 3: raise OpErr("database is locked" if n[0] == 1 else "database table is busy")
            return "ok"
        eq(r(flaky, max_attempts=4, base_delay_seconds=0.1, max_delay_seconds=0.5), "ok")
        eq(slp, [0.1, 0.2]); slp.clear()
        with self.assertRaises(OpErr):
            r(_boom(OpErr("database is locked")), max_attempts=3, base_delay_seconds=0.1, max_delay_seconds=0.15)
        eq(slp, [0.1, 0.15])
        for e in (OpErr("no such table: x"), sqlite3.IntegrityError("dup"), ValueError("bad")):
            slp.clear(); self.assertFalse(ss.is_sqlite_lock_error(e))
            with self.assertRaises(type(e)): r(_boom(e), max_attempts=5)
            eq(slp, [])

    def test_cli_cooldown_no_hot_ddl(self):
        with tempfile.TemporaryDirectory() as t:
            db, sqls, tos, real = Path(t) / "c.sqlite3", [], [], sqlite3.connect
            class Spy:
                def __init__(self, i): self._i = i
                def execute(self, s, *a, **kw): sqls.append(s); return self._i.execute(s, *a, **kw)
                def commit(self): return self._i.commit()
                def close(self): return self._i.close()
            with patch.object(cs.sqlite3, "connect", side_effect=lambda p, *a, **kw: (tos.append(kw.get("timeout")), Spy(real(p, *a, **kw)))[1]):
                self.assertTrue(cs._persist_cli_submit_cooldown(db, "a1", 60) and tos[-1] == 30.0)
                self.assertTrue(all(any(k in s for s in sqls) for k in ("busy_timeout = 30000", "synchronous = NORMAL", "CREATE TABLE IF NOT EXISTS")))
                sqls.clear()
                self.assertTrue(cs._persist_cli_submit_cooldown(db, "a1", 120) and not any("CREATE TABLE" in s for s in sqls))
