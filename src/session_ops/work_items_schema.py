"""Work item schema, types, validation, and serialization."""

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


WorkItemStatus = Literal["active", "paused", "completed", "cancelled"]
STATUSES: tuple[WorkItemStatus, ...] = (
    "active",
    "paused",
    "completed",
    "cancelled",
)
WorkItemKind = Literal["development", "operational", "legacy_unclassified"]
WORK_ITEM_KINDS: tuple[WorkItemKind, ...] = (
    "development",
    "operational",
    "legacy_unclassified",
)
CREATABLE_WORK_ITEM_KINDS: tuple[WorkItemKind, ...] = (
    "development",
    "operational",
)
TERMINAL_STATUSES: frozenset[str] = frozenset({"completed", "cancelled"})
ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "active": frozenset({"paused", "completed", "cancelled"}),
    "paused": frozenset({"active", "completed", "cancelled"}),
    "completed": frozenset(),
    "cancelled": frozenset(),
}
WORK_ITEM_ID_PREFIX = "wi_"
CONVERSATION_ID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
)
DEFAULT_DATABASE_PATH = (
    Path.home() / ".workbuddy" / "session-ops" / "work-items.sqlite3"
)
class WorkItemError(Exception):
    """Base class for WorkItem persistence errors."""
class InvalidWorkItemKind(WorkItemError):
    """WorkItem kind is invalid or cannot be used for creation."""
class InvalidWorkItemId(WorkItemError):
    """WorkItem ID is not wi_<canonical-lowercase-UUIDv4>."""
class InvalidSessionId(WorkItemError):
    """Session ID is not a canonical lowercase UUID."""
class WorkItemNotFound(WorkItemError):
    """No WorkItem exists for the given ID."""
class InvalidTransition(WorkItemError):
    """Requested status transition is not allowed."""
class SessionAlreadyLinked(WorkItemError):
    """Session already has an active WorkItem link."""
class DuplicateGitHubIssueRef(WorkItemError):
    """A GitHub Issue is already linked to another WorkItem."""
@dataclass(frozen=True)
class WorkItem:
    work_item_id: str
    status: WorkItemStatus
    created_at: str
    updated_at: str
    github_issue_ref: GitHubIssueRef | None = None
    github_ref_state: str = "legacy_unlinked"
    kind: WorkItemKind = "legacy_unclassified"
    title: str | None = None
    summary: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "title", validate_work_item_text(
            self.title, "title", 120
        ))
        object.__setattr__(self, "summary", validate_work_item_text(
            self.summary, "summary", 500
        ))
def validate_work_item_text(
    value: str | None, field: str, max_length: int
) -> str | None:
    """Normalize optional descriptive metadata without accepting blank text."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError("%s must be a string or None" % field)
    value = value.strip()
    if not value:
        raise ValueError("%s must not be blank" % field)
    if len(value) > max_length:
        raise ValueError("%s must be at most %d characters" % (field, max_length))
    return value
@dataclass(frozen=True)
class SessionLink:
    link_id: str
    session_id: str
    work_item_id: str
    linked_at: str
    unlinked_at: str | None
DDL = """
CREATE TABLE IF NOT EXISTS work_items (
    work_item_id TEXT PRIMARY KEY NOT NULL,
    status TEXT NOT NULL
        CHECK (
            status IN (
                'active',
                'paused',
                'completed',
                'cancelled'
            )
        ),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    github_repository_full_name TEXT,
    github_issue_number INTEGER,
    github_issue_url TEXT,
    github_ref_state TEXT NOT NULL DEFAULT 'legacy_unlinked'
        CHECK (github_ref_state IN ('linked', 'legacy_unlinked')),
    kind TEXT NOT NULL DEFAULT 'legacy_unclassified'
        CHECK (kind IN ('development', 'operational', 'legacy_unclassified')),
    title TEXT,
    summary TEXT,
    CHECK (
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
    ),
    CHECK (
        length(work_item_id) = 39
        AND substr(work_item_id, 1, 3) = 'wi_'
    )
);

CREATE TABLE IF NOT EXISTS session_links (
    link_id TEXT PRIMARY KEY NOT NULL,
    session_id TEXT NOT NULL
        CHECK (length(trim(session_id)) > 0),
    work_item_id TEXT NOT NULL,
    linked_at TEXT NOT NULL,
    unlinked_at TEXT,
    FOREIGN KEY (work_item_id)
        REFERENCES work_items(work_item_id)
        ON UPDATE RESTRICT
        ON DELETE RESTRICT,
    CHECK (
        unlinked_at IS NULL
        OR unlinked_at >= linked_at
    )
);

CREATE UNIQUE INDEX IF NOT EXISTS
    ux_session_links_one_active_work_item_per_session
ON session_links(session_id)
WHERE unlinked_at IS NULL;

CREATE INDEX IF NOT EXISTS
    ix_session_links_work_item_active
ON session_links(work_item_id, unlinked_at);

CREATE INDEX IF NOT EXISTS
    ix_session_links_session_history
ON session_links(session_id, linked_at);

CREATE INDEX IF NOT EXISTS
    ix_work_items_status_updated
ON work_items(status, updated_at);

CREATE TRIGGER IF NOT EXISTS
    trg_work_items_id_immutable
BEFORE UPDATE OF work_item_id ON work_items
BEGIN
    SELECT RAISE(ABORT, 'work_item_id is immutable');
END;

CREATE TRIGGER IF NOT EXISTS
    trg_session_links_identity_immutable
BEFORE UPDATE OF link_id, session_id, work_item_id, linked_at
ON session_links
BEGIN
    SELECT RAISE(ABORT, 'session link identity is immutable');
END;

CREATE TABLE IF NOT EXISTS session_retirements (
    session_id TEXT PRIMARY KEY NOT NULL,
    work_item_id TEXT NOT NULL,
    retired_at TEXT NOT NULL,
    reason TEXT NOT NULL
        CHECK (reason = 'session_rotation'),
    successor_session_id TEXT NOT NULL UNIQUE,
    state_pack_id TEXT NOT NULL,
    rotation_id TEXT NOT NULL UNIQUE,

    FOREIGN KEY (work_item_id)
        REFERENCES work_items(work_item_id)
        ON UPDATE RESTRICT
        ON DELETE RESTRICT,

    CHECK (session_id != successor_session_id)
);

CREATE INDEX IF NOT EXISTS
    ix_session_retirements_work_item
ON session_retirements(work_item_id, retired_at);

CREATE TABLE IF NOT EXISTS session_rotation_runs (
    rotation_id TEXT PRIMARY KEY NOT NULL
        CHECK (
            length(rotation_id) = 36
            AND substr(rotation_id, 9, 1) = '-'
            AND substr(rotation_id, 15, 1) = '4'
            AND substr(rotation_id, 20, 1) GLOB '[89ab]'
            AND substr(rotation_id, 24, 1) = '-'
        ),

    work_item_id TEXT NOT NULL,
    source_session_id TEXT NOT NULL,
    successor_session_id TEXT,

    state_pack_id TEXT NOT NULL,
    state_pack_hash TEXT NOT NULL,

    status TEXT NOT NULL
        CHECK (
            status IN (
                'PREPARING',
                'SESSION_CREATED',
                'LINKED',
                'LINKED_RETIRE_PENDING',
                'COMPLETED',
                'FAILED'
            )
        ),

    error_code TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,

    FOREIGN KEY (work_item_id)
        REFERENCES work_items(work_item_id)
        ON UPDATE RESTRICT
        ON DELETE RESTRICT
);

CREATE UNIQUE INDEX IF NOT EXISTS
    ux_session_rotation_runs_one_active_per_work_item
ON session_rotation_runs(work_item_id)
WHERE status IN (
    'PREPARING',
    'SESSION_CREATED',
    'LINKED',
    'LINKED_RETIRE_PENDING'
);

CREATE INDEX IF NOT EXISTS
    ix_session_rotation_runs_work_item
ON session_rotation_runs(work_item_id, created_at);

CREATE TRIGGER IF NOT EXISTS
    trg_session_retirement_immutable
BEFORE UPDATE ON session_retirements
BEGIN
    SELECT RAISE(ABORT, 'session retirement is immutable');
END;

CREATE TRIGGER IF NOT EXISTS
    trg_session_retirement_no_delete
BEFORE DELETE ON session_retirements
BEGIN
    SELECT RAISE(ABORT, 'session retirement cannot be deleted');
END;

CREATE TRIGGER IF NOT EXISTS
    trg_session_links_reject_retired_insert
BEFORE INSERT ON session_links
WHEN EXISTS (
    SELECT 1
    FROM session_retirements
    WHERE session_id = NEW.session_id
)
BEGIN
    SELECT RAISE(ABORT, 'SESSION_RETIRED');
END;

CREATE TRIGGER IF NOT EXISTS
    trg_session_rotation_runs_terminal_status_immutable
BEFORE UPDATE OF status ON session_rotation_runs
WHEN OLD.status IN ('COMPLETED', 'FAILED')
 AND NEW.status != OLD.status
BEGIN
    SELECT RAISE(ABORT, 'terminal session rotation status is immutable');
END;
"""
def new_work_item_id() -> str:
    return WORK_ITEM_ID_PREFIX + str(uuid.uuid4())
def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
def validate_work_item_id(work_item_id: str) -> str:
    """Validate wi_<canonical-lowercase-UUIDv4> and return it unchanged."""
    if not isinstance(work_item_id, str):
        raise InvalidWorkItemId("work_item_id must be a string")
    if not work_item_id.startswith(WORK_ITEM_ID_PREFIX):
        raise InvalidWorkItemId("work_item_id must start with 'wi_'")
    suffix = work_item_id[len(WORK_ITEM_ID_PREFIX):]
    try:
        parsed = uuid.UUID(suffix)
    except (ValueError, AttributeError, TypeError) as exc:
        raise InvalidWorkItemId("work_item_id suffix is not a UUID: %s" % exc)
    if parsed.version != 4:
        raise InvalidWorkItemId("work_item_id suffix is not a UUIDv4")
    if str(parsed) != suffix:
        raise InvalidWorkItemId("work_item_id suffix is not canonical lowercase")
    # No length check: a canonical UUID string is always 36 characters, so
    # "wi_" + suffix is always 39 and the branch could never fire.
    return work_item_id
def validate_session_id(session_id: str) -> str:
    """Validate a canonical lowercase UUID Session ID.

    Shares CONVERSATION_ID_RE with the secure authority layer
    (validate_conversation_id) so the raw store and the MCP boundary accept
    exactly the same strings; only the exception type differs per layer.
    """
    if not isinstance(session_id, str) or not CONVERSATION_ID_RE.fullmatch(
        session_id
    ):
        raise InvalidSessionId("session_id must be a canonical lowercase UUID")
    return session_id
def _normalize_issue_ref(
    issue_ref: GitHubIssueRef | None,
) -> GitHubIssueRef | None:
    """Validate and normalize an optional GitHub Issue reference.

    Raw-store callers may omit the reference for legacy compatibility. A
    supplied reference is reconstructed through the public parser so that
    persistence always uses the canonical repository name and URL.
    """
    if issue_ref is None:
        return None
    if not isinstance(issue_ref, GitHubIssueRef):
        raise TypeError("issue_ref must be a GitHubIssueRef or None")

    normalized = GitHubIssueRef.parse(
        issue_ref.repository_full_name,
        issue_ref.issue_number,
        issue_ref.issue_url,
    )
    # Keep the shared validator in the raw-store validation path. The parser
    # is responsible for constructing the canonical immutable value.
    validate_github_issue_ref(normalized)
    return normalized
def _row_to_work_item(row: sqlite3.Row | None) -> WorkItem | None:
    if row is None:
        return None

    repository_full_name = row["github_repository_full_name"]
    issue_number = row["github_issue_number"]
    issue_url = row["github_issue_url"]
    github_ref_state = row["github_ref_state"]

    issue_ref: GitHubIssueRef | None = None
    if github_ref_state == "linked":
        if (
            repository_full_name is None
            or issue_number is None
            or issue_url is None
        ):
            raise WorkItemError(
                "linked WorkItem has an incomplete GitHub Issue reference"
            )
        issue_ref = GitHubIssueRef.parse(
            repository_full_name,
            issue_number,
            issue_url,
        )
    elif github_ref_state != "legacy_unlinked":
        raise WorkItemError(
            "WorkItem has an unknown GitHub reference state: %r"
            % github_ref_state
        )

    return WorkItem(
        work_item_id=row["work_item_id"],
        status=row["status"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        github_issue_ref=issue_ref,
        github_ref_state=github_ref_state,
        kind=row["kind"],
        title=row["title"],
        summary=row["summary"],
    )

__all__ = [
    'ALLOWED_TRANSITIONS',
    'CONVERSATION_ID_RE',
    'CREATABLE_WORK_ITEM_KINDS',
    'DDL',
    'DEFAULT_DATABASE_PATH',
    'DuplicateGitHubIssueRef',
    'InvalidSessionId',
    'InvalidTransition',
    'InvalidWorkItemId',
    'InvalidWorkItemKind',
    'STATUSES',
    'SessionAlreadyLinked',
    'SessionLink',
    'TERMINAL_STATUSES',
    'WORK_ITEM_ID_PREFIX',
    'WORK_ITEM_KINDS',
    'WorkItem',
    'WorkItemError',
    'WorkItemKind',
    'WorkItemNotFound',
    'WorkItemStatus',
    '_normalize_issue_ref',
    '_row_to_work_item',
    '_utc_now',
    'new_work_item_id',
    'validate_session_id',
    'validate_work_item_id',
    'validate_work_item_text',
]
