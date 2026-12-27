"""Tests for with_immediate_tx, guarded ROLLBACK, and multi-process SQLite lock retry."""

from __future__ import annotations

import sqlite3, subprocess, sys, tempfile, threading, unittest
from pathlib import Path

from src.session_ops.direct_client_pkg.gemini_dispatch import GeminiDispatchMixin, SessionOpsError
from src.session_ops.direct_client_pkg.gemini_schema import ensure_channel_dispatch_schema
from src.session_ops.direct_client_pkg.lifecycle_runtime import _run_sqlite_cantopen_retry
from src.session_ops.sqlite_security import with_immediate_tx
from src.session_ops.work_items_store import WorkItemStore


class _FakeConn:
    def __init__(self, fail_begin: int = 0, fail_rollback: bool = False) -> None:
        self.fail_begin, self.fail_rollback = fail_begin, fail_rollback
        self.in_transaction, self.closed, self.sqls = False, False, []

    def __enter__(self) -> _FakeConn: return self
    def __exit__(self, *_a) -> bool: self.closed = True; return False
    def close(self) -> None: self.closed = True

    def execute(self, sql: str):
        self.sqls.append(sql)
        if sql == "BEGIN IMMEDIATE":
            if self.fail_begin > 0:
                self.fail_begin -= 1
                raise sqlite3.OperationalError("database is locked")
            self.in_transaction = True
        elif sql in ("COMMIT", "ROLLBACK"):
            if not self.in_transaction:
                raise sqlite3.OperationalError("cannot rollback - no transaction is active")
            if sql == "ROLLBACK" and self.fail_rollback:
                raise sqlite3.OperationalError("database is locked")
            self.in_transaction = False


class SqliteLockRetryTests(unittest.TestCase):
    def test_with_immediate_tx_retries_locked_begin_releases_db_lock_and_closes(self) -> None:
        conns, db_lock, free_in_sleep = [], threading.Lock(), []

        def _connect() -> _FakeConn:
            c = _FakeConn(1 if len(conns) < 2 else 0)
            conns.append(c)
            return c

        def _sleep(_d: float) -> None:
            ok = db_lock.acquire(blocking=False)
            if ok: db_lock.release()
            free_in_sleep.append(ok)

        out = with_immediate_tx(_connect, lambda c: (c.execute("INSERT 1"), "ok")[1],
                                db_lock=db_lock, max_attempts=3, base_delay_seconds=0.01, sleep_fn=_sleep)
        self.assertEqual((out, len(conns), free_in_sleep), ("ok", 3, [True, True]))
        self.assertTrue(all(c.closed for c in conns))
        self.assertNotIn("ROLLBACK", conns[0].sqls + conns[1].sqls)
        self.assertEqual(conns[2].sqls, ["BEGIN IMMEDIATE", "INSERT 1", "COMMIT"])

    def test_with_immediate_tx_rolls_back_and_does_not_retry_non_lock_error(self) -> None:
        conns: list[_FakeConn] = []
        with self.assertRaisesRegex(ValueError, "boom"):
            with_immediate_tx(lambda: (conns.append(_FakeConn()), conns[-1])[1],
                              lambda _c: (_ for _ in ()).throw(ValueError("boom")),
                              max_attempts=3, sleep_fn=lambda _d: None)
        self.assertEqual((len(conns), conns[0].closed, conns[0].sqls), (1, True, ["BEGIN IMMEDIATE", "ROLLBACK"]))

    def test_with_immediate_tx_closes_stdlib_sqlite_connection_on_retry_and_success(self) -> None:
        opened: list[sqlite3.Connection] = []

        def _connect() -> sqlite3.Connection:
            c = sqlite3.connect(":memory:", isolation_level=None)
            opened.append(c)
            return c

        def _body(c: sqlite3.Connection) -> str:
            if len(opened) == 1: raise sqlite3.OperationalError("database is locked")
            return c.execute("SELECT 'done'").fetchone()[0]

        self.assertEqual(with_immediate_tx(_connect, _body, max_attempts=3, sleep_fn=lambda _d: None), "done")
        self.assertEqual(len(opened), 2)
        for c in opened:
            with self.assertRaises(sqlite3.ProgrammingError): c.execute("SELECT 1")

    def test_real_multiprocess_sqlite_lock_contention_retries_and_commits(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "wal.sqlite3"
            init = sqlite3.connect(str(db), isolation_level=None)
            init.execute("PRAGMA journal_mode=WAL"); init.execute("CREATE TABLE t (v TEXT)"); init.close()
            holder = (
                "import sqlite3,sys,time; c=sqlite3.connect(sys.argv[1],isolation_level=None);"
                "c.execute('BEGIN IMMEDIATE'); c.execute(\"INSERT INTO t VALUES ('holder')\");"
                "print('LOCKED',flush=True); time.sleep(0.35); c.execute('COMMIT'); c.close()"
            )
            with subprocess.Popen([sys.executable, "-c", holder, str(db)],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as proc:
                assert proc.stdout is not None and proc.stdout.readline().strip() == "LOCKED"
                attempts = 0
                def _connect() -> sqlite3.Connection:
                    nonlocal attempts; attempts += 1
                    c = sqlite3.connect(str(db), timeout=0.05, isolation_level=None)
                    c.execute("PRAGMA busy_timeout=50"); return c
                with_immediate_tx(_connect, lambda c: c.execute("INSERT INTO t VALUES ('retried')"),
                                  max_attempts=6, base_delay_seconds=0.1, max_delay_seconds=0.2)
                self.assertGreaterEqual(attempts, 2)
                proc.wait(timeout=10)
            chk = sqlite3.connect(str(db))
            rows = sorted(r[0] for r in chk.execute("SELECT v FROM t").fetchall()); chk.close()
            self.assertEqual(rows, ["holder", "retried"])

    def test_run_sqlite_cantopen_retry_begin_immediate_guarded_rollback(self) -> None:
        conn = _FakeConn(1)
        class _Owner:
            _db_lock = threading.Lock()
            def _connect(self) -> _FakeConn: return conn
        with self.assertRaisesRegex(sqlite3.OperationalError, "database is locked"):
            _run_sqlite_cantopen_retry(_Owner(), lambda _c: None, begin_immediate=True, max_attempts=1)
        self.assertEqual((conn.sqls, conn.closed), (["BEGIN IMMEDIATE"], True))

    def test_with_immediate_tx_preserves_original_error_when_rollback_fails(self) -> None:
        conns: list[_FakeConn] = []

        def _connect() -> _FakeConn:
            c = _FakeConn(fail_rollback=True)
            conns.append(c)
            return c

        with self.assertRaisesRegex(ValueError, "orig"):
            with_immediate_tx(
                _connect,
                lambda _c: (_ for _ in ()).throw(ValueError("orig")),
                max_attempts=3,
                sleep_fn=lambda _d: None,
            )
        self.assertEqual((len(conns), conns[0].closed, conns[0].sqls), (1, True, ["BEGIN IMMEDIATE", "ROLLBACK"]))

    def test_run_sqlite_cantopen_retry_closes_stdlib_conn_and_ignores_rollback_error(self) -> None:
        opened: list[sqlite3.Connection] = []

        class _StdlibOwner:
            _db_lock = threading.Lock()

            def _connect(self) -> sqlite3.Connection:
                c = sqlite3.connect(":memory:", isolation_level=None)
                opened.append(c)
                return c

        with self.assertRaisesRegex(ValueError, "orig"):
            _run_sqlite_cantopen_retry(
                _StdlibOwner(),
                lambda _c: (_ for _ in ()).throw(ValueError("orig")),
                begin_immediate=True,
                max_attempts=1,
            )
        with self.assertRaises(sqlite3.ProgrammingError):
            opened[0].execute("SELECT 1")

        fake = _FakeConn(fail_rollback=True)

        class _FakeOwner:
            _db_lock = threading.Lock()

            def _connect(self) -> _FakeConn:
                return fake

        with self.assertRaisesRegex(ValueError, "orig"):
            _run_sqlite_cantopen_retry(
                _FakeOwner(),
                lambda _c: (_ for _ in ()).throw(ValueError("orig")),
                begin_immediate=True,
                max_attempts=1,
            )
        self.assertEqual((fake.closed, fake.sqls), (True, ["BEGIN IMMEDIATE", "ROLLBACK"]))

    def test_gemini_dispatch_receipt_insert_and_write_retry_on_locked_begin(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "dispatch.db"
            init = sqlite3.connect(str(db), isolation_level=None)
            init.execute("PRAGMA journal_mode=WAL")
            init.execute(
                "CREATE TABLE chatgpt_jobs ("
                "job_id TEXT PRIMARY KEY, status TEXT NOT NULL, "
                "created_at TEXT NOT NULL DEFAULT '2026-01-01T00:00:00Z')"
            )
            init.execute("INSERT INTO chatgpt_jobs (job_id, status) VALUES ('job-1', 'running')")
            ensure_channel_dispatch_schema(init)
            init.close()

            fail_next_begin = [True]
            opened: list[sqlite3.Connection] = []

            class _LockFirstBeginConn(sqlite3.Connection):
                def execute(self, sql: str, parameters=()):
                    if sql == "BEGIN IMMEDIATE" and fail_next_begin[0]:
                        fail_next_begin[0] = False
                        raise sqlite3.OperationalError("database is locked")
                    return super().execute(sql, parameters)

            class _Client(GeminiDispatchMixin):
                def __init__(self) -> None:
                    self._db_lock = threading.Lock()

                def _connect(self) -> sqlite3.Connection:
                    c = sqlite3.connect(str(db), timeout=0.05, isolation_level=None, factory=_LockFirstBeginConn)
                    c.row_factory = sqlite3.Row
                    opened.append(c)
                    return c

            client = _Client()
            job = {"job_id": "job-1", "tenant_id": "t1", "principal_id": "p1", "operation": "session.create"}
            rid, seq = client._gemini_insert_receipt(job, "gemini", "gemini_first", "gemini", "PREPARED")
            self.assertEqual((seq, len(opened)), (1, 2))

            fail_next_begin[0] = True
            updated = client._gemini_receipt_write(
                "UPDATE channel_dispatch_receipts SET state=?, updated_at=? WHERE receipt_id=? AND state='PREPARED'",
                ("POST_STARTED", "2026-01-01T00:00:01Z", rid),
            )
            self.assertEqual((updated, len(opened)), (1, 4))

            with self.assertRaises(SessionOpsError):
                client._gemini_receipt_write(
                    "UPDATE channel_dispatch_receipts SET state=? WHERE receipt_id=? AND state='PREPARED'",
                    ("OUTCOME_UNKNOWN", rid),
                )
            self.assertEqual(len(opened), 5)
            for c in opened:
                with self.assertRaises(sqlite3.ProgrammingError):
                    c.execute("SELECT 1")

            chk = sqlite3.connect(str(db))
            row = chk.execute(
                "SELECT receipt_id, attempt_seq, state FROM channel_dispatch_receipts WHERE job_id='job-1'"
            ).fetchone()
            chk.close()
            self.assertEqual(row, (rid, 1, "POST_STARTED"))

    def test_work_items_store_guarded_rollback_when_transaction_already_aborted(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "work_items.sqlite3"
            store = WorkItemStore(db)
            store.initialize()
            item = store.create_work_item(title="guarded rollback")
            conn = sqlite3.connect(str(db), isolation_level=None)
            conn.execute(
                "CREATE TRIGGER trg_abort_wi BEFORE UPDATE ON work_items "
                "BEGIN SELECT RAISE(ROLLBACK, 'forced rollback'); END"
            )
            conn.close()
            with self.assertRaisesRegex(sqlite3.IntegrityError, "forced rollback"):
                store.set_status(item.work_item_id, "completed")
            stored = store.get_work_item(item.work_item_id)
            self.assertIsNotNone(stored)
            assert stored is not None
            self.assertEqual(stored.status, "active")

    def test_safe_rollback_guards_inactive_and_logs_error(self) -> None:
        from src.session_ops.sqlite_security import safe_rollback

        idle = _FakeConn()
        safe_rollback(idle)
        self.assertEqual(idle.sqls, [])

        safe_rollback(object())

        broken = _FakeConn(fail_rollback=True)
        broken.in_transaction = True
        with self.assertLogs("src.session_ops.sqlite_security", level="WARNING") as logs:
            safe_rollback(broken)
        self.assertEqual(broken.sqls, ["ROLLBACK"])
        self.assertTrue(any("database is locked" in line for line in logs.output))
