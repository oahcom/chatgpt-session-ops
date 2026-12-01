from __future__ import annotations

import re
import sqlite3
import time
import uuid
from dataclasses import dataclass
from typing import Callable


_DEFAULT_LEASE_SECONDS = 45
_MIN_LEASE_SECONDS = 5
_MAX_LEASE_SECONDS = 300
_ACCOUNT_PATTERN = re.compile(r"acct[1-9][0-9]*\Z")


@dataclass(frozen=True)
class AccountLease:
    account: str
    owner_id: str
    lease_token: str
    generation: int
    lease_until: float


class AccountReconciliationLeases:
    """SQLite-backed per-account lease with monotonically increasing fencing."""

    def __init__(
        self,
        connect: Callable[[], sqlite3.Connection],
        *,
        owner_id: str | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if not callable(connect):
            raise TypeError("connect must be callable")
        if not callable(clock):
            raise TypeError("clock must be callable")

        self._connect = connect
        self._clock = clock
        self.owner_id = str(owner_id if owner_id is not None else uuid.uuid4())
        if not self.owner_id.strip():
            raise ValueError("owner_id must be non-empty")

    @staticmethod
    def _validate_account(account: str) -> str:
        if not isinstance(account, str) or not _ACCOUNT_PATTERN.fullmatch(account):
            raise ValueError("account must match acct[1-9][0-9]*")
        return account

    @staticmethod
    def _validate_duration(lease_seconds: int | float) -> float:
        if (
            isinstance(lease_seconds, bool)
            or not isinstance(lease_seconds, (int, float))
            or not float(lease_seconds).is_integer()
            or not _MIN_LEASE_SECONDS <= lease_seconds <= _MAX_LEASE_SECONDS
        ):
            raise ValueError(
                f"lease_seconds must be an integer between "
                f"{_MIN_LEASE_SECONDS} and {_MAX_LEASE_SECONDS}"
            )
        return float(lease_seconds)

    def _transaction(self, operation):
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            result = operation(conn)
            conn.commit()
            return result
        except BaseException:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def install(self) -> None:
        def create(conn):
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS chatgpt_reconcile_leases (
                    account TEXT PRIMARY KEY,
                    owner_id TEXT NOT NULL,
                    lease_token TEXT NOT NULL,
                    generation INTEGER NOT NULL CHECK(generation > 0),
                    lease_until REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS
                    idx_chatgpt_reconcile_leases_expiry
                ON chatgpt_reconcile_leases(lease_until)
                """
            )

        self._transaction(create)

    def acquire(
        self,
        account: str,
        lease_seconds: int | float = _DEFAULT_LEASE_SECONDS,
    ) -> AccountLease | None:
        account = self._validate_account(account)
        duration = self._validate_duration(lease_seconds)
        now = float(self._clock())
        lease_until = now + duration
        token = str(uuid.uuid4())

        def acquire_in_transaction(conn):
            row = conn.execute(
                """
                SELECT owner_id, lease_token, generation, lease_until
                FROM chatgpt_reconcile_leases
                WHERE account=?
                """,
                (account,),
            ).fetchone()

            if row is not None and float(row["lease_until"]) > now:
                return None

            generation = int(row["generation"]) + 1 if row else 1
            conn.execute(
                """
                INSERT INTO chatgpt_reconcile_leases (
                    account, owner_id, lease_token, generation,
                    lease_until, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(account) DO UPDATE SET
                    owner_id=excluded.owner_id,
                    lease_token=excluded.lease_token,
                    generation=excluded.generation,
                    lease_until=excluded.lease_until,
                    updated_at=excluded.updated_at
                """,
                (
                    account,
                    self.owner_id,
                    token,
                    generation,
                    lease_until,
                    now,
                ),
            )
            return AccountLease(
                account=account,
                owner_id=self.owner_id,
                lease_token=token,
                generation=generation,
                lease_until=lease_until,
            )

        return self._transaction(acquire_in_transaction)

    @staticmethod
    def _identity(lease: AccountLease) -> tuple:
        if not isinstance(lease, AccountLease):
            raise TypeError("lease must be an AccountLease")
        return (
            lease.account,
            lease.owner_id,
            lease.lease_token,
            lease.generation,
        )

    def renew(
        self,
        lease: AccountLease,
        lease_seconds: int | float = _DEFAULT_LEASE_SECONDS,
    ) -> AccountLease | None:
        account, owner_id, token, generation = self._identity(lease)
        duration = self._validate_duration(lease_seconds)
        now = float(self._clock())
        lease_until = now + duration

        def renew_in_transaction(conn):
            cur = conn.execute(
                """
                UPDATE chatgpt_reconcile_leases
                SET lease_until=?, updated_at=?
                WHERE account=?
                  AND owner_id=?
                  AND lease_token=?
                  AND generation=?
                  AND lease_until>?
                """,
                (
                    lease_until,
                    now,
                    account,
                    owner_id,
                    token,
                    generation,
                    now,
                ),
            )
            if cur.rowcount != 1:
                return None
            return AccountLease(
                account=account,
                owner_id=owner_id,
                lease_token=token,
                generation=generation,
                lease_until=lease_until,
            )

        return self._transaction(renew_in_transaction)

    def is_current(self, lease: AccountLease) -> bool:
        account, owner_id, token, generation = self._identity(lease)
        now = float(self._clock())

        def check(conn):
            row = conn.execute(
                """
                SELECT 1
                FROM chatgpt_reconcile_leases
                WHERE account=?
                  AND owner_id=?
                  AND lease_token=?
                  AND generation=?
                  AND lease_until>?
                """,
                (account, owner_id, token, generation, now),
            ).fetchone()
            return row is not None

        return bool(self._transaction(check))

    def release(self, lease: AccountLease) -> bool:
        account, owner_id, token, generation = self._identity(lease)
        now = float(self._clock())

        def release_in_transaction(conn):
            cur = conn.execute(
                """
                UPDATE chatgpt_reconcile_leases
                SET lease_until=0, updated_at=?
                WHERE account=?
                  AND owner_id=?
                  AND lease_token=?
                  AND generation=?
                  AND lease_until>?
                """,
                (now, account, owner_id, token, generation, now),
            )
            return cur.rowcount == 1

        return bool(self._transaction(release_in_transaction))
