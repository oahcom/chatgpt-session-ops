"""Transactional session retirement and rotation operations."""

from __future__ import annotations

import sqlite3
import uuid
from typing import Any, Dict, Optional

from src.session_ops.authority import (
    AuthorityError,
    NotAuthorized,
    Principal,
    SessionRetired,
    _NO_OPERATION_RECEIPT,
    _utc_now,
)


class RotationInProgress(AuthorityError):
    """A WorkItem already has an active rotation."""

    error_code = "ROTATION_IN_PROGRESS"


class RotationTerminal(AuthorityError):
    """A terminal rotation cannot be changed."""

    error_code = "ROTATION_TERMINAL"


_ACTIVE_STATUSES = (
    "PREPARING",
    "SESSION_CREATED",
    "LINKED",
    "LINKED_RETIRE_PENDING",
)

_TERMINAL_STATUSES = ("COMPLETED", "FAILED")

_TRANSITIONS = {
    "PREPARING": frozenset(("SESSION_CREATED", "FAILED")),
    "SESSION_CREATED": frozenset(("LINKED", "FAILED")),
    "LINKED": frozenset(("LINKED_RETIRE_PENDING", "FAILED")),
    "LINKED_RETIRE_PENDING": frozenset(("COMPLETED", "FAILED")),
    "COMPLETED": frozenset(),
    "FAILED": frozenset(),
}


class SessionRetirementService:
    """Session retirement and rotation operations backed by SecureWorkItemStore."""

    def __init__(self, store: Any):
        if store is None:
            raise ValueError("SecureWorkItemStore is required")
        self.store = store

    def _connect(self) -> sqlite3.Connection:
        return self.store._connect()

    @staticmethod
    def _require_uuid4(value: str, field_name: str) -> str:
        if not isinstance(value, str):
            raise AuthorityError("%s must be a UUIDv4" % field_name)
        try:
            parsed = uuid.UUID(value)
        except (ValueError, AttributeError, TypeError) as exc:
            raise AuthorityError("%s must be a UUIDv4" % field_name) from exc
        if parsed.version != 4 or str(parsed) != value:
            raise AuthorityError("%s must be a canonical UUIDv4" % field_name)
        return value

    @staticmethod
    def _row_dict(row: sqlite3.Row) -> Dict[str, Any]:
        return {key: row[key] for key in row.keys()}

    def _require_owner(
        self,
        conn: sqlite3.Connection,
        principal: Principal,
        work_item_id: str,
    ) -> None:
        self.store._require_owner(conn, principal, work_item_id)

    def _validate_retire_session_args(
        self,
        session_id: str,
        successor_session_id: str,
        expected_link_id: str,
        state_pack_id: str,
        rotation_id: str,
    ) -> Dict[str, str]:
        if not isinstance(session_id, str) or not session_id:
            raise AuthorityError("session_id is required")
        if not isinstance(successor_session_id, str) or not successor_session_id:
            raise AuthorityError("successor_session_id is required")
        if session_id == successor_session_id:
            raise AuthorityError("source and successor sessions must differ")
        if not isinstance(expected_link_id, str) or not expected_link_id:
            raise AuthorityError("expected_link_id is required")
        if not isinstance(state_pack_id, str) or not state_pack_id:
            raise AuthorityError("state_pack_id is required")
        self._require_uuid4(rotation_id, "rotation_id")
        return {
            "session_id": session_id,
            "expected_link_id": expected_link_id,
            "successor_session_id": successor_session_id,
            "state_pack_id": state_pack_id,
            "rotation_id": rotation_id,
        }

    def _insert_retirement_and_unlink(
        self,
        conn: sqlite3.Connection,
        principal: Principal,
        *,
        session_id: str,
        work_item_id: str,
        expected_link_id: str,
        successor_session_id: str,
        state_pack_id: str,
        rotation_id: str,
        idempotency_key: Optional[str],
    ) -> Dict[str, Any]:
        now = _utc_now()
        conn.execute(
            """
            INSERT INTO session_retirements (
                session_id,
                work_item_id,
                retired_at,
                reason,
                successor_session_id,
                state_pack_id,
                rotation_id
            )
            VALUES (?, ?, ?, 'session_rotation', ?, ?, ?)
            """,
            (
                session_id,
                work_item_id,
                now,
                successor_session_id,
                state_pack_id,
                rotation_id,
            ),
        )
        changed = conn.execute(
            """
            UPDATE session_links
            SET unlinked_at = ?
            WHERE session_id = ?
              AND link_id = ?
              AND work_item_id = ?
              AND unlinked_at IS NULL
            """,
            (now, session_id, expected_link_id, work_item_id),
        ).rowcount
        if changed != 1:
            raise AuthorityError("source active link changed during retirement")

        self.store._audit(
            conn,
            principal,
            "session.rotate_retire",
            work_item_id=work_item_id,
            session_id=session_id,
            link_id=expected_link_id,
            request_id=rotation_id,
        )
        result = {
            "session_id": session_id,
            "work_item_id": work_item_id,
            "successor_session_id": successor_session_id,
            "state_pack_id": state_pack_id,
            "rotation_id": rotation_id,
            "retired_at": now,
            "status": "retired",
        }
        self.store._operation_complete(
            conn,
            principal,
            "session.rotate_retire",
            idempotency_key,
            result,
        )
        return result

    def retire_session(
        self,
        principal: Principal,
        session_id: str,
        *,
        expected_link_id: str,
        successor_session_id: str,
        state_pack_id: str,
        rotation_id: str,
        idempotency_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Atomically retire a source session after its successor is linked."""
        arguments = self._validate_retire_session_args(
            session_id,
            successor_session_id,
            expected_link_id,
            state_pack_id,
            rotation_id,
        )

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")

            source = conn.execute(
                """
                SELECT link_id, work_item_id
                FROM session_links
                WHERE session_id = ? AND unlinked_at IS NULL
                """,
                (session_id,),
            ).fetchone()

            retired = conn.execute(
                """
                SELECT work_item_id, successor_session_id, rotation_id
                FROM session_retirements
                WHERE session_id = ?
                """,
                (session_id,),
            ).fetchone()

            if source is not None:
                work_item_id = source["work_item_id"]
            elif retired is not None:
                work_item_id = retired["work_item_id"]
            else:
                raise NotAuthorized("session is not visible")

            self._require_owner(conn, principal, work_item_id)

            receipt = self.store._operation_begin(
                conn,
                principal,
                "session.rotate_retire",
                idempotency_key,
                arguments,
            )
            if receipt is not _NO_OPERATION_RECEIPT:
                conn.execute("COMMIT")
                return receipt

            if retired is not None:
                raise SessionRetired("source session has already been retired")

            if source is None or source["link_id"] != expected_link_id:
                raise AuthorityError(
                    "source active link does not match expected_link_id"
                )

            successor = conn.execute(
                """
                SELECT link_id, work_item_id
                FROM session_links
                WHERE session_id = ? AND unlinked_at IS NULL
                """,
                (successor_session_id,),
            ).fetchone()
            if successor is None or successor["work_item_id"] != work_item_id:
                raise AuthorityError(
                    "successor must have an active link to the same WorkItem"
                )

            result = self._insert_retirement_and_unlink(
                conn,
                principal,
                session_id=session_id,
                work_item_id=work_item_id,
                expected_link_id=expected_link_id,
                successor_session_id=successor_session_id,
                state_pack_id=state_pack_id,
                rotation_id=rotation_id,
                idempotency_key=idempotency_key,
            )
            conn.execute("COMMIT")
            return result
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def assert_session_deliverable(
        self,
        principal: Principal,
        session_id: str,
    ) -> Dict[str, Any]:
        """Return active, retired, or anti-enumerating unknown status."""
        if not isinstance(session_id, str) or not session_id:
            raise AuthorityError("session_id is required")

        conn = self._connect()
        try:
            conn.execute("BEGIN")

            retirement = conn.execute(
                """
                SELECT work_item_id
                FROM session_retirements
                WHERE session_id = ?
                """,
                (session_id,),
            ).fetchone()

            if retirement is not None:
                try:
                    self._require_owner(conn, principal, retirement["work_item_id"])
                except NotAuthorized:
                    conn.execute("COMMIT")
                    return {
                        "allowed": False,
                        "session_id": session_id,
                        "status": "unknown",
                        "work_item_id": None,
                        "error": "SESSION_OWNERSHIP_UNKNOWN",
                    }
                conn.execute("COMMIT")
                return {
                    "allowed": False,
                    "session_id": session_id,
                    "status": "retired",
                    "work_item_id": retirement["work_item_id"],
                    "error": "SESSION_RETIRED",
                }

            active = conn.execute(
                """
                SELECT s.work_item_id
                FROM session_links AS s
                JOIN work_items AS w ON w.work_item_id = s.work_item_id
                WHERE s.session_id = ?
                  AND s.unlinked_at IS NULL
                  AND w.status NOT IN ('completed', 'cancelled')
                """,
                (session_id,),
            ).fetchone()

            if active is None:
                conn.execute("COMMIT")
                return {
                    "allowed": False,
                    "session_id": session_id,
                    "status": "unknown",
                    "work_item_id": None,
                    "error": "SESSION_OWNERSHIP_UNKNOWN",
                }

            try:
                self._require_owner(conn, principal, active["work_item_id"])
            except NotAuthorized:
                conn.execute("COMMIT")
                return {
                    "allowed": False,
                    "session_id": session_id,
                    "status": "unknown",
                    "work_item_id": None,
                    "error": "SESSION_OWNERSHIP_UNKNOWN",
                }

            conn.execute("COMMIT")
            return {
                "allowed": True,
                "session_id": session_id,
                "status": "active",
                "work_item_id": active["work_item_id"],
                "error": None,
            }
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def begin_session_rotation(
        self,
        principal: Principal,
        work_item_id: str,
        source_session_id: str,
        state_pack_id: str,
        state_pack_hash: str,
    ) -> Dict[str, Any]:
        """Create or return the active rotation for a source and state pack."""
        if not isinstance(state_pack_id, str) or not state_pack_id:
            raise AuthorityError("state_pack_id is required")
        if (
            not isinstance(state_pack_hash, str)
            or len(state_pack_hash) != 64
            or any(char not in "0123456789abcdef" for char in state_pack_hash)
        ):
            raise AuthorityError("state_pack_hash must be a lowercase SHA-256 digest")

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._require_owner(conn, principal, work_item_id)

            existing = conn.execute(
                """
                SELECT *
                FROM session_rotation_runs
                WHERE work_item_id = ?
                  AND source_session_id = ?
                  AND state_pack_id = ?
                  AND status IN (
                      'PREPARING',
                      'SESSION_CREATED',
                      'LINKED',
                      'LINKED_RETIRE_PENDING'
                  )
                ORDER BY created_at
                LIMIT 1
                """,
                (work_item_id, source_session_id, state_pack_id),
            ).fetchone()
            if existing is not None:
                if existing["state_pack_hash"] != state_pack_hash:
                    raise RotationInProgress(
                        "active rotation exists with a different state pack hash"
                    )
                result = self._row_dict(existing)
                conn.execute("COMMIT")
                return result

            source = conn.execute(
                """
                SELECT 1
                FROM session_links
                WHERE session_id = ?
                  AND work_item_id = ?
                  AND unlinked_at IS NULL
                """,
                (source_session_id, work_item_id),
            ).fetchone()
            if source is None:
                raise AuthorityError(
                    "source session is not actively linked to this WorkItem"
                )

            rotation_id = str(uuid.uuid4())
            now = _utc_now()
            try:
                conn.execute(
                    """
                    INSERT INTO session_rotation_runs (
                        rotation_id,
                        work_item_id,
                        source_session_id,
                        successor_session_id,
                        state_pack_id,
                        state_pack_hash,
                        status,
                        error_code,
                        created_at,
                        updated_at
                    )
                    VALUES (?, ?, ?, NULL, ?, ?, 'PREPARING', NULL, ?, ?)
                    """,
                    (
                        rotation_id,
                        work_item_id,
                        source_session_id,
                        state_pack_id,
                        state_pack_hash,
                        now,
                        now,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise RotationInProgress(
                    "another session rotation is already active for this WorkItem"
                ) from exc

            row = conn.execute(
                "SELECT * FROM session_rotation_runs WHERE rotation_id = ?",
                (rotation_id,),
            ).fetchone()
            result = self._row_dict(row)
            conn.execute("COMMIT")
            return result
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def _validate_advance_rotation_args(
        self,
        rotation_id: str,
        status: str,
        successor_session_id: Optional[str],
        error_code: Optional[str],
    ) -> None:
        self._require_uuid4(rotation_id, "rotation_id")
        if status not in _TRANSITIONS:
            raise AuthorityError("invalid session rotation status")
        if successor_session_id is not None and (
            not isinstance(successor_session_id, str) or not successor_session_id
        ):
            raise AuthorityError("successor_session_id must be non-empty text")
        if error_code is not None and (
            not isinstance(error_code, str) or not error_code
        ):
            raise AuthorityError("error_code must be non-empty text")

    @staticmethod
    def _resolve_rotation_successor(
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        status: str,
        successor_session_id: Optional[str],
    ) -> Optional[str]:
        if status not in ("LINKED", "LINKED_RETIRE_PENDING", "COMPLETED"):
            return successor_session_id
        successor = successor_session_id or row["successor_session_id"]
        if not successor:
            raise AuthorityError(
                "successor_session_id is required for this transition"
            )
        successor_link = conn.execute(
            """
            SELECT 1
            FROM session_links
            WHERE session_id = ?
              AND work_item_id = ?
              AND unlinked_at IS NULL
            """,
            (successor, row["work_item_id"]),
        ).fetchone()
        if successor_link is None:
            raise AuthorityError(
                "successor must be actively linked to the rotation WorkItem"
            )
        return successor

    def _apply_rotation_update(
        self,
        conn: sqlite3.Connection,
        rotation_id: str,
        current: str,
        status: str,
        successor_session_id: Optional[str],
        error_code: Optional[str],
    ) -> Dict[str, Any]:
        now = _utc_now()
        try:
            changed = conn.execute(
                """
                UPDATE session_rotation_runs
                SET status = ?,
                    successor_session_id = COALESCE(?, successor_session_id),
                    error_code = ?,
                    updated_at = ?
                WHERE rotation_id = ? AND status = ?
                """,
                (
                    status,
                    successor_session_id,
                    error_code,
                    now,
                    rotation_id,
                    current,
                ),
            ).rowcount
        except sqlite3.IntegrityError as exc:
            raise AuthorityError(
                "session rotation update violated a database constraint"
            ) from exc

        if changed != 1:
            latest = conn.execute(
                "SELECT status FROM session_rotation_runs WHERE rotation_id = ?",
                (rotation_id,),
            ).fetchone()
            if latest is not None and latest["status"] in _TERMINAL_STATUSES:
                raise RotationTerminal("terminal session rotation cannot be changed")
            raise RotationInProgress("session rotation changed concurrently")

        updated = conn.execute(
            "SELECT * FROM session_rotation_runs WHERE rotation_id = ?",
            (rotation_id,),
        ).fetchone()
        return self._row_dict(updated)

    def advance_session_rotation(
        self,
        principal: Principal,
        rotation_id: str,
        *,
        status: str,
        successor_session_id: Optional[str] = None,
        error_code: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Advance a rotation along its monotonic state machine."""
        self._validate_advance_rotation_args(
            rotation_id, status, successor_session_id, error_code
        )

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM session_rotation_runs WHERE rotation_id = ?",
                (rotation_id,),
            ).fetchone()
            if row is None:
                raise NotAuthorized("rotation is not visible")
            self._require_owner(conn, principal, row["work_item_id"])

            current = row["status"]
            if current in _TERMINAL_STATUSES:
                if status == current:
                    result = self._row_dict(row)
                    conn.execute("COMMIT")
                    return result
                raise RotationTerminal("terminal session rotation cannot be changed")

            if status not in _TRANSITIONS[current]:
                raise AuthorityError(
                    "invalid session rotation transition: %s -> %s"
                    % (current, status)
                )

            successor_session_id = self._resolve_rotation_successor(
                conn, row, status, successor_session_id
            )
            result = self._apply_rotation_update(
                conn,
                rotation_id,
                current,
                status,
                successor_session_id,
                error_code,
            )
            conn.execute("COMMIT")
            return result
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def get_rotation_run(
        self,
        principal: Principal,
        rotation_id: str,
    ) -> Dict[str, Any]:
        """Return a rotation run only to its WorkItem owner."""
        self._require_uuid4(rotation_id, "rotation_id")
        conn = self._connect()
        try:
            conn.execute("BEGIN")
            row = conn.execute(
                "SELECT * FROM session_rotation_runs WHERE rotation_id = ?",
                (rotation_id,),
            ).fetchone()
            if row is None:
                raise NotAuthorized("rotation is not visible")
            self._require_owner(conn, principal, row["work_item_id"])
            result = self._row_dict(row)
            conn.execute("COMMIT")
            return result
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
