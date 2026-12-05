"""Persistent A15 account leases and reconciliation scheduling primitives."""
from __future__ import annotations

from contextlib import AbstractContextManager
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import math
import os
from pathlib import Path
import random
import sqlite3
import stat
import threading
import uuid

LEASE_SECONDS = 90
RENEW_SECONDS = 20
DEFAULT_MAX_ATTEMPTS = 140
DEFAULT_MAX_AGE_SECONDS = 7200
DEFAULT_UNKNOWN_PROBE_SECONDS = 25.0
DEFAULT_UNKNOWN_MAX_CANDIDATES = 1


def canonical_conversation_id(*candidates: object) -> str | None:
    """Return the first canonical UUID conversation ID, ignoring dirty values."""
    for candidate in candidates:
        if not isinstance(candidate, str):
            continue
        if (
            len(candidate) != 36
            or candidate[8] != "-"
            or candidate[13] != "-"
            or candidate[18] != "-"
            or candidate[23] != "-"
        ):
            continue
        try:
            parsed = uuid.UUID(candidate)
        except (ValueError, TypeError, AttributeError):
            continue
        canonical = str(parsed)
        if canonical == candidate.lower():
            return canonical
    return None


def reconciliation_claim_order_by() -> str:
    """Prioritize known conversation IDs, then jobs with fewer probes."""
    return (
        "CASE WHEN NULLIF(j.conversation_id, '') IS NOT NULL "
        "THEN 0 ELSE 1 END ASC, "
        "r.probe_attempts ASC, "
        "r.next_probe_at ASC, "
        "r.submitted_at ASC, "
        "r.rowid ASC"
    )


def reconciliation_unknown_probe_seconds() -> float:
    try:
        value = float(
            os.environ.get(
                "SO_RECONCILE_UNKNOWN_PROBE_SECONDS",
                str(DEFAULT_UNKNOWN_PROBE_SECONDS),
            ).strip()
        )
    except (TypeError, ValueError, OverflowError):
        return DEFAULT_UNKNOWN_PROBE_SECONDS
    return (
        value
        if math.isfinite(value) and value > 0
        else DEFAULT_UNKNOWN_PROBE_SECONDS
    )


def reconciliation_unknown_max_candidates() -> int:
    return _positive_env(
        "SO_RECONCILE_UNKNOWN_MAX_CANDIDATES",
        DEFAULT_UNKNOWN_MAX_CANDIDATES,
    )


def select_fair_reconciliation_rows(
    conn: sqlite3.Connection,
    account: str,
    now_ts: str,
    *,
    limit: int = 8,
    unknown_reserved: int = 1,
) -> list:
    """Select due rows fairly without starving unknown-conversation jobs."""
    limit = max(0, int(limit))
    if limit == 0:
        return []
    unknown_reserved = max(0, min(limit, int(unknown_reserved)))

    base_sql = """
        SELECT r.*, j.operation, j.conversation_id
        FROM chatgpt_job_reconciliations AS r
        JOIN chatgpt_jobs AS j ON j.job_id = r.job_id
        WHERE r.account_id=?
          AND r.state='pending'
          AND r.next_probe_at<=?
          AND j.status='running'
    """
    order_sql = """
        ORDER BY r.probe_attempts ASC,
                 r.next_probe_at ASC,
                 r.submitted_at ASC,
                 r.rowid ASC
        LIMIT ?
    """

    known_rows = conn.execute(
        base_sql
        + " AND NULLIF(j.conversation_id,'') IS NOT NULL "
        + order_sql,
        (account, now_ts, limit),
    ).fetchall()
    unknown_rows = conn.execute(
        base_sql
        + " AND NULLIF(j.conversation_id,'') IS NULL "
        + order_sql,
        (account, now_ts, limit),
    ).fetchall()

    if not known_rows or not unknown_rows:
        return (known_rows + unknown_rows)[:limit]

    known_cap = limit - unknown_reserved
    selected_known = list(known_rows[:known_cap])
    remaining = limit - len(selected_known)
    selected_unknown = list(unknown_rows[:remaining])

    remaining = limit - len(selected_known) - len(selected_unknown)
    if remaining:
        selected_known.extend(
            known_rows[len(selected_known):len(selected_known) + remaining]
        )

    remaining = limit - len(selected_known) - len(selected_unknown)
    if remaining:
        selected_unknown.extend(
            unknown_rows[len(selected_unknown):len(selected_unknown) + remaining]
        )

    return selected_known + selected_unknown


def reconciliation_retry_delay(
    attempts: int,
    *,
    error_status: int | None = None,
    base_seconds: float = 2.0,
    max_seconds: float = 120.0,
    rate_limit_base_seconds: float = 60.0,
    rate_limit_max_seconds: float = 900.0,
    jitter_fn=None,
) -> float:
    """Calculate bounded retry delay, preventing zero-delay 429 retries."""
    try:
        attempts = max(1, int(attempts))
    except (TypeError, ValueError, OverflowError):
        attempts = 1

    jitter = jitter_fn or random.uniform
    exponent = min(attempts - 1, 30)

    if error_status == 429:
        ceiling = max(1.0, float(rate_limit_max_seconds))
        base = min(
            ceiling,
            max(1.0, float(rate_limit_base_seconds))
            * (2 ** exponent),
        )
        # Positive-only jitter preserves the 60-second minimum.
        jitter_ceiling = min(5.0, max(0.0, ceiling - base))
        try:
            extra = float(jitter(0.0, jitter_ceiling))
        except (TypeError, ValueError, OverflowError):
            extra = 0.0
        if not math.isfinite(extra):
            extra = 0.0
        return min(ceiling, max(base, base + extra))

    ceiling = max(0.0, float(max_seconds))
    base = max(0.0, float(base_seconds))
    upper = min(ceiling, base * (2 ** min(exponent, 16)))
    try:
        delay = float(jitter(0.0, upper))
    except (TypeError, ValueError, OverflowError):
        delay = 0.0
    if not math.isfinite(delay):
        delay = 0.0
    return min(ceiling, max(0.0, delay))


def reconciliation_candidate_pacing_seconds(
    account_min_interval_seconds: float,
    *,
    minimum_seconds: float = 4.5,
) -> float:
    """Enforce safe pacing between unknown-conversation candidate GETs."""
    try:
        interval = float(account_min_interval_seconds)
    except (TypeError, ValueError, OverflowError):
        interval = 4.5
    if not math.isfinite(interval):
        interval = 4.5

    try:
        minimum = float(minimum_seconds)
    except (TypeError, ValueError, OverflowError):
        minimum = 4.5
    if not math.isfinite(minimum):
        minimum = 4.5

    return max(4.5, minimum, min(60.0, max(0.0, interval)))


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
    """Idempotent additive migration, serialized across service processes."""
    nested = conn.in_transaction
    savepoint = "ensure_reconciliation_schema"

    if nested:
        conn.execute(f"SAVEPOINT {savepoint}")
    else:
        conn.execute("BEGIN IMMEDIATE")

    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS chatgpt_job_reconciliations (
              job_id TEXT PRIMARY KEY NOT NULL
                REFERENCES chatgpt_jobs(job_id) ON DELETE RESTRICT,
              account_id TEXT NOT NULL,
              user_message_id TEXT NOT NULL,
              submitted_at TEXT NOT NULL,
              http_status INTEGER NOT NULL CHECK(http_status=200),
              state TEXT NOT NULL CHECK(
                state IN ('pending','leased','completed','outcome_unknown')
              ),
              next_probe_at TEXT NOT NULL,
              probe_attempts INTEGER NOT NULL DEFAULT 0
                CHECK(probe_attempts>=0),
              lease_holder TEXT,
              lease_fencing_token INTEGER,
              last_error TEXT,
              updated_at TEXT NOT NULL
            )
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_job_reconcile_due
            ON chatgpt_job_reconciliations(
                state,next_probe_at,submitted_at
            )
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_job_reconcile_account
            ON chatgpt_job_reconciliations(
                account_id,state,next_probe_at
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS chatgpt_reconcile_leases (
              account_id TEXT PRIMARY KEY NOT NULL,
              lease_holder TEXT NOT NULL,
              fencing_token INTEGER NOT NULL CHECK(fencing_token>0),
              expires_at TEXT NOT NULL,
              updated_at TEXT NOT NULL
            )
        """)

        # Force acquisition of the SQLite write lock before inspecting
        # the additive column. This also upgrades an existing deferred
        # transaction before the schema check.
        conn.execute("""
            UPDATE chatgpt_job_reconciliations
            SET updated_at=updated_at
            WHERE 0
        """)

        columns = {
            row[1]
            for row in conn.execute(
                "PRAGMA table_info(chatgpt_job_reconciliations)"
            ).fetchall()
        }

        if "scan_state_json" not in columns:
            try:
                conn.execute(
                    "ALTER TABLE chatgpt_job_reconciliations "
                    "ADD COLUMN scan_state_json TEXT"
                )
            except sqlite3.OperationalError as exc:
                if "duplicate column name" not in str(exc).lower():
                    raise

                # A duplicate-column error is acceptable only if the
                # requested column really exists after the failed DDL.
                columns = {
                    row[1]
                    for row in conn.execute(
                        "PRAGMA table_info(chatgpt_job_reconciliations)"
                    ).fetchall()
                }
                if "scan_state_json" not in columns:
                    raise

        if nested:
            conn.execute(f"RELEASE SAVEPOINT {savepoint}")
        else:
            conn.commit()

    except BaseException:
        if nested:
            conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            conn.execute(f"RELEASE SAVEPOINT {savepoint}")
        elif conn.in_transaction:
            conn.rollback()
        raise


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
        self._released = False
        self._state_lock = threading.Lock()
        self._stop, self._renew_thread = threading.Event(), None

    @property
    def acquired(self):
        return self.fencing_token is not None and not self._released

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
            self._released = False
            return True
        except BaseException:
            conn.rollback()
            self.release_flock()
            raise
        finally:
            conn.close()

    def valid(self):
        if self.fencing_token is None or self._released:
            return False
        conn = self.connect()
        try:
            return conn.execute("""SELECT 1 FROM chatgpt_reconcile_leases WHERE account_id=?
              AND lease_holder=? AND fencing_token=? AND expires_at>?""",
              (self.account_id, self.holder, self.fencing_token, self.now_fn())).fetchone() is not None
        finally:
            conn.close()

    def renew(self):
        # Serialize the entire renewal transaction against release().
        with self._state_lock:
            if self.fencing_token is None or self._released:
                return False

            now = self.now_fn()
            expires = (
                datetime.fromisoformat(now.replace("Z", "+00:00"))
                + timedelta(seconds=self.lease_seconds)
            ).isoformat(timespec="seconds").replace("+00:00", "Z")

            # Recheck immediately before starting the write transaction.
            if self._released:
                return False

            conn = self.connect()
            try:
                conn.execute("BEGIN IMMEDIATE")

                if self._released:
                    conn.rollback()
                    return False

                cur = conn.execute(
                    """
                    UPDATE chatgpt_reconcile_leases
                    SET expires_at=?,updated_at=?
                    WHERE account_id=?
                      AND lease_holder=?
                      AND fencing_token=?
                      AND expires_at>?
                    """,
                    (
                        expires,
                        now,
                        self.account_id,
                        self.holder,
                        self.fencing_token,
                        now,
                    ),
                )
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

        # Never join the renewal thread while holding _state_lock:
        # renew() needs that lock to finish.
        try:
            with self._state_lock:
                if self._released:
                    return

                # Fence all future renew() calls before touching SQLite.
                self._released = True

                if self.fencing_token is not None:
                    conn = self.connect()
                    try:
                        conn.execute("BEGIN IMMEDIATE")

                        # Keep the row as a fencing-token tombstone.
                        # This UTC timestamp is strictly before every
                        # valid modern UTC lease expiration.
                        tombstone = "1970-01-01T00:00:00Z"

                        conn.execute(
                            """
                            UPDATE chatgpt_reconcile_leases
                            SET expires_at=?,updated_at=?
                            WHERE account_id=?
                              AND lease_holder=?
                              AND fencing_token=?
                            """,
                            (
                                tombstone,
                                self.now_fn(),
                                self.account_id,
                                self.holder,
                                self.fencing_token,
                            ),
                        )
                        conn.commit()

                    except BaseException:
                        conn.rollback()
                        raise
                    finally:
                        conn.close()
        finally:
            # Joining occurs outside _state_lock.
            try:
                if (
                    self._renew_thread is not None
                    and self._renew_thread is not threading.current_thread()
                ):
                    self._renew_thread.join(timeout=1.0)
            finally:
                self.release_flock()

    def __enter__(self):
        if not self.acquire():
            raise BlockingIOError("account reconciliation lease is held")
        self.start_renewal()
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.release()
        return False
