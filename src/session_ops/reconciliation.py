"""Persistent A15 account leases and reconciliation scheduling primitives."""
from __future__ import annotations

from contextlib import AbstractContextManager
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import os
from pathlib import Path
import sqlite3
import stat
import threading
import uuid

LEASE_SECONDS = 90
RENEW_SECONDS = 20
DEFAULT_MAX_ATTEMPTS = 140
DEFAULT_MAX_AGE_SECONDS = 7200


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _positive_env(name: str, default: int) -> int:
    try:
        value = int(os.environ.get(name, str(default)).strip())
    except (TypeError, ValueError, OverflowError):
        return default
    return value if value >= 1 else default


def max_attempts() -> int:
    return _positive_env("SO_RECONCILE_MAX_ATTEMPTS", DEFAULT_MAX_ATTEMPTS)


def max_age_seconds() -> int:
    return _positive_env("SO_RECONCILE_MAX_AGE_SECONDS", DEFAULT_MAX_AGE_SECONDS)


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Idempotent additive migration, safe to run at every service startup."""
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS chatgpt_job_reconciliations (
      job_id TEXT PRIMARY KEY NOT NULL REFERENCES chatgpt_jobs(job_id) ON DELETE RESTRICT,
      account_id TEXT NOT NULL, user_message_id TEXT NOT NULL, submitted_at TEXT NOT NULL,
      http_status INTEGER NOT NULL CHECK(http_status=200),
      state TEXT NOT NULL CHECK(state IN ('pending','leased','completed','outcome_unknown')),
      next_probe_at TEXT NOT NULL, probe_attempts INTEGER NOT NULL DEFAULT 0 CHECK(probe_attempts>=0),
      lease_holder TEXT, lease_fencing_token INTEGER, last_error TEXT, updated_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_job_reconcile_due ON chatgpt_job_reconciliations(state,next_probe_at,submitted_at);
    CREATE INDEX IF NOT EXISTS idx_job_reconcile_account ON chatgpt_job_reconciliations(account_id,state,next_probe_at);
    CREATE TABLE IF NOT EXISTS chatgpt_reconcile_leases (
      account_id TEXT PRIMARY KEY NOT NULL, lease_holder TEXT NOT NULL,
      fencing_token INTEGER NOT NULL CHECK(fencing_token>0), expires_at TEXT NOT NULL, updated_at TEXT NOT NULL
    );
    """)


class AccountReconcileLease(AbstractContextManager):
    """Acquire nonblocking account flock, then a monotonic SQLite lease."""
    def __init__(self, connect, runtime_dir, account_id, *, lock_path=None, now_fn=utc_now, lease_seconds=LEASE_SECONDS):
        if not isinstance(account_id, str) or not account_id:
            raise ValueError("account_id is required")
        self.connect, self.runtime_dir, self.account_id = connect, Path(runtime_dir), account_id
        # lock_path is the exact persistent flock sidecar path when supplied.
        self.lock_path = Path(lock_path) if lock_path is not None else None
        self.now_fn, self.lease_seconds = now_fn, int(lease_seconds)
        self.holder, self.fencing_token, self.fd = str(uuid.uuid4()), None, None
        self._stop, self._renew_thread = threading.Event(), None

    @property
    def acquired(self):
        return self.fd is not None and self.fencing_token is not None

    def acquire(self):
        self.runtime_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        digest = hashlib.sha256(self.account_id.encode()).hexdigest()
        path = self.lock_path or (self.runtime_dir / (".reconcile-" + digest + ".lock"))
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1:
            os.close(fd)
            raise RuntimeError("unsafe reconciliation lock file")
        os.fchmod(fd, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return False
        self.fd = fd
        now = self.now_fn()
        expires = (datetime.fromisoformat(now.replace("Z", "+00:00")) + timedelta(seconds=self.lease_seconds)).isoformat(timespec="seconds").replace("+00:00", "Z")
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            old = conn.execute("SELECT lease_holder,fencing_token,expires_at FROM chatgpt_reconcile_leases WHERE account_id=?", (self.account_id,)).fetchone()
            if old and old["expires_at"] > now and old["lease_holder"] != self.holder:
                conn.rollback()
                self.release_flock()
                return False
            token = (int(old["fencing_token"]) if old else 0) + 1
            conn.execute("""INSERT INTO chatgpt_reconcile_leases(account_id,lease_holder,fencing_token,expires_at,updated_at)
              VALUES(?,?,?,?,?) ON CONFLICT(account_id) DO UPDATE SET lease_holder=excluded.lease_holder,
              fencing_token=excluded.fencing_token,expires_at=excluded.expires_at,updated_at=excluded.updated_at""",
              (self.account_id, self.holder, token, expires, now))
            conn.commit()
            self.fencing_token = token
            return True
        except BaseException:
            conn.rollback()
            self.release_flock()
            raise
        finally:
            conn.close()

    def valid(self):
        if not self.acquired:
            return False
        conn = self.connect()
        try:
            return conn.execute("""SELECT 1 FROM chatgpt_reconcile_leases WHERE account_id=?
              AND lease_holder=? AND fencing_token=? AND expires_at>?""",
              (self.account_id, self.holder, self.fencing_token, self.now_fn())).fetchone() is not None
        finally:
            conn.close()

    def renew(self):
        if not self.acquired:
            return False
        now = self.now_fn()
        expires = (datetime.fromisoformat(now.replace("Z", "+00:00")) + timedelta(seconds=self.lease_seconds)).isoformat(timespec="seconds").replace("+00:00", "Z")
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute("""UPDATE chatgpt_reconcile_leases SET expires_at=?,updated_at=?
              WHERE account_id=? AND lease_holder=? AND fencing_token=? AND expires_at>?""",
              (expires, now, self.account_id, self.holder, self.fencing_token, now))
            conn.commit()
            return cur.rowcount == 1
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def start_renewal(self):
        if self._renew_thread is not None:
            return
        def run():
            while not self._stop.wait(RENEW_SECONDS):
                try:
                    if not self.renew():
                        self._stop.set()
                        return
                except Exception:
                    self._stop.set()
                    return
        self._renew_thread = threading.Thread(target=run, name="reconcile-lease-renew", daemon=True)
        self._renew_thread.start()

    def release_flock(self):
        fd, self.fd = self.fd, None
        if fd is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def release(self):
        self._stop.set()
        if self._renew_thread is not None and self._renew_thread is not threading.current_thread():
            self._renew_thread.join(timeout=1.0)
        if self.fencing_token is not None:
            conn = self.connect()
            try:
                # Retain the last token as a tombstone.  Deleting the row would
                # reset the next acquisition to token 1 and break monotonicity.
                now = self.now_fn()
                conn.execute("UPDATE chatgpt_reconcile_leases SET expires_at=?,updated_at=? "
                             "WHERE account_id=? AND lease_holder=? AND fencing_token=?",
                             (now, now, self.account_id, self.holder, self.fencing_token))
                conn.commit()
            finally:
                conn.close()
        self.release_flock()

    def __enter__(self):
        if not self.acquire():
            raise BlockingIOError("account reconciliation lease is held")
        self.start_renewal()
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.release()
        return False
