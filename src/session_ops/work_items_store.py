"""Work item persistence and WorkItemStore implementation."""

from __future__ import annotations
import re
import os
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
from src.session_ops.github_issue_ref import (
    GitHubIssueRef,
    validate_github_issue_ref,
)
from src.session_ops.sqlite_security import prepare_private_sqlite_path, secure_sqlite_artifacts

from src.session_ops.work_items_schema import (
    ALLOWED_TRANSITIONS,
    CONVERSATION_ID_RE,
    CREATABLE_WORK_ITEM_KINDS,
    DDL,
    DEFAULT_DATABASE_PATH,
    DuplicateGitHubIssueRef,
    InvalidSessionId,
    InvalidTransition,
    InvalidWorkItemId,
    InvalidWorkItemKind,
    STATUSES,
    SessionAlreadyLinked,
    SessionLink,
    TERMINAL_STATUSES,
    WORK_ITEM_ID_PREFIX,
    WORK_ITEM_KINDS,
    WorkItem,
    WorkItemError,
    WorkItemKind,
    WorkItemNotFound,
    WorkItemStatus,
    _normalize_issue_ref,
    _row_to_work_item,
    _utc_now,
    new_work_item_id,
    validate_session_id,
    validate_work_item_id,
    validate_work_item_text,
)

class WorkItemStore:
    def __init__(self, database_path: Path) -> None:
        raw_path = str(database_path)
        self.database_path = (
            Path(":memory:")
            if raw_path == ":memory:"
            else Path(os.path.abspath(os.path.expanduser(raw_path)))
        )

    def _connect(self) -> sqlite3.Connection:
        from src.session_ops import sqlite_security as s
        prepare_private_sqlite_path(self.database_path)
        conn = sqlite3.connect(str(self.database_path), isolation_level=None, timeout=s.sqlite_connect_timeout_seconds())
        try:
            conn.row_factory = sqlite3.Row
            s.apply_sqlite_connection_pragmas(conn)
            secure_sqlite_artifacts(self.database_path)
            return conn
        except BaseException:
            conn.close()
            raise

    def initialize(self) -> None:
        from src.session_ops import sqlite_security as s
        s.run_with_sqlite_lock_retry(self._initialize_once)

    def _initialize_once(self) -> None:
        conn = self._connect()
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            # The one-time WAL transition may create sidecar files.
            secure_sqlite_artifacts(self.database_path)
            # executescript() establishes the base tables and existing
            # indexes/triggers. The GitHub Issue index is deliberately created
            # only after the migration below, because an older deployed
            # work_items table does not yet have the columns it indexes.
            conn.executescript(DDL)

            conn.execute("BEGIN IMMEDIATE")
            try:
                columns = {
                    row["name"]
                    for row in conn.execute(
                        "PRAGMA table_info(work_items)"
                    ).fetchall()
                }

                # SQLite cannot add a NOT NULL column without a non-NULL
                # default to a populated table. These columns intentionally
                # remain nullable at the column level; the table CHECK on
                # newly created databases and application writes enforce the
                # linked/legacy_unlinked shape.
                migrations = (
                    (
                        "github_repository_full_name",
                        "ALTER TABLE work_items"
                        " ADD COLUMN github_repository_full_name TEXT",
                    ),
                    (
                        "github_issue_number",
                        "ALTER TABLE work_items"
                        " ADD COLUMN github_issue_number INTEGER",
                    ),
                    (
                        "github_issue_url",
                        "ALTER TABLE work_items"
                        " ADD COLUMN github_issue_url TEXT",
                    ),
                    (
                        "github_ref_state",
                        "ALTER TABLE work_items"
                        " ADD COLUMN github_ref_state TEXT"
                        " NOT NULL DEFAULT 'legacy_unlinked'"
                        " CHECK (github_ref_state IN"
                        " ('linked', 'legacy_unlinked'))",
                    ),
                    (
                        "kind",
                        "ALTER TABLE work_items"
                        " ADD COLUMN kind TEXT NOT NULL"
                        " DEFAULT 'legacy_unclassified'"
                        " CHECK (kind IN"
                        " ('development', 'operational',"
                        " 'legacy_unclassified'))",
                    ),
                    (
                        "title",
                        "ALTER TABLE work_items ADD COLUMN title TEXT",
                    ),
                    (
                        "summary",
                        "ALTER TABLE work_items ADD COLUMN summary TEXT",
                    ),
                )

                for column_name, statement in migrations:
                    if column_name not in columns:
                        conn.execute(statement)

                conn.execute(
                    "UPDATE work_items"
                    " SET kind = 'legacy_unclassified'"
                    " WHERE kind IS NULL"
                )

                malformed_kind = conn.execute(
                    """
                    SELECT work_item_id
                    FROM work_items
                    WHERE kind NOT IN (
                        'development',
                        'operational',
                        'legacy_unclassified'
                    )
                    OR (
                        kind = 'development'
                        AND github_ref_state != 'linked'
                    )
                    LIMIT 1
                    """
                ).fetchone()
                if malformed_kind is not None:
                    raise WorkItemError(
                        "work_items contains an invalid kind or an "
                        "unlinked development WorkItem"
                    )

                # Existing rows are intentionally classified as
                # legacy_unlinked. No repository, Issue number, or URL is
                # inferred or fabricated for historical WorkItems.
                conn.execute(
                    "UPDATE work_items"
                    " SET github_ref_state = 'legacy_unlinked'"
                    " WHERE github_ref_state IS NULL"
                )

                # Validate any pre-existing rows before installing the
                # uniqueness constraint. Legacy rows must have no GitHub
                # reference; linked rows must have all fields and a positive
                # Issue number. Fail closed rather than silently repairing
                # potentially ambiguous data.
                malformed = conn.execute(
                    """
                    SELECT work_item_id
                    FROM work_items
                    WHERE NOT (
                        (
                            github_ref_state = 'legacy_unlinked'
                            AND github_repository_full_name IS NULL
                            AND github_issue_number IS NULL
                            AND github_issue_url IS NULL
                        )
                        OR
                        (
                            github_ref_state = 'linked'
                            AND github_repository_full_name IS NOT NULL
                            AND github_issue_number IS NOT NULL
                            AND github_issue_url IS NOT NULL
                            AND github_issue_number > 0
                        )
                    )
                    LIMIT 1
                    """
                ).fetchone()
                if malformed is not None:
                    raise WorkItemError(
                        "invalid GitHub Issue reference state on WorkItem %s"
                        % malformed["work_item_id"]
                    )

                conn.execute(
                    """
                    CREATE UNIQUE INDEX IF NOT EXISTS
                        ux_work_items_github_issue
                    ON work_items(
                        github_repository_full_name,
                        github_issue_number
                    )
                    WHERE github_ref_state = 'linked'
                    """
                )
                conn.execute(
                    """
                    CREATE TRIGGER IF NOT EXISTS
                        trg_work_items_github_ref_insert
                    BEFORE INSERT ON work_items
                    WHEN NOT (
                        (
                            NEW.github_ref_state IS 'legacy_unlinked'
                            AND NEW.github_repository_full_name IS NULL
                            AND NEW.github_issue_number IS NULL
                            AND NEW.github_issue_url IS NULL
                        )
                        OR
                        (
                            NEW.github_ref_state IS 'linked'
                            AND NEW.github_repository_full_name IS NOT NULL
                            AND NEW.github_issue_number IS NOT NULL
                            AND NEW.github_issue_url IS NOT NULL
                            AND NEW.github_issue_number > 0
                        )
                    )
                    BEGIN
                        SELECT RAISE(
                            ABORT,
                            'work_items github ref shape is invalid'
                        );
                    END
                    """
                )
                conn.execute(
                    """
                    CREATE TRIGGER IF NOT EXISTS
                        trg_work_items_github_ref_update
                    BEFORE UPDATE OF
                        github_repository_full_name,
                        github_issue_number,
                        github_issue_url,
                        github_ref_state
                    ON work_items
                    WHEN NOT (
                        (
                            NEW.github_ref_state IS 'legacy_unlinked'
                            AND NEW.github_repository_full_name IS NULL
                            AND NEW.github_issue_number IS NULL
                            AND NEW.github_issue_url IS NULL
                        )
                        OR
                        (
                            NEW.github_ref_state IS 'linked'
                            AND NEW.github_repository_full_name IS NOT NULL
                            AND NEW.github_issue_number IS NOT NULL
                            AND NEW.github_issue_url IS NOT NULL
                            AND NEW.github_issue_number > 0
                        )
                    )
                    BEGIN
                        SELECT RAISE(
                            ABORT,
                            'work_items github ref shape is invalid'
                        );
                    END
                    """
                )
                conn.execute(
                    """
                    CREATE TRIGGER IF NOT EXISTS
                        trg_work_items_primary_issue_immutable
                    BEFORE UPDATE OF
                        kind,
                        github_repository_full_name,
                        github_issue_number,
                        github_issue_url,
                        github_ref_state
                    ON work_items
                    BEGIN
                        SELECT RAISE(
                            ABORT,
                            'work_items primary issue ref and kind are immutable'
                        );
                    END
                    """
                )
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
        finally:
            conn.close()

    def create_work_item(
        self,
        issue_ref: GitHubIssueRef | None = None,
        *,
        kind: str | None = None,
        title: str | None = None,
        summary: str | None = None,
    ) -> WorkItem:
        normalized_ref = _normalize_issue_ref(issue_ref)
        title = validate_work_item_text(title, "title", 120)
        summary = validate_work_item_text(summary, "summary", 500)
        resolved_kind = (
            kind
            if kind is not None
            else ("development" if normalized_ref is not None else "operational")
        )
        if resolved_kind not in CREATABLE_WORK_ITEM_KINDS:
            raise InvalidWorkItemKind(
                f"WorkItem kind must be one of {CREATABLE_WORK_ITEM_KINDS}"
            )
        if resolved_kind == "development" and normalized_ref is None:
            raise InvalidWorkItemKind(
                "development WorkItems require a linked GitHub Issue"
            )
        work_item_id = new_work_item_id()
        now = _utc_now()

        if normalized_ref is None:
            repository_full_name = None
            issue_number = None
            issue_url = None
            github_ref_state = "legacy_unlinked"
        else:
            repository_full_name = normalized_ref.repository_full_name
            issue_number = normalized_ref.issue_number
            issue_url = normalized_ref.issue_url
            github_ref_state = "linked"

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                try:
                    conn.execute(
                        """
                        INSERT INTO work_items (
                            work_item_id,
                            status,
                            created_at,
                            updated_at,
                            github_repository_full_name,
                            github_issue_number,
                            github_issue_url,
                            github_ref_state,
                            kind,
                            title,
                            summary
                        )
                        VALUES (?, 'active', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            work_item_id,
                            now,
                            now,
                            repository_full_name,
                            issue_number,
                            issue_url,
                            github_ref_state,
                            resolved_kind,
                            title,
                            summary,
                        ),
                    )
                except sqlite3.IntegrityError as exc:
                    message = str(exc)
                    if (
                        normalized_ref is not None
                        and (
                            "ux_work_items_github_issue" in message
                            or "UNIQUE constraint failed: "
                            "work_items.github_repository_full_name, "
                            "work_items.github_issue_number" in message
                        )
                    ):
                        raise DuplicateGitHubIssueRef(
                            "GitHub Issue %s#%s is already linked to a WorkItem"
                            % (
                                normalized_ref.repository_full_name,
                                normalized_ref.issue_number,
                            )
                        ) from exc
                    raise
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
        finally:
            conn.close()

        return WorkItem(
            work_item_id=work_item_id,
            status="active",
            created_at=now,
            updated_at=now,
            github_issue_ref=normalized_ref,
            github_ref_state=github_ref_state,
            kind=resolved_kind,
            title=title,
            summary=summary,
        )

    def get_work_item(self, work_item_id: str) -> WorkItem | None:
        conn = self._connect()
        try:
            row = conn.execute(
                """
                SELECT
                    work_item_id,
                    status,
                    created_at,
                    updated_at,
                    github_repository_full_name,
                    github_issue_number,
                    github_issue_url,
                    github_ref_state,
                    kind,
                    title,
                    summary
                FROM work_items
                WHERE work_item_id = ?
                """,
                (work_item_id,),
            ).fetchone()
        finally:
            conn.close()
        return _row_to_work_item(row)

    def set_status(
        self,
        work_item_id: str,
        status: WorkItemStatus | None = None,
        *,
        title: str | None = None,
        summary: str | None = None,
    ) -> WorkItem:
        validate_work_item_id(work_item_id)
        title = validate_work_item_text(title, "title", 120)
        summary = validate_work_item_text(summary, "summary", 500)
        if status is None and title is None and summary is None:
            raise ValueError("at least one of status, title, or summary is required")
        if status is not None and status not in STATUSES:
            raise InvalidTransition("unknown status: %r" % (status,))
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT status FROM work_items WHERE work_item_id = ?",
                    (work_item_id,),
                ).fetchone()
                if row is None:
                    raise WorkItemNotFound(
                        "unknown work item: %s" % work_item_id
                    )
                current = row["status"]
                if current in TERMINAL_STATUSES:
                    if status is not None and current != status:
                        raise InvalidTransition(
                            "terminal work item %s cannot transition to %s"
                            % (work_item_id, status)
                        )
                    if title is not None or summary is not None:
                        raise InvalidTransition(
                            "terminal work item %s cannot be updated" % work_item_id
                        )
                    if status == current:
                        stored = self._select_work_item(conn, work_item_id)
                        conn.execute("COMMIT")
                        return stored
                if status is not None and current != status:
                    conn.execute(
                        "UPDATE work_items SET status = ? WHERE work_item_id = ?",
                        (status, work_item_id),
                    )
                if title is not None or summary is not None or (
                    status is not None and current != status
                ):
                    conn.execute(
                        """
                        UPDATE work_items
                        SET title = COALESCE(?, title),
                            summary = COALESCE(?, summary),
                            updated_at = ?
                        WHERE work_item_id = ?
                        """,
                        (title, summary, _utc_now(), work_item_id),
                    )
                stored = self._select_work_item(conn, work_item_id)
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
        finally:
            conn.close()
        return stored

    @staticmethod
    def _select_work_item(
        conn: sqlite3.Connection, work_item_id: str
    ) -> WorkItem:
        row = conn.execute(
            """
            SELECT
                work_item_id,
                status,
                created_at,
                updated_at,
                github_repository_full_name,
                github_issue_number,
                github_issue_url,
                github_ref_state,
                kind,
                title,
                summary
            FROM work_items
            WHERE work_item_id = ?
            """,
            (work_item_id,),
        ).fetchone()
        stored = _row_to_work_item(row)
        if stored is None:
            raise WorkItemNotFound("unknown work item: %s" % work_item_id)
        return stored

    def link_session(self, session_id: str, work_item_id: str) -> SessionLink:
        validate_session_id(session_id)
        validate_work_item_id(work_item_id)
        link_id = "sl_" + str(uuid.uuid4())
        now = _utc_now()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT status FROM work_items WHERE work_item_id = ?",
                    (work_item_id,),
                ).fetchone()
                if row is None:
                    raise WorkItemNotFound(
                        "unknown work item: %s" % work_item_id
                    )
                if row["status"] in TERMINAL_STATUSES:
                    raise InvalidTransition(
                        "terminal work item %s cannot receive a session link"
                        % work_item_id
                    )
                active = conn.execute(
                    "SELECT link_id FROM session_links"
                    " WHERE session_id = ? AND unlinked_at IS NULL",
                    (session_id,),
                ).fetchone()
                if active is not None:
                    raise SessionAlreadyLinked(
                        "session %s already has an active work item link"
                        % session_id
                    )
                # No IntegrityError translation here. link_id is
                # "sl_" + uuid4() and its PRIMARY KEY collision has no
                # Python-level pre-check; with this handler removed such a
                # collision surfaces as a raw sqlite3.IntegrityError instead
                # of being misreported as "session already has an active work
                # item link". That is deliberate: an honest error beats a
                # wrong diagnosis. Every other constraint this INSERT can
                # violate is already covered by the checks above (the active
                # link UNIQUE predicate is pre-checked verbatim under the same
                # BEGIN IMMEDIATE write lock).
                conn.execute(
                    "INSERT INTO session_links"
                    " (link_id, session_id, work_item_id, linked_at,"
                    " unlinked_at) VALUES (?, ?, ?, ?, NULL)",
                    (link_id, session_id, work_item_id, now),
                )
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
        finally:
            conn.close()
        return SessionLink(
            link_id=link_id,
            session_id=session_id,
            work_item_id=work_item_id,
            linked_at=now,
            unlinked_at=None,
        )

    def unlink_session(self, session_id: str) -> SessionLink | None:
        validate_session_id(session_id)
        now = _utc_now()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT link_id, session_id, work_item_id, linked_at,"
                    " unlinked_at FROM session_links"
                    " WHERE session_id = ? AND unlinked_at IS NULL",
                    (session_id,),
                ).fetchone()
                if row is None:
                    conn.execute("COMMIT")
                    return None
                conn.execute(
                    "UPDATE session_links SET unlinked_at = ?"
                    " WHERE link_id = ? AND unlinked_at IS NULL",
                    (now, row["link_id"]),
                )
                updated = conn.execute(
                    "SELECT link_id, session_id, work_item_id, linked_at,"
                    " unlinked_at FROM session_links WHERE link_id = ?",
                    (row["link_id"],),
                ).fetchone()
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
        finally:
            conn.close()
        return SessionLink(
            link_id=updated["link_id"],
            session_id=updated["session_id"],
            work_item_id=updated["work_item_id"],
            linked_at=updated["linked_at"],
            unlinked_at=updated["unlinked_at"],
        )

    def get_active_link(self, session_id: str) -> SessionLink | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT link_id, session_id, work_item_id, linked_at,"
                " unlinked_at FROM session_links"
                " WHERE session_id = ? AND unlinked_at IS NULL",
                (session_id,),
            ).fetchone()
        finally:
            conn.close()
        return self._row_to_link(row)

    def list_sessions(
        self,
        work_item_id: str,
        *,
        include_unlinked: bool = False,
    ) -> list[SessionLink]:
        conn = self._connect()
        try:
            sql = (
                "SELECT link_id, session_id, work_item_id, linked_at,"
                " unlinked_at FROM session_links WHERE work_item_id = ?"
            )
            if not include_unlinked:
                sql += " AND unlinked_at IS NULL"
            sql += " ORDER BY linked_at, link_id"
            rows = conn.execute(sql, (work_item_id,)).fetchall()
        finally:
            conn.close()
        return [self._row_to_link(row) for row in rows if row is not None]

    @staticmethod
    def _row_to_link(row: sqlite3.Row | None) -> SessionLink | None:
        if row is None:
            return None
        return SessionLink(
            link_id=row["link_id"],
            session_id=row["session_id"],
            work_item_id=row["work_item_id"],
            linked_at=row["linked_at"],
            unlinked_at=row["unlinked_at"],
        )

__all__ = [
    'WorkItemStore',
]
