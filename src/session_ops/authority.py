"""Transactional authorization boundary for WorkItem and Session resources.

Python 3.11+, standard library only. MCP handlers must call this module rather
than WorkItemStore directly.

Landing evidence is deliberately not accepted as a caller-created object.
The trusted Session Ops landing/send path records an outcome through the
private _record_trusted_landing() entry point. link_session() consumes that
record once, in the same transaction as the link mutation. Python privacy is
not a process security boundary: production must ensure only trusted landing
code can call that entry point and must protect the SQLite file from untrusted
writers.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import secrets
import sqlite3
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Protocol, Sequence, Tuple, Union

from src.session_ops.sqlite_security import prepare_private_sqlite_path, secure_sqlite_artifacts
from src.session_ops.github_issue_ref import (
    GitHubIssueRef,
    validate_github_issue_ref,
)
from src.session_ops.work_items import (
    ALLOWED_TRANSITIONS,
    CONVERSATION_ID_RE,
    CREATABLE_WORK_ITEM_KINDS,
    STATUSES,
    DuplicateGitHubIssueRef,
    InvalidTransition,
    InvalidWorkItemKind,
    SessionAlreadyLinked,
    SessionLink,
    TERMINAL_STATUSES,
    WORK_ITEM_KINDS,
    WorkItem,
    WorkItemStatus,
    WorkItemStore,
    _row_to_work_item as _work_item_from_row,
    validate_work_item_text,
)
from src.session_ops.terminal_predicate import initialize_terminal_schema

Scope = str
_LOGGER = logging.getLogger("so-mcp.authority")
SCOPES = ("read", "write")

PRINCIPAL_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}")
WORK_ITEM_ID_RE = re.compile(r"wi_[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
LINK_ID_RE = re.compile(r"sl_[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
ASSIGNMENT_ROLES = ("coordinator", "worker", "reviewer")
ASSIGNMENT_STATUSES = ("active", "revoked", "completed", "superseded")

ASSIGNMENT_ID_RE = re.compile(
    r"asg_[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
)

SPEC_PRIORITIES = ("p0", "p1", "p2", "p3")
SPEC_ID_RE = re.compile(
    r"spec_[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
)
ACCEPTANCE_ID_RE = re.compile(
    r"acc_[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
)
SHA256_HEX_RE = re.compile(r"[0-9a-f]{64}")
GIT_SHA_RE = re.compile(r"[0-9a-f]{40}")

LINK_CLASSIFICATION_UNASSIGNED_LEGACY = "unassigned_legacy"

DEFAULT_PAGE_SIZE = 25
MAX_PAGE_SIZE = 50
MAX_CURSOR_LENGTH = 2048
MAX_CONTEXT_ENTRIES = 6
MAX_CONTEXT_CONTENT_CHARS = 2048
MAX_CONTEXT_CONTENT_BYTES = 8192
MAX_QUERY_CHARS = 2048
MAX_QUERY_BYTES = 8192
MAX_HTTP_BODY_BYTES = 65536
MAX_MCP_RESPONSE_BYTES = 65536
_NO_OPERATION_RECEIPT = object()
DB_TIMEOUT_SECONDS = 10.0
ADAPTER_TIMEOUT_SECONDS = 8.0
REQUEST_TIMEOUT_SECONDS = 10.0


AUTHZ_DDL = """
CREATE TABLE IF NOT EXISTS work_item_research_gates (
    work_item_id TEXT PRIMARY KEY NOT NULL REFERENCES work_items(work_item_id) ON UPDATE RESTRICT ON DELETE RESTRICT,
    classification TEXT NOT NULL CHECK (classification IN ('SKIP_RESEARCH','LIGHT_RESEARCH','DEEP_RESEARCH')),
    score INTEGER NOT NULL CHECK (score BETWEEN 0 AND 120),
    override_reasons_json TEXT NOT NULL CHECK (json_valid(override_reasons_json)),
    evidence_dossier_ref TEXT,
    research_brief_json TEXT CHECK (research_brief_json IS NULL OR json_valid(research_brief_json)),
    decision_status TEXT NOT NULL CHECK (decision_status IN ('READY','BLOCKED')),
    scope_digest TEXT NOT NULL CHECK (length(scope_digest) = 64),
    scores_json TEXT NOT NULL CHECK (json_valid(scores_json)),
    skip_justification TEXT,
    updated_at TEXT NOT NULL,
    CHECK (classification != 'DEEP_RESEARCH' OR decision_status = 'BLOCKED' OR (evidence_dossier_ref IS NOT NULL AND research_brief_json IS NOT NULL))
);
CREATE TRIGGER IF NOT EXISTS trg_research_gate_no_delete BEFORE DELETE ON work_item_research_gates BEGIN SELECT RAISE(ABORT, 'research gate history cannot be deleted'); END;

CREATE TABLE IF NOT EXISTS work_item_owners (
    work_item_id TEXT PRIMARY KEY NOT NULL,
    tenant_id TEXT NOT NULL CHECK (length(trim(tenant_id)) > 0),
    owner_principal_id TEXT NOT NULL
        CHECK (length(trim(owner_principal_id)) > 0),
    created_at TEXT NOT NULL,
    FOREIGN KEY (work_item_id) REFERENCES work_items(work_item_id)
        ON UPDATE RESTRICT ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS work_item_grants (
    work_item_id TEXT NOT NULL,
    principal_id TEXT NOT NULL CHECK (length(trim(principal_id)) > 0),
    scope TEXT NOT NULL CHECK (scope IN ('read', 'write')),
    granted_at TEXT NOT NULL,
    PRIMARY KEY (work_item_id, principal_id, scope),
    FOREIGN KEY (work_item_id) REFERENCES work_items(work_item_id)
        ON UPDATE RESTRICT ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS authority_landing_events (
    event_id TEXT PRIMARY KEY NOT NULL,
    session_id TEXT NOT NULL,
    work_item_id TEXT,
    attempt_id TEXT,
    link_id TEXT,
    tenant_id TEXT,
    principal_id TEXT,
    assignment_id TEXT,
    assignment_generation INTEGER,
    match TEXT NOT NULL
        CHECK (match IN ('confirmed', 'mismatch', 'ambiguous')),
    evidence_complete INTEGER NOT NULL
        CHECK (evidence_complete IN (0, 1)),
    created_at TEXT NOT NULL,
    consumed_at TEXT,
    rejected_at TEXT,
    rejection_reason TEXT,
    CHECK (
        (work_item_id IS NULL AND attempt_id IS NULL)
        OR
        (
            work_item_id IS NOT NULL
            AND length(trim(work_item_id)) > 0
            AND attempt_id IS NOT NULL
            AND length(trim(attempt_id)) > 0
        )
    ),
    CHECK (
        (
            tenant_id IS NULL
            AND principal_id IS NULL
            AND assignment_id IS NULL
            AND assignment_generation IS NULL
        )
        OR
        (
            tenant_id IS NOT NULL
            AND length(trim(tenant_id)) > 0
            AND principal_id IS NOT NULL
            AND length(trim(principal_id)) > 0
            AND assignment_id IS NOT NULL
            AND length(trim(assignment_id)) > 0
            AND assignment_generation IS NOT NULL
            AND assignment_generation > 0
        )
    ),
    CHECK (
        (rejected_at IS NULL AND rejection_reason IS NULL)
        OR
        (
            rejected_at IS NOT NULL
            AND rejection_reason IS NOT NULL
            AND length(trim(rejection_reason)) > 0
        )
    ),
    CHECK (consumed_at IS NULL OR rejected_at IS NULL)
);

CREATE INDEX IF NOT EXISTS ix_authority_landing_pending
ON authority_landing_events(session_id, consumed_at, created_at);

CREATE INDEX IF NOT EXISTS ix_work_item_owners_tenant
ON work_item_owners(tenant_id, owner_principal_id);

CREATE INDEX IF NOT EXISTS ix_work_item_grants_principal
ON work_item_grants(principal_id, work_item_id, scope);

CREATE INDEX IF NOT EXISTS ix_authority_landing_pending
ON authority_landing_events(session_id, consumed_at, created_at);

CREATE TABLE IF NOT EXISTS authority_audit_events (
    audit_id TEXT PRIMARY KEY NOT NULL,
    tenant_id TEXT NOT NULL,
    principal_id TEXT NOT NULL,
    action TEXT NOT NULL,
    work_item_id TEXT,
    session_id TEXT,
    link_id TEXT,
    target_principal_id TEXT,
    scope TEXT,
    outcome TEXT NOT NULL,
    request_id TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS authority_operation_receipts (
    tenant_id TEXT NOT NULL,
    principal_id TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    request_id TEXT NOT NULL,
    argument_digest TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('in_progress', 'completed')),
    result_json TEXT,
    created_at TEXT NOT NULL,
    completed_at TEXT,
    PRIMARY KEY (tenant_id, principal_id, tool_name, request_id),
    CHECK (
        (state = 'in_progress' AND result_json IS NULL AND completed_at IS NULL)
        OR
        (state = 'completed' AND result_json IS NOT NULL AND completed_at IS NOT NULL)
    )
);

CREATE TRIGGER IF NOT EXISTS trg_authority_receipt_completed_immutable
BEFORE UPDATE ON authority_operation_receipts
WHEN OLD.state = 'completed'
BEGIN
    SELECT RAISE(ABORT, 'completed operation receipt is immutable');
END;

CREATE TRIGGER IF NOT EXISTS trg_authority_receipt_no_delete
BEFORE DELETE ON authority_operation_receipts
BEGIN
    SELECT RAISE(ABORT, 'operation receipts cannot be deleted');
END;

CREATE INDEX IF NOT EXISTS ix_authority_audit_work_item
ON authority_audit_events(work_item_id, created_at, audit_id);

CREATE TRIGGER IF NOT EXISTS trg_work_item_owners_immutable
BEFORE UPDATE OF work_item_id, tenant_id, owner_principal_id
ON work_item_owners
BEGIN
    SELECT RAISE(ABORT, 'work item ownership is immutable');
END;

CREATE TRIGGER IF NOT EXISTS trg_work_item_owners_no_delete
BEFORE DELETE ON work_item_owners
BEGIN
    SELECT RAISE(ABORT, 'work item ownership cannot be deleted');
END;

CREATE TRIGGER IF NOT EXISTS trg_authority_audit_no_update
BEFORE UPDATE ON authority_audit_events
BEGIN
    SELECT RAISE(ABORT, 'authority audit is append-only');
END;

CREATE TRIGGER IF NOT EXISTS trg_authority_audit_no_delete
BEFORE DELETE ON authority_audit_events
BEGIN
    SELECT RAISE(ABORT, 'authority audit is append-only');
END;

CREATE TABLE IF NOT EXISTS session_assignments (
    assignment_id TEXT PRIMARY KEY NOT NULL
        CHECK (
            length(assignment_id) = 40
            AND substr(assignment_id, 1, 4) = 'asg_'
        ),
    tenant_id TEXT NOT NULL
        CHECK (length(trim(tenant_id)) > 0),
    work_item_id TEXT NOT NULL,
    assignee_principal_id TEXT NOT NULL
        CHECK (length(trim(assignee_principal_id)) > 0),
    role TEXT NOT NULL
        CHECK (role IN ('coordinator', 'worker', 'reviewer')),
    generation INTEGER NOT NULL
        CHECK (generation > 0),
    status TEXT NOT NULL
        CHECK (status IN ('active', 'revoked', 'completed', 'superseded')),
    created_at TEXT NOT NULL,
    revoked_at TEXT,
    session_id TEXT,
    link_id TEXT,
    FOREIGN KEY (work_item_id) REFERENCES work_items(work_item_id)
        ON UPDATE RESTRICT ON DELETE RESTRICT,
    CHECK (
        (session_id IS NULL AND link_id IS NULL)
        OR
        (
            session_id IS NOT NULL
            AND length(trim(session_id)) > 0
            AND link_id IS NOT NULL
            AND length(trim(link_id)) > 0
        )
    ),
    CHECK (
        (status = 'revoked' AND revoked_at IS NOT NULL)
        OR
        (status != 'revoked' AND revoked_at IS NULL)
    )
);

CREATE UNIQUE INDEX IF NOT EXISTS
ux_session_assignments_one_active_slot
ON session_assignments(work_item_id, assignee_principal_id, role)
WHERE status = 'active';

CREATE UNIQUE INDEX IF NOT EXISTS
ux_session_assignments_slot_generation
ON session_assignments(
    work_item_id, assignee_principal_id, role, generation
);

CREATE INDEX IF NOT EXISTS
ix_session_assignments_assignee
ON session_assignments(
    tenant_id, assignee_principal_id, status, work_item_id, role
);

CREATE INDEX IF NOT EXISTS
ix_session_assignments_work_item
ON session_assignments(
    tenant_id, work_item_id, status, role, assignee_principal_id
);

CREATE INDEX IF NOT EXISTS
ix_session_assignments_session_link
ON session_assignments(
    tenant_id, session_id, link_id, status
);

CREATE TRIGGER IF NOT EXISTS
trg_session_assignments_identity_immutable
BEFORE UPDATE OF
    assignment_id,
    tenant_id,
    work_item_id,
    assignee_principal_id,
    role,
    generation,
    created_at
ON session_assignments
BEGIN
    SELECT RAISE(ABORT, 'session assignment identity is immutable');
END;

CREATE TRIGGER IF NOT EXISTS
trg_session_assignments_binding_immutable
BEFORE UPDATE OF session_id, link_id
ON session_assignments
WHEN
    (OLD.session_id IS NOT NULL OR OLD.link_id IS NOT NULL)
    AND (
        NEW.session_id IS NOT OLD.session_id
        OR NEW.link_id IS NOT OLD.link_id
    )
BEGIN
    SELECT RAISE(ABORT, 'session assignment binding is immutable');
END;

CREATE TRIGGER IF NOT EXISTS
trg_session_assignments_status_transition
BEFORE UPDATE OF status
ON session_assignments
WHEN NOT (
    OLD.status = 'active'
    AND NEW.status IN ('revoked', 'completed', 'superseded')
)
BEGIN
    SELECT RAISE(ABORT, 'invalid session assignment status transition');
END;

CREATE TRIGGER IF NOT EXISTS
trg_session_assignments_no_delete
BEFORE DELETE ON session_assignments
BEGIN
    SELECT RAISE(ABORT, 'session assignment history cannot be deleted');
END;

CREATE TABLE IF NOT EXISTS work_item_specs (
    spec_id TEXT PRIMARY KEY
        CHECK (length(spec_id) = 41 AND substr(spec_id, 1, 5) = 'spec_'),
    tenant_id TEXT NOT NULL,
    work_item_id TEXT NOT NULL REFERENCES work_items(work_item_id),
    spec_version INTEGER NOT NULL CHECK (spec_version > 0),
    objective TEXT NOT NULL,
    scope TEXT NOT NULL,
    non_goals TEXT NOT NULL,
    acceptance_criteria TEXT NOT NULL,
    priority TEXT NOT NULL CHECK (priority IN ('p0', 'p1', 'p2', 'p3')),
    dependency_work_item_ids TEXT NOT NULL,
    schema_version INTEGER NOT NULL CHECK (schema_version >= 1),
    source_issue_updated_at TEXT,
    source_issue_digest TEXT,
    knowledge_commit TEXT,
    knowledge_digest TEXT,
    created_by_principal_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(work_item_id, spec_version)
);

CREATE TRIGGER IF NOT EXISTS trg_work_item_specs_no_update
BEFORE UPDATE ON work_item_specs
BEGIN
    SELECT RAISE(ABORT, 'work item specs are immutable');
END;

CREATE TRIGGER IF NOT EXISTS trg_work_item_specs_no_delete
BEFORE DELETE ON work_item_specs
BEGIN
    SELECT RAISE(ABORT, 'work item specs are immutable');
END;

CREATE TABLE IF NOT EXISTS work_item_spec_dependencies (
    spec_id TEXT NOT NULL REFERENCES work_item_specs(spec_id),
    work_item_id TEXT NOT NULL REFERENCES work_items(work_item_id),
    dependency_work_item_id TEXT NOT NULL REFERENCES work_items(work_item_id),
    PRIMARY KEY (spec_id, dependency_work_item_id),
    CHECK (work_item_id != dependency_work_item_id)
);

CREATE TRIGGER IF NOT EXISTS trg_work_item_spec_dependencies_no_update
BEFORE UPDATE ON work_item_spec_dependencies
BEGIN
    SELECT RAISE(ABORT, 'work item spec dependencies are immutable');
END;

CREATE TRIGGER IF NOT EXISTS trg_work_item_spec_dependencies_no_delete
BEFORE DELETE ON work_item_spec_dependencies
BEGIN
    SELECT RAISE(ABORT, 'work item spec dependencies are immutable');
END;

CREATE TABLE IF NOT EXISTS work_item_acceptances (
    acceptance_id TEXT PRIMARY KEY
        CHECK (length(acceptance_id) = 40 AND substr(acceptance_id, 1, 4) = 'acc_'),
    tenant_id TEXT NOT NULL,
    work_item_id TEXT NOT NULL UNIQUE REFERENCES work_items(work_item_id),
    spec_version INTEGER NOT NULL CHECK (spec_version > 0),
    worker_assignment_id TEXT NOT NULL REFERENCES session_assignments(assignment_id),
    reviewer_assignment_id TEXT NOT NULL REFERENCES session_assignments(assignment_id),
    accepted_head_sha TEXT NOT NULL CHECK (length(accepted_head_sha) = 40),
    evidence_refs_json TEXT NOT NULL,
    accepted_by_principal_id TEXT NOT NULL,
    accepted_at TEXT NOT NULL,
    request_id TEXT,
    CHECK (worker_assignment_id != reviewer_assignment_id)
);

CREATE TRIGGER IF NOT EXISTS trg_work_item_acceptances_no_update
BEFORE UPDATE ON work_item_acceptances
BEGIN
    SELECT RAISE(ABORT, 'work item acceptances are immutable');
END;

CREATE TRIGGER IF NOT EXISTS trg_work_item_acceptances_no_delete
BEFORE DELETE ON work_item_acceptances
BEGIN
    SELECT RAISE(ABORT, 'work item acceptances are immutable');
END;
"""


class AuthorityError(Exception):
    """Base exception for authority-layer failures."""


class InvalidPrincipal(AuthorityError):
    """A tenant or principal identifier is malformed."""


class InvalidIdentifier(AuthorityError):
    """A resource identifier is malformed."""


class NotAuthorized(AuthorityError):
    """A resource is not visible to the caller, or the required scope is absent.

    Deliberately has one fixed public message and details shape for missing,
    cross-tenant, and ungranted resources.
    """

    MESSAGE = "resource is not available"
    DETAILS = {}

    def __init__(self) -> None:
        super().__init__(self.MESSAGE)
        self.code = "NOT_FOUND"
        self.details = {}


def authorize_event_resources(
    store: Any, *, tenant_id: str, principal_id: str, event_name: str,
    job_id: Optional[str], work_item_id: Optional[str],
    event_data: Optional[Mapping[str, Any]] = None,
) -> bool:
    """Authorize an event against its typed, authoritative terminal resource."""
    principal = Principal(tenant_id, principal_id)
    job_event_status = {
        "chatgpt.job.completed": "succeeded",
        "chatgpt.job.failed": "failed",
        "chatgpt.job.cancelled": "cancelled",
    }
    if event_name in job_event_status:
        if not isinstance(job_id, str) or not job_id:
            return False
        # Existing event schemas are typed and disallow cross-resource fields.
        if not isinstance(event_data, Mapping):
            return False
        if work_item_id is not None or "work_item_id" in event_data:
            return False
        db = store._connect()
        try:
            row = db.execute(
                """SELECT job_id,tenant_id,principal_id,status,terminal_version,
                          completed_at,outcome_unknown,error_json
                   FROM chatgpt_jobs WHERE job_id=?""",
                (job_id,),
            ).fetchone()
        finally:
            db.close()
        if (
            row is None or row["job_id"] != job_id
            or row["tenant_id"] != tenant_id
            or row["principal_id"] != principal_id
        ):
            return False
        try:
            error = json.loads(row["error_json"]) if row["error_json"] is not None else {}
        except (TypeError, ValueError):
            return False
        if not isinstance(error, dict):
            return False
        persisted_code = error.get("code")
        expected_error_code = persisted_code if isinstance(persisted_code, str) else None
        if row["status"] == "succeeded":
            authoritative_event = "chatgpt.job.completed"
        elif row["status"] == "failed":
            authoritative_event = (
                "chatgpt.job.cancelled" if persisted_code == "CANCELLED"
                else "chatgpt.job.failed"
            )
        else:
            return False
        version = row["terminal_version"]
        persisted_unknown = row["outcome_unknown"]
        if type(persisted_unknown) is not int or persisted_unknown not in (0, 1):
            return False
        if (
            authoritative_event != event_name
            or type(version) is not int or version < 1
            or type(event_data.get("terminal_version")) is not int
            or event_data.get("terminal_version") != version
            or event_data.get("job_id") != job_id
            or event_data.get("status") != job_event_status[event_name]
            or "completed_at" not in event_data
            or event_data["completed_at"] != row["completed_at"]
            or type(event_data.get("outcome_unknown")) is not bool
            or event_data["outcome_unknown"] is not bool(persisted_unknown)
            or (expected_error_code is not None and (
                "error_code" not in event_data
                or event_data["error_code"] != expected_error_code
            ))
            or (expected_error_code is None and "error_code" in event_data)
        ):
            return False
    elif event_name in ("chatgpt.work_item.completed", "chatgpt.work_item.cancelled"):
        if not isinstance(work_item_id, str) or not work_item_id:
            return False
        if job_id is not None or not isinstance(event_data, Mapping) or "job_id" in event_data:
            return False
        if event_data.get("work_item_id") != work_item_id:
            return False
        expected_status = event_name.rsplit(".", 1)[1]
        if event_data.get("status") != expected_status:
            return False
        try:
            work_item = store.get_work_item(principal, work_item_id)
        except (NotAuthorized, InvalidIdentifier):
            return False
        if work_item.status != expected_status:
            return False
    else:
        return False
    return True


class UnconfirmedSession(AuthorityError):
    """The session identifier is not in the accepted canonical form."""


class SessionRetired(AuthorityError):
    """The session has been permanently retired by session rotation."""


class QuarantineNotCleared(AuthorityError):
    """No valid, complete, unused trusted landing record exists."""


class PrincipalDirectoryUnavailable(AuthorityError):
    """The configured principal directory cannot validate a grant target."""


@dataclass(frozen=True)
class Principal:
    """Authenticated principal, constructed from verified identity claims."""

    tenant_id: str
    principal_id: str

    def __post_init__(self) -> None:
        if not isinstance(self.tenant_id, str) or not PRINCIPAL_ID_RE.fullmatch(
            self.tenant_id
        ):
            raise InvalidPrincipal("tenant_id is malformed")
        if not isinstance(self.principal_id, str) or not PRINCIPAL_ID_RE.fullmatch(
            self.principal_id
        ):
            raise InvalidPrincipal("principal_id is malformed")


@dataclass(frozen=True)
class PrincipalRecord:
    """Trusted directory record for a grant recipient."""

    principal_id: str
    tenant_id: str
    enabled: bool = True


class PrincipalDirectory(Protocol):
    """Resolve a principal from a trusted identity directory."""

    def resolve(self, principal_id: str) -> Optional[PrincipalRecord]:
        ...


class DenyAllPrincipalDirectory:
    """Secure default: no principal can be granted until a directory is wired."""

    def resolve(self, principal_id: str) -> Optional[PrincipalRecord]:
        return None


class StaticPrincipalDirectory:
    """Small in-memory directory useful for tests and controlled deployments."""

    def __init__(self, records: Iterable[PrincipalRecord]) -> None:
        self._records = {record.principal_id: record for record in records}

    def resolve(self, principal_id: str) -> Optional[PrincipalRecord]:
        return self._records.get(principal_id)


class Page(list):
    """List-compatible page with an opaque keyset continuation cursor."""

    def __init__(self, values: Iterable[Any] = (), next_cursor: Optional[str] = None):
        super().__init__(values)
        self.next_cursor = next_cursor


@dataclass(frozen=True)
class OrphanReport:
    """Historical WorkItem rows that have no owner record."""

    work_item_ids: Tuple[str, ...]

    @property
    def count(self) -> int:
        return len(self.work_item_ids)


def _utc_now() -> str:
    # Capture the wall clock once. Calling time.time() separately for the
    # seconds and fractional parts can straddle a second boundary and produce
    # a timestamp almost one second in the past (violating linked_at <=
    # unlinked_at under the session_links CHECK constraint).
    timestamp = time.time()
    whole_seconds = int(timestamp)
    microseconds = int((timestamp - whole_seconds) * 1000000)
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(whole_seconds)) + ".%06dZ" % microseconds


def _validate_principal_id(value: str, field: str = "principal_id") -> str:
    if not isinstance(value, str) or not PRINCIPAL_ID_RE.fullmatch(value):
        raise InvalidPrincipal("%s is malformed" % field)
    return value


def validate_conversation_id(session_id: str) -> str:
    """Validate a canonical lowercase UUID Session ID at the MCP boundary.

    Uses the same CONVERSATION_ID_RE rule as the raw store's
    work_items.validate_session_id (issue #109). Only the exception type
    differs, because the secure layer maps it to an MCP error.
    """
    if not isinstance(session_id, str) or not CONVERSATION_ID_RE.fullmatch(session_id):
        raise UnconfirmedSession("session_id must be a canonical lowercase UUID")
    return session_id


def validate_work_item_id(work_item_id: str) -> str:
    if not isinstance(work_item_id, str) or not WORK_ITEM_ID_RE.fullmatch(work_item_id):
        raise InvalidIdentifier("work_item_id is malformed")
    return work_item_id


def validate_link_id(link_id: str) -> str:
    if not isinstance(link_id, str) or not LINK_ID_RE.fullmatch(link_id):
        raise InvalidIdentifier("link_id is malformed")
    return link_id


def validate_assignment_id(assignment_id: str) -> str:
    if (
        not isinstance(assignment_id, str)
        or not ASSIGNMENT_ID_RE.fullmatch(assignment_id)
    ):
        raise InvalidIdentifier("assignment_id is malformed")
    return assignment_id


def validate_assignment_generation(generation: int) -> int:
    if isinstance(generation, bool) or not isinstance(generation, int):
        raise InvalidIdentifier("assignment_generation must be a positive integer")
    if generation < 1:
        raise InvalidIdentifier("assignment_generation must be a positive integer")
    return generation


def _validate_assignment_role(role: str) -> str:
    if not isinstance(role, str) or role not in ASSIGNMENT_ROLES:
        raise AuthorityError(
            "role must be 'coordinator', 'worker', or 'reviewer'"
        )
    return role


def _validate_scope(scope: str) -> str:
    if scope not in SCOPES:
        raise AuthorityError("scope must be 'read' or 'write'")
    return scope


def _validate_page_size(limit: int) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise AuthorityError("page size must be an integer")
    if limit < 1 or limit > MAX_PAGE_SIZE:
        raise AuthorityError("page size must be between 1 and 50")
    return limit


def _encode_cursor(payload: Dict[str, str]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    value = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    if len(value) > MAX_CURSOR_LENGTH:
        raise AuthorityError("cursor exceeds 2048 characters")
    return value


def _decode_cursor(cursor: Optional[str], expected_kind: str) -> Optional[Dict[str, str]]:
    if cursor is None:
        return None
    if not isinstance(cursor, str) or not cursor or len(cursor) > MAX_CURSOR_LENGTH:
        raise AuthorityError("cursor is invalid or exceeds 2048 characters")
    try:
        padded = cursor + ("=" * ((4 - len(cursor) % 4) % 4))
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        value = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError, TypeError):
        raise AuthorityError("cursor is invalid")
    if not isinstance(value, dict) or value.get("kind") != expected_kind:
        raise AuthorityError("cursor is invalid")
    if set(value) != ({"kind", "updated_at", "work_item_id"}
                      if expected_kind == "work_items"
                      else {"kind", "linked_at", "link_id"}):
        raise AuthorityError("cursor is invalid")
    if not all(isinstance(v, str) for v in value.values()):
        raise AuthorityError("cursor is invalid")
    return value


def _row_to_work_item(row: sqlite3.Row) -> WorkItem:
    """Build a WorkItem using the canonical raw-store row decoder."""
    item = _work_item_from_row(row)
    if item is None:
        raise NotAuthorized()
    return item


def _work_item_from_receipt(result: dict) -> WorkItem:
    """Rebuild a WorkItem from the JSON-safe create operation receipt."""
    repository_full_name = result.get("github_repository_full_name")
    issue_number = result.get("github_issue_number")
    issue_url = result.get("github_issue_url")
    github_ref_state = result.get("github_ref_state", "legacy_unlinked")
    kind = result.get("kind", "legacy_unclassified")

    issue_ref = None
    if github_ref_state == "linked":
        if (
            repository_full_name is None
            or issue_number is None
            or issue_url is None
        ):
            raise AuthorityError(
                "work_item.create receipt contains an incomplete GitHub Issue reference"
            )
        issue_ref = GitHubIssueRef.parse(
            repository_full_name,
            issue_number,
            issue_url,
        )
    elif github_ref_state != "legacy_unlinked":
        raise AuthorityError(
            "work_item.create receipt contains an invalid GitHub reference state"
        )

    return WorkItem(
        work_item_id=result["work_item_id"],
        status=result["status"],
        created_at=result["created_at"],
        updated_at=result["updated_at"],
        github_issue_ref=issue_ref,
        github_ref_state=github_ref_state,
        kind=kind,
        title=result.get("title"),
        summary=result.get("summary"),
    )


def _row_to_session_link(row: sqlite3.Row) -> SessionLink:
    return SessionLink(
        link_id=row["link_id"],
        session_id=row["session_id"],
        work_item_id=row["work_item_id"],
        linked_at=row["linked_at"],
        unlinked_at=row["unlinked_at"],
    )


@dataclass(frozen=True)
class SessionAssignment:
    assignment_id: str
    tenant_id: str
    work_item_id: str
    assignee_principal_id: str
    role: str
    generation: int
    status: str
    created_at: str
    revoked_at: Optional[str] = None
    session_id: Optional[str] = None
    link_id: Optional[str] = None


def _row_to_assignment(row: sqlite3.Row) -> SessionAssignment:
    return SessionAssignment(
        assignment_id=row["assignment_id"],
        tenant_id=row["tenant_id"],
        work_item_id=row["work_item_id"],
        assignee_principal_id=row["assignee_principal_id"],
        role=row["role"],
        generation=row["generation"],
        status=row["status"],
        created_at=row["created_at"],
        revoked_at=row["revoked_at"],
        session_id=row["session_id"],
        link_id=row["link_id"],
    )


@dataclass(frozen=True)
class WorkItemSpec:
    spec_id: str
    tenant_id: str
    work_item_id: str
    spec_version: int
    objective: str
    scope: str
    non_goals: Tuple[str, ...]
    acceptance_criteria: Tuple[str, ...]
    priority: str
    dependency_work_item_ids: Tuple[str, ...]
    schema_version: int
    source_issue_updated_at: Optional[str]
    source_issue_digest: Optional[str]
    knowledge_commit: Optional[str]
    knowledge_digest: Optional[str]
    created_by_principal_id: str
    created_at: str


@dataclass(frozen=True)
class WorkItemAcceptance:
    acceptance_id: str
    tenant_id: str
    work_item_id: str
    spec_version: int
    worker_assignment_id: str
    reviewer_assignment_id: str
    accepted_head_sha: str
    evidence_refs: Tuple[str, ...]
    accepted_by_principal_id: str
    accepted_at: str
    request_id: Optional[str]


def _row_to_spec(row: sqlite3.Row) -> WorkItemSpec:
    return WorkItemSpec(
        spec_id=row["spec_id"],
        tenant_id=row["tenant_id"],
        work_item_id=row["work_item_id"],
        spec_version=row["spec_version"],
        objective=row["objective"],
        scope=row["scope"],
        non_goals=tuple(json.loads(row["non_goals"])),
        acceptance_criteria=tuple(json.loads(row["acceptance_criteria"])),
        priority=row["priority"],
        dependency_work_item_ids=tuple(json.loads(row["dependency_work_item_ids"])),
        schema_version=row["schema_version"],
        source_issue_updated_at=row["source_issue_updated_at"],
        source_issue_digest=row["source_issue_digest"],
        knowledge_commit=row["knowledge_commit"],
        knowledge_digest=row["knowledge_digest"],
        created_by_principal_id=row["created_by_principal_id"],
        created_at=row["created_at"],
    )


def _row_to_acceptance(row: sqlite3.Row) -> WorkItemAcceptance:
    return WorkItemAcceptance(
        acceptance_id=row["acceptance_id"],
        tenant_id=row["tenant_id"],
        work_item_id=row["work_item_id"],
        spec_version=row["spec_version"],
        worker_assignment_id=row["worker_assignment_id"],
        reviewer_assignment_id=row["reviewer_assignment_id"],
        accepted_head_sha=row["accepted_head_sha"],
        evidence_refs=tuple(json.loads(row["evidence_refs_json"])),
        accepted_by_principal_id=row["accepted_by_principal_id"],
        accepted_at=row["accepted_at"],
        request_id=row["request_id"],
    )


class SecureWorkItemStore:
    """WorkItemStore plus transactional ownership, grants, links and audit."""

    def __init__(
        self,
        database_path: Path,
        store: Optional[WorkItemStore] = None,
        principal_directory: Optional[PrincipalDirectory] = None,
        completion_event_publisher: Optional[Callable[..., Any]] = None,
        completion_event_notifier: Optional[Callable[[], Any]] = None,
    ) -> None:
        raw_path = str(database_path)
        self.database_path = (
            Path(":memory:")
            if raw_path == ":memory:"
            else Path(os.path.abspath(os.path.expanduser(raw_path)))
        )
        self._store = store or WorkItemStore(self.database_path)
        self._principal_directory = principal_directory or DenyAllPrincipalDirectory()
        self._completion_event_publisher = completion_event_publisher
        self._completion_event_notifier = completion_event_notifier

    def initialize(self) -> None:
        self._store.initialize()
        conn = self._connect()
        try:
            conn.executescript(AUTHZ_DDL)
            initialize_terminal_schema(conn)
            audit_columns = {
                row["name"]
                for row in conn.execute(
                    "PRAGMA table_info(authority_audit_events)"
                ).fetchall()
            }
            if "link_id" not in audit_columns:
                conn.execute(
                    "ALTER TABLE authority_audit_events ADD COLUMN link_id TEXT"
                )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS ix_authority_audit_link "
                "ON authority_audit_events(link_id, action, created_at)"
            )

            # -- Trusted landing evidence identity migration ----------------
            #
            # Keep this migration separate from the terminal-link
            # reconciliation transaction below. It has its own atomic
            # boundary so a failed migration cannot leave a partially
            # upgraded landing-evidence schema.
            #
            # Legacy pending confirmed events without identity cannot be
            # safely attributed to a WorkItem or execution attempt.
            # Preserve them, but downgrade them to non-consumable ambiguous
            # evidence. Never infer an identity from session_links.

            conn.execute("BEGIN IMMEDIATE")
            try:
                def _landing_migration_snapshot():
                    total = conn.execute(
                        "SELECT COUNT(*) FROM authority_landing_events"
                    ).fetchone()[0]

                    distributions = {
                        (row["match"], row["consumed"]): row["count"]
                        for row in conn.execute(
                            "SELECT match, "
                            "CASE WHEN consumed_at IS NULL THEN 0 ELSE 1 END "
                            "AS consumed, COUNT(*) AS count "
                            "FROM authority_landing_events "
                            "GROUP BY match, consumed "
                            "ORDER BY match, consumed"
                        ).fetchall()
                    }

                    events_with_link = conn.execute(
                        "SELECT COUNT(*) FROM authority_landing_events AS e "
                        "WHERE e.consumed_at IS NOT NULL "
                        "AND EXISTS ("
                        "SELECT 1 FROM session_links AS s "
                        "WHERE s.session_id = e.session_id "
                        "AND s.linked_at = e.consumed_at"
                        ")"
                    ).fetchone()[0]

                    links_with_event = conn.execute(
                        "SELECT COUNT(*) FROM session_links AS s "
                        "WHERE EXISTS ("
                        "SELECT 1 FROM authority_landing_events AS e "
                        "WHERE e.session_id = s.session_id "
                        "AND e.consumed_at = s.linked_at"
                        ")"
                    ).fetchone()[0]

                    return {
                        "total": total,
                        "distributions": distributions,
                        "events_with_link": events_with_link,
                        "links_with_event": links_with_event,
                    }

                before = _landing_migration_snapshot()

                landing_columns = {
                    row["name"]
                    for row in conn.execute(
                        "PRAGMA table_info(authority_landing_events)"
                    ).fetchall()
                }

                # Preserve the existing PRAGMA -> ALTER -> CREATE INDEX
                # migration convention. All changes are inside BEGIN IMMEDIATE.
                if "work_item_id" not in landing_columns:
                    conn.execute(
                        "ALTER TABLE authority_landing_events "
                        "ADD COLUMN work_item_id TEXT"
                    )

                if "attempt_id" not in landing_columns:
                    conn.execute(
                        "ALTER TABLE authority_landing_events "
                        "ADD COLUMN attempt_id TEXT"
                    )

                if "rejected_at" not in landing_columns:
                    conn.execute(
                        "ALTER TABLE authority_landing_events "
                        "ADD COLUMN rejected_at TEXT"
                    )

                if "rejection_reason" not in landing_columns:
                    conn.execute(
                        "ALTER TABLE authority_landing_events "
                        "ADD COLUMN rejection_reason TEXT"
                    )

                if "link_id" not in landing_columns:
                    conn.execute(
                        "ALTER TABLE authority_landing_events "
                        "ADD COLUMN link_id TEXT"
                    )

                if "tenant_id" not in landing_columns:
                    conn.execute(
                        "ALTER TABLE authority_landing_events "
                        "ADD COLUMN tenant_id TEXT"
                    )

                if "principal_id" not in landing_columns:
                    conn.execute(
                        "ALTER TABLE authority_landing_events "
                        "ADD COLUMN principal_id TEXT"
                    )

                if "assignment_id" not in landing_columns:
                    conn.execute(
                        "ALTER TABLE authority_landing_events "
                        "ADD COLUMN assignment_id TEXT"
                    )

                if "assignment_generation" not in landing_columns:
                    conn.execute(
                        "ALTER TABLE authority_landing_events "
                        "ADD COLUMN assignment_generation INTEGER"
                    )

                # Backfill the resulting link for historical consumed events
                # only when the old session/work-item/timestamp relationship
                # identifies exactly one SessionLink. Ambiguous history is
                # preserved and startup fails closed rather than guessing.
                ambiguous_consumed_links = conn.execute(
                    "SELECT COUNT(*) FROM authority_landing_events AS e "
                    "WHERE e.link_id IS NULL AND e.consumed_at IS NOT NULL AND ("
                    "SELECT COUNT(*) FROM session_links AS s "
                    "WHERE s.session_id = e.session_id "
                    "AND s.work_item_id = e.work_item_id "
                    "AND s.linked_at = e.consumed_at) > 1"
                ).fetchone()[0]
                if ambiguous_consumed_links:
                    raise AuthorityError(
                        "consumed landing evidence maps to multiple SessionLinks"
                    )

                conn.execute(
                    "UPDATE authority_landing_events AS e "
                    "SET link_id = (SELECT s.link_id FROM session_links AS s "
                    "WHERE s.session_id = e.session_id "
                    "AND s.work_item_id = e.work_item_id "
                    "AND s.linked_at = e.consumed_at LIMIT 1) "
                    "WHERE e.consumed_at IS NOT NULL AND e.link_id IS NULL "
                    "AND EXISTS (SELECT 1 FROM session_links AS s "
                    "WHERE s.session_id = e.session_id "
                    "AND s.work_item_id = e.work_item_id "
                    "AND s.linked_at = e.consumed_at)"
                )

                orphaned_consumed_links = conn.execute(
                    "SELECT COUNT(*) FROM authority_landing_events "
                    "WHERE consumed_at IS NOT NULL AND link_id IS NULL"
                ).fetchone()[0]
                if orphaned_consumed_links:
                    raise AuthorityError(
                        "landing migration found %d consumed records without a SessionLink ID"
                        % orphaned_consumed_links
                    )

                invalid_link_references = conn.execute(
                    "SELECT COUNT(*) FROM authority_landing_events AS e "
                    "WHERE e.link_id IS NOT NULL AND NOT EXISTS ("
                    "SELECT 1 FROM session_links AS s "
                    "WHERE s.link_id = e.link_id "
                    "AND s.session_id = e.session_id "
                    "AND s.work_item_id = e.work_item_id) "
                    "OR (e.link_id IS NOT NULL AND e.consumed_at IS NULL)"
                ).fetchone()[0]
                if invalid_link_references:
                    raise AuthorityError(
                        "landing receipt contains a mismatched SessionLink ID"
                    )

                # Reject malformed partial identities rather than guessing
                # which side of an identity pair is authoritative.
                malformed_identity = conn.execute(
                    "SELECT COUNT(*) FROM authority_landing_events "
                    "WHERE (work_item_id IS NULL AND attempt_id IS NOT NULL) "
                    "OR (work_item_id IS NOT NULL AND attempt_id IS NULL) "
                    "OR (work_item_id IS NOT NULL "
                    "AND length(trim(work_item_id)) = 0) "
                    "OR (attempt_id IS NOT NULL "
                    "AND length(trim(attempt_id)) = 0)"
                ).fetchone()[0]

                if malformed_identity:
                    raise AuthorityError(
                        "landing evidence contains a partial or malformed identity"
                    )

                malformed_state = conn.execute(
                    "SELECT COUNT(*) FROM authority_landing_events "
                    "WHERE (consumed_at IS NOT NULL AND rejected_at IS NOT NULL) "
                    "OR (rejected_at IS NULL AND rejection_reason IS NOT NULL) "
                    "OR (rejected_at IS NOT NULL "
                    "AND (rejection_reason IS NULL "
                    "OR length(trim(rejection_reason)) = 0)) "
                    "OR (link_id IS NOT NULL AND consumed_at IS NULL) "
                    "OR (link_id IS NOT NULL AND rejected_at IS NOT NULL)"
                ).fetchone()[0]

                if malformed_state:
                    raise AuthorityError(
                        "landing evidence contains an inconsistent consumption state"
                    )

                malformed_v2_binding = conn.execute(
                    "SELECT COUNT(*) FROM authority_landing_events "
                    "WHERE NOT ("
                    "    tenant_id IS NULL "
                    "    AND principal_id IS NULL "
                    "    AND assignment_id IS NULL "
                    "    AND assignment_generation IS NULL"
                    ") "
                    "AND NOT ("
                    "    tenant_id IS NOT NULL "
                    "    AND length(trim(tenant_id)) > 0 "
                    "    AND principal_id IS NOT NULL "
                    "    AND length(trim(principal_id)) > 0 "
                    "    AND assignment_id IS NOT NULL "
                    "    AND length(trim(assignment_id)) > 0 "
                    "    AND assignment_generation IS NOT NULL "
                    "    AND typeof(assignment_generation) = 'integer' "
                    "    AND assignment_generation > 0"
                    ")"
                ).fetchone()[0]

                if malformed_v2_binding:
                    raise AuthorityError(
                        "landing evidence contains a partial or malformed "
                        "v2 assignment binding"
                    )

                # Count and downgrade only legacy-format pending confirmed
                # events. Identity-bearing events created by the new
                # producer are never modified by subsequent initialization.
                legacy_pending_count = conn.execute(
                    "SELECT COUNT(*) FROM authority_landing_events "
                    "WHERE work_item_id IS NULL "
                    "AND attempt_id IS NULL "
                    "AND consumed_at IS NULL "
                    "AND rejected_at IS NULL "
                    "AND match = 'confirmed'"
                ).fetchone()[0]

                changed = conn.execute(
                    "UPDATE authority_landing_events "
                    "SET match = 'ambiguous', evidence_complete = 0 "
                    "WHERE work_item_id IS NULL "
                    "AND attempt_id IS NULL "
                    "AND consumed_at IS NULL "
                    "AND rejected_at IS NULL "
                    "AND match = 'confirmed'"
                ).rowcount

                if changed != legacy_pending_count:
                    raise AuthorityError(
                        "landing evidence migration changed an unexpected row count"
                    )

                remaining_legacy_pending = conn.execute(
                    "SELECT COUNT(*) FROM authority_landing_events "
                    "WHERE work_item_id IS NULL "
                    "AND attempt_id IS NULL "
                    "AND consumed_at IS NULL "
                    "AND rejected_at IS NULL "
                    "AND match = 'confirmed'"
                ).fetchone()[0]

                if remaining_legacy_pending:
                    raise AuthorityError(
                        "legacy pending confirmed landing evidence remains"
                    )

                # Use a new index name: an existing database may already
                # have ix_authority_landing_pending with the old definition.
                # Do not DROP or rebuild the existing index.
                duplicate_attempts = conn.execute(
                    "SELECT COUNT(*) FROM ("
                    "SELECT work_item_id, attempt_id "
                    "FROM authority_landing_events "
                    "WHERE work_item_id IS NOT NULL AND attempt_id IS NOT NULL "
                    "GROUP BY work_item_id, attempt_id HAVING COUNT(*) > 1)"
                ).fetchone()[0]
                if duplicate_attempts:
                    raise AuthorityError(
                        "duplicate landing rows exist for one WorkItem Attempt; "
                        "manual reconciliation is required before enabling Attempt uniqueness"
                    )

                conn.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS "
                    "ux_authority_landing_attempt_identity "
                    "ON authority_landing_events(work_item_id, attempt_id) "
                    "WHERE work_item_id IS NOT NULL AND attempt_id IS NOT NULL"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS "
                    "ix_authority_landing_pending_identity "
                    "ON authority_landing_events("
                    "work_item_id, attempt_id, session_id, "
                    "consumed_at, rejected_at, created_at, event_id)"
                )

                after = _landing_migration_snapshot()

                # Total event count must never change.
                if after["total"] != before["total"]:
                    raise AuthorityError(
                        "landing evidence migration changed total event count"
                    )

                # The only permitted distribution change is:
                # pending confirmed -> pending ambiguous.
                expected_distributions = dict(before["distributions"])

                if legacy_pending_count:
                    confirmed_key = ("confirmed", 0)
                    ambiguous_key = ("ambiguous", 0)

                    expected_distributions[confirmed_key] = (
                        expected_distributions.get(confirmed_key, 0)
                        - legacy_pending_count
                    )
                    expected_distributions[ambiguous_key] = (
                        expected_distributions.get(ambiguous_key, 0)
                        + legacy_pending_count
                    )

                    if expected_distributions.get(confirmed_key) == 0:
                        expected_distributions.pop(confirmed_key)

                if after["distributions"] != expected_distributions:
                    raise AuthorityError(
                        "landing evidence migration changed unexpected match/consumption distribution"
                    )

                # Historical consumed-event <-> session-link relationships
                # must remain unchanged. In particular, consumed_at and
                # historical linked_at values must not be rewritten.
                if (
                    after["events_with_link"] != before["events_with_link"]
                    or after["links_with_event"] != before["links_with_event"]
                ):
                    raise AuthorityError(
                        "landing evidence migration changed historical session-link correspondence"
                    )

                # Verify the legacy downgrade did not accidentally populate
                # identity or rejection metadata.
                invalid_legacy_rows = conn.execute(
                    "SELECT COUNT(*) FROM authority_landing_events "
                    "WHERE match = 'ambiguous' "
                    "AND evidence_complete = 0 "
                    "AND work_item_id IS NULL "
                    "AND attempt_id IS NULL "
                    "AND consumed_at IS NULL "
                    "AND rejected_at IS NULL "
                    "AND rejection_reason IS NULL"
                ).fetchone()[0]

                if invalid_legacy_rows < legacy_pending_count:
                    raise AuthorityError(
                        "landing evidence migration failed legacy-row verification"
                    )

                conn.execute("COMMIT")

            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            conn.execute("BEGIN IMMEDIATE")
            stale_links = conn.execute(
                "SELECT s.link_id, s.session_id, s.work_item_id "
                "FROM session_links AS s "
                "JOIN work_items AS w ON w.work_item_id = s.work_item_id "
                "WHERE w.status IN ('completed', 'cancelled') "
                "AND s.unlinked_at IS NULL "
                "ORDER BY s.work_item_id, s.linked_at, s.link_id"
            ).fetchall()
            for link in stale_links:
                changed_at = _utc_now()
                changed = conn.execute(
                    "UPDATE session_links SET unlinked_at = ? "
                    "WHERE link_id = ? AND unlinked_at IS NULL",
                    (changed_at, link["link_id"]),
                ).rowcount
                if changed != 1:
                    raise AuthorityError(
                        "active link changed during terminal-link reconciliation"
                    )
                self._audit(
                    conn,
                    Principal("system", "system:terminal-link-reconciler"),
                    "session.auto_unlink_terminal",
                    work_item_id=link["work_item_id"],
                    session_id=link["session_id"],
                    link_id=link["link_id"],
                    request_id="terminal-link-backfill",
                )
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def save_research_gate(self, work_item_id: str, decision: Any, *, evidence_dossier: Optional[Mapping[str, Any]] = None, research_brief: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        """Persist a scoped research decision; a scope change can only upgrade it."""
        from src.session_ops.research_gate import validate_research_artifacts, validate_research_decision
        validate_work_item_id(work_item_id)
        validate_research_decision(decision)
        status, dossier_ref, brief_json = validate_research_artifacts(
            decision.classification, evidence_dossier=evidence_dossier,
            research_brief=research_brief, scope_hash=decision.scope_digest,
            work_item_id=work_item_id, decision=decision,
        )
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("SELECT 1 FROM work_items WHERE work_item_id=?", (work_item_id,)).fetchone() is None:
                raise NotAuthorized()
            item = conn.execute(
                "SELECT work_item_id,github_repository_full_name,github_issue_number,github_issue_url,github_ref_state,kind FROM work_items WHERE work_item_id=?",
                (work_item_id,),
            ).fetchone()
            spec = conn.execute(
                "SELECT * FROM work_item_specs WHERE work_item_id=? ORDER BY spec_version DESC LIMIT 1",
                (work_item_id,),
            ).fetchone()
            current_scope = {"work_item": dict(item), "spec": None}
            if spec is not None:
                spec_data = dict(spec)
                for field in ("non_goals", "acceptance_criteria", "dependency_work_item_ids"):
                    spec_data[field] = json.loads(spec_data[field])
                current_scope["spec"] = spec_data
            from src.session_ops.research_gate import scope_digest
            current_digest = scope_digest(current_scope)
            old = conn.execute("SELECT classification, score, scope_digest, decision_status FROM work_item_research_gates WHERE work_item_id=?", (work_item_id,)).fetchone()
            rank = {"SKIP_RESEARCH": 0, "LIGHT_RESEARCH": 1, "DEEP_RESEARCH": 2}
            classification = decision.classification
            persisted_scope_digest = current_digest
            persisted_skip_justification = decision.skip_justification
            scope_override_reasons = list(decision.override_reasons)
            if decision.scope_digest != current_digest or (old and old["scope_digest"] != current_digest):
                # Decisions must be scored against the authoritative immutable
                # WorkItem/Spec scope read under this same BEGIN IMMEDIATE lock.
                classification = "DEEP_RESEARCH"
                status, dossier_ref, brief_json = "BLOCKED", None, None
                persisted_skip_justification = None
                reason = "scope_changed" if old else "scope_mismatch_on_save"
                if reason not in scope_override_reasons:
                    scope_override_reasons.append(reason)
            elif old and rank[classification] < rank[old["classification"]]:
                classification = old["classification"]
                status, dossier_ref, brief_json = "BLOCKED", None, None
                persisted_skip_justification = None
            conn.execute("""INSERT INTO work_item_research_gates
                (work_item_id,classification,score,override_reasons_json,evidence_dossier_ref,research_brief_json,decision_status,scope_digest,scores_json,skip_justification,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(work_item_id) DO UPDATE SET
                classification=excluded.classification,score=excluded.score,override_reasons_json=excluded.override_reasons_json,
                evidence_dossier_ref=excluded.evidence_dossier_ref,research_brief_json=excluded.research_brief_json,
                decision_status=excluded.decision_status,scope_digest=excluded.scope_digest,scores_json=excluded.scores_json,
                skip_justification=excluded.skip_justification,updated_at=excluded.updated_at""",
                (work_item_id, classification, decision.score, json.dumps(scope_override_reasons), dossier_ref, brief_json, status, persisted_scope_digest, json.dumps(decision.scores, sort_keys=True), persisted_skip_justification, _utc_now()))
            row = conn.execute("SELECT * FROM work_item_research_gates WHERE work_item_id=?", (work_item_id,)).fetchone()
            conn.execute("COMMIT")
            return dict(row)
        except BaseException:
            if conn.in_transaction: conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def get_current_research_scope(self, work_item_id: str) -> Dict[str, Any]:
        """Return the authoritative WorkItem record and latest immutable Spec scope."""
        validate_work_item_id(work_item_id)
        conn = self._connect()
        try:
            item = conn.execute(
                "SELECT work_item_id,github_repository_full_name,github_issue_number,github_issue_url,github_ref_state,kind FROM work_items WHERE work_item_id=?",
                (work_item_id,),
            ).fetchone()
            if item is None:
                raise NotAuthorized()
            spec = conn.execute(
                "SELECT * FROM work_item_specs WHERE work_item_id=? ORDER BY spec_version DESC LIMIT 1",
                (work_item_id,),
            ).fetchone()
            if spec is None:
                return {"work_item": dict(item), "spec": None}
            spec_data = dict(spec)
            for field in ("non_goals", "acceptance_criteria", "dependency_work_item_ids"):
                spec_data[field] = json.loads(spec_data[field])
            return {"work_item": dict(item), "spec": spec_data}
        finally:
            conn.close()

    @staticmethod
    def get_research_gate_for_current_scope_on_connection(conn: sqlite3.Connection, work_item_id: str) -> Optional[Dict[str, Any]]:
        """Read/invalidate using the caller's transaction and WorkItem DB connection."""
        from src.session_ops.research_gate import scope_digest
        validate_work_item_id(work_item_id)
        item = conn.execute(
            "SELECT work_item_id,github_repository_full_name,github_issue_number,github_issue_url,github_ref_state,kind FROM work_items WHERE work_item_id=?",
            (work_item_id,),
        ).fetchone()
        if item is None:
            raise NotAuthorized()
        spec = conn.execute(
            "SELECT * FROM work_item_specs WHERE work_item_id=? ORDER BY spec_version DESC LIMIT 1",
            (work_item_id,),
        ).fetchone()
        current_scope = {"work_item": dict(item), "spec": None}
        if spec is not None:
            spec_data = dict(spec)
            for field in ("non_goals", "acceptance_criteria", "dependency_work_item_ids"):
                spec_data[field] = json.loads(spec_data[field])
            current_scope["spec"] = spec_data
        current_digest = scope_digest(current_scope)
        row = conn.execute("SELECT * FROM work_item_research_gates WHERE work_item_id=?", (work_item_id,)).fetchone()
        if row is not None and row["scope_digest"] != current_digest:
            reasons = json.loads(row["override_reasons_json"])
            if "scope_changed" not in reasons:
                reasons.append("scope_changed")
            conn.execute(
                """UPDATE work_item_research_gates
                   SET classification='DEEP_RESEARCH', decision_status='BLOCKED',
                       evidence_dossier_ref=NULL, research_brief_json=NULL,
                       scope_digest=?, override_reasons_json=?, skip_justification=NULL,
                       updated_at=? WHERE work_item_id=?""",
                (current_digest, json.dumps(reasons), _utc_now(), work_item_id),
            )
        row = conn.execute("SELECT * FROM work_item_research_gates WHERE work_item_id=?", (work_item_id,)).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["override_reasons"] = json.loads(result["override_reasons_json"])
        result["scores"] = json.loads(result["scores_json"])
        result["research_brief"] = json.loads(result["research_brief_json"]) if result["research_brief_json"] else None
        return result

    def get_research_gate_for_current_scope(self, work_item_id: str) -> Optional[Dict[str, Any]]:
        """Read gate and authoritative WorkItem/Spec scope under one write lock."""
        validate_work_item_id(work_item_id)
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            result = self.get_research_gate_for_current_scope_on_connection(conn, work_item_id)
            conn.execute("COMMIT")
            return result
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def get_research_gate(self, work_item_id: str, *, current_scope: Any = None) -> Optional[Dict[str, Any]]:
        from src.session_ops.research_gate import scope_digest
        validate_work_item_id(work_item_id)
        conn = self._connect()
        try:
            if current_scope is not None:
                current_digest = scope_digest(current_scope)
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM work_item_research_gates WHERE work_item_id=?", (work_item_id,)).fetchone()
                if row is not None and row["scope_digest"] != current_digest:
                    reasons = json.loads(row["override_reasons_json"])
                    if "scope_changed" not in reasons:
                        reasons.append("scope_changed")
                    conn.execute(
                        """UPDATE work_item_research_gates
                           SET classification='DEEP_RESEARCH', decision_status='BLOCKED',
                               evidence_dossier_ref=NULL, research_brief_json=NULL,
                               scope_digest=?, override_reasons_json=?,
                               skip_justification=NULL, updated_at=?
                           WHERE work_item_id=?""",
                        (current_digest, json.dumps(reasons), _utc_now(), work_item_id),
                    )
                conn.execute("COMMIT")
            row = conn.execute("SELECT * FROM work_item_research_gates WHERE work_item_id=?", (work_item_id,)).fetchone()
            if row is None:
                return None
            result = dict(row)
            result["override_reasons"] = json.loads(result["override_reasons_json"])
            result["scores"] = json.loads(result["scores_json"])
            result["research_brief"] = json.loads(result["research_brief_json"]) if result["research_brief_json"] else None
            return result
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def require_research_ready(self, work_item_id: str, *, current_scope: Any = None) -> Dict[str, Any]:
        gate = self.get_research_gate(work_item_id, current_scope=current_scope)
        if gate is None or gate["decision_status"] != "READY":
            raise AuthorityError("research gate is missing, stale, or BLOCKED")
        return gate

    def _connect(self) -> sqlite3.Connection:
        prepare_private_sqlite_path(self.database_path)
        conn = sqlite3.connect(
            str(self.database_path),
            isolation_level=None,
            timeout=DB_TIMEOUT_SECONDS,
        )
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA busy_timeout = 10000")
            secure_sqlite_artifacts(self.database_path)
            return conn
        except BaseException:
            conn.close()
            raise

    def connection_factory(self):
        """Return a callable that opens a configured connection for background workers."""
        return self._connect

    def audit_orphans(self) -> OrphanReport:
        """Report pre-existing WorkItems with no owner; never deletes or repairs."""
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT w.work_item_id FROM work_items AS w "
                "LEFT JOIN work_item_owners AS o "
                "ON o.work_item_id = w.work_item_id "
                "WHERE o.work_item_id IS NULL ORDER BY w.work_item_id"
            ).fetchall()
            return OrphanReport(tuple(row["work_item_id"] for row in rows))
        finally:
            conn.close()

    def _audit(
        self,
        conn: sqlite3.Connection,
        principal: Principal,
        action: str,
        work_item_id: Optional[str] = None,
        session_id: Optional[str] = None,
        link_id: Optional[str] = None,
        target_principal_id: Optional[str] = None,
        scope: Optional[str] = None,
        request_id: Optional[str] = None,
    ) -> None:
        conn.execute(
            "INSERT INTO authority_audit_events "
            "(audit_id, tenant_id, principal_id, action, work_item_id, "
            "session_id, link_id, target_principal_id, scope, outcome, request_id, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'success', ?, ?)",
            (
                "ae_" + str(uuid.uuid4()),
                principal.tenant_id,
                principal.principal_id,
                action,
                work_item_id,
                session_id,
                link_id,
                target_principal_id,
                scope,
                request_id,
                _utc_now(),
            ),
        )

    @staticmethod
    def _operation_begin(
        conn: sqlite3.Connection,
        principal: Principal,
        tool_name: str,
        idempotency_key: Optional[str],
        arguments: Dict[str, Any],
    ) -> Any:
        """Reserve or replay a receipt inside the domain mutation transaction."""
        if idempotency_key is None:
            return _NO_OPERATION_RECEIPT
        if (
            not isinstance(idempotency_key, str)
            or not idempotency_key
            or len(idempotency_key) > 256
        ):
            raise AuthorityError("operation idempotency_key must be 1..256 characters")
        canonical = json.dumps(
            arguments, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        row = conn.execute(
            "SELECT argument_digest, state, result_json "
            "FROM authority_operation_receipts "
            "WHERE tenant_id = ? AND principal_id = ? AND tool_name = ? AND request_id = ?",
            (principal.tenant_id, principal.principal_id, tool_name, idempotency_key),
        ).fetchone()
        if row is not None:
            if row["argument_digest"] != digest:
                raise AuthorityError(
                    "operation idempotency_key conflicts with a different argument payload"
                )
            if row["state"] != "completed" or row["result_json"] is None:
                raise AuthorityError(
                    "operation outcome is indeterminate; reconciliation is required"
                )
            return json.loads(row["result_json"])
        conn.execute(
            "INSERT INTO authority_operation_receipts "
            "(tenant_id, principal_id, tool_name, request_id, argument_digest, "
            "state, result_json, created_at, completed_at) "
            "VALUES (?, ?, ?, ?, ?, 'in_progress', NULL, ?, NULL)",
            (
                principal.tenant_id, principal.principal_id, tool_name,
                idempotency_key, digest, _utc_now(),
            ),
        )
        return _NO_OPERATION_RECEIPT

    @staticmethod
    def _operation_complete(
        conn: sqlite3.Connection,
        principal: Principal,
        tool_name: str,
        idempotency_key: Optional[str],
        result: Any,
    ) -> None:
        if idempotency_key is None:
            return
        encoded = json.dumps(
            result, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        changed = conn.execute(
            "UPDATE authority_operation_receipts "
            "SET state = 'completed', result_json = ?, completed_at = ? "
            "WHERE tenant_id = ? AND principal_id = ? AND tool_name = ? "
            "AND request_id = ? AND state = 'in_progress'",
            (
                encoded, _utc_now(), principal.tenant_id, principal.principal_id,
                tool_name, idempotency_key,
            ),
        ).rowcount
        if changed != 1:
            raise AuthorityError("operation receipt could not be completed atomically")

    def list_audit_events(self, work_item_id: str) -> List[Dict[str, Any]]:
        """Administrative/test inspection helper; not intended as a remote tool."""
        validate_work_item_id(work_item_id)
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT audit_id, tenant_id, principal_id, action, work_item_id, "
                "session_id, link_id, target_principal_id, scope, outcome, request_id, created_at "
                "FROM authority_audit_events WHERE work_item_id = ? "
                "ORDER BY created_at, audit_id",
                (work_item_id,),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def _require(
        self,
        conn: sqlite3.Connection,
        principal: Principal,
        work_item_id: str,
        scope: Scope,
    ) -> None:
        row = conn.execute(
            "SELECT o.tenant_id, o.owner_principal_id "
            "FROM work_item_owners AS o "
            "JOIN work_items AS w ON w.work_item_id = o.work_item_id "
            "WHERE o.work_item_id = ?",
            (work_item_id,),
        ).fetchone()
        if row is None or row["tenant_id"] != principal.tenant_id:
            raise NotAuthorized()
        if row["owner_principal_id"] == principal.principal_id:
            return
        grant = conn.execute(
            "SELECT 1 FROM work_item_grants "
            "WHERE work_item_id = ? AND principal_id = ? AND scope = ?",
            (work_item_id, principal.principal_id, scope),
        ).fetchone()
        if grant is None:
            raise NotAuthorized()

    def _require_owner(
        self, conn: sqlite3.Connection, principal: Principal, work_item_id: str
    ) -> None:
        row = conn.execute(
            "SELECT tenant_id, owner_principal_id FROM work_item_owners "
            "WHERE work_item_id = ?",
            (work_item_id,),
        ).fetchone()
        if (
            row is None
            or row["tenant_id"] != principal.tenant_id
            or row["owner_principal_id"] != principal.principal_id
        ):
            raise NotAuthorized()

    def require_owner(self, principal: Principal, work_item_id: str) -> None:
        """Require the immutable owner identity for an owner-only operation."""
        validate_work_item_id(work_item_id)
        conn = self._connect()
        try:
            self._require_owner(conn, principal, work_item_id)
        finally:
            conn.close()

    def _resolve_grant_target(self, principal: Principal, target: str) -> PrincipalRecord:
        _validate_principal_id(target, "target_principal_id")
        try:
            record = self._principal_directory.resolve(target)
        except Exception as exc:
            raise PrincipalDirectoryUnavailable("principal directory lookup failed") from exc
        if (
            record is None
            or not record.enabled
            or record.principal_id != target
            or record.tenant_id != principal.tenant_id
        ):
            raise InvalidPrincipal("grant target is unknown, disabled, or outside tenant")
        return record

    def _has_active_coordinator_assignment(
        self,
        conn: sqlite3.Connection,
        principal: Principal,
        work_item_id: str,
    ) -> bool:
        """Return whether principal has an active coordinator assignment."""
        row = conn.execute(
            """
            SELECT 1
            FROM session_assignments
            WHERE tenant_id = ?
              AND work_item_id = ?
              AND assignee_principal_id = ?
              AND role = 'coordinator'
              AND status = 'active'
            LIMIT 1
            """,
            (
                principal.tenant_id,
                work_item_id,
                principal.principal_id,
            ),
        ).fetchone()
        return row is not None

    def _active_assignment_for_session(
        self,
        conn: sqlite3.Connection,
        principal: Principal,
        session_id: str,
        link_id: str,
        work_item_id: Optional[str] = None,
        role: Optional[str] = None,
    ) -> Optional[sqlite3.Row]:
        """Find this principal's exact active assignment-bound SessionLink."""
        validate_conversation_id(session_id)
        validate_link_id(link_id)
        if work_item_id is not None:
            validate_work_item_id(work_item_id)
        if role is not None:
            _validate_assignment_role(role)

        sql = (
            "SELECT assignment_id, tenant_id, work_item_id, "
            "assignee_principal_id, role, generation, status, created_at, "
            "revoked_at, session_id, link_id "
            "FROM session_assignments "
            "WHERE tenant_id = ? "
            "AND assignee_principal_id = ? "
            "AND status = 'active' "
            "AND session_id = ? "
            "AND link_id = ?"
        )
        params: List[Any] = [
            principal.tenant_id,
            principal.principal_id,
            session_id,
            link_id,
        ]
        if work_item_id is not None:
            sql += " AND work_item_id = ?"
            params.append(work_item_id)
        if role is not None:
            sql += " AND role = ?"
            params.append(role)

        return conn.execute(sql + " LIMIT 1", params).fetchone()

    def create_assignment(
        self,
        principal: Principal,
        work_item_id: str,
        assignee_principal_id: str,
        role: str,
        *,
        session_id: Optional[str] = None,
        request_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> SessionAssignment:
        """Create or replace an assignment slot. Only the WorkItem Owner may do so."""
        validate_work_item_id(work_item_id)
        _validate_principal_id(assignee_principal_id, "assignee_principal_id")
        _validate_assignment_role(role)

        if session_id is not None:
            validate_conversation_id(session_id)

        operation_id = (
            idempotency_key if idempotency_key is not None else request_id
        )
        arguments = {
            "work_item_id": work_item_id,
            "assignee_principal_id": assignee_principal_id,
            "role": role,
            "session_id": session_id,
        }

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._require_owner(conn, principal, work_item_id)

            owner = conn.execute(
                "SELECT tenant_id, owner_principal_id "
                "FROM work_item_owners WHERE work_item_id = ?",
                (work_item_id,),
            ).fetchone()
            if owner is None or owner["tenant_id"] != principal.tenant_id:
                raise NotAuthorized()

            # The immutable WorkItem Owner is already tenant-authorized by
            # the ownership row. Every other assignee must be resolved through
            # the trusted directory.
            if assignee_principal_id != owner["owner_principal_id"]:
                self._resolve_grant_target(principal, assignee_principal_id)

            replay = self._operation_begin(
                conn,
                principal,
                "session.assignment.create",
                operation_id,
                arguments,
            )
            if replay is not _NO_OPERATION_RECEIPT:
                conn.execute("COMMIT")
                return SessionAssignment(**replay)

            item = conn.execute(
                "SELECT status FROM work_items WHERE work_item_id = ?",
                (work_item_id,),
            ).fetchone()
            if item is None:
                raise NotAuthorized()
            if item["status"] in TERMINAL_STATUSES:
                raise InvalidTransition(
                    "terminal WorkItem cannot receive a Session Assignment"
                )

            active = conn.execute(
                """
                SELECT assignment_id
                FROM session_assignments
                WHERE work_item_id = ?
                  AND assignee_principal_id = ?
                  AND role = ?
                  AND status = 'active'
                """,
                (work_item_id, assignee_principal_id, role),
            ).fetchone()

            if active is not None:
                changed = conn.execute(
                    """
                    UPDATE session_assignments
                    SET status = 'superseded'
                    WHERE assignment_id = ?
                      AND status = 'active'
                    """,
                    (active["assignment_id"],),
                ).rowcount
                if changed != 1:
                    raise AuthorityError(
                        "active assignment changed during replacement"
                    )

            generation_row = conn.execute(
                """
                SELECT COALESCE(MAX(generation), 0) + 1 AS next_generation
                FROM session_assignments
                WHERE work_item_id = ?
                  AND assignee_principal_id = ?
                  AND role = ?
                """,
                (work_item_id, assignee_principal_id, role),
            ).fetchone()
            generation = validate_assignment_generation(
                generation_row["next_generation"]
            )

            assignment = SessionAssignment(
                assignment_id="asg_" + str(uuid.uuid4()),
                tenant_id=principal.tenant_id,
                work_item_id=work_item_id,
                assignee_principal_id=assignee_principal_id,
                role=role,
                generation=generation,
                status="active",
                created_at=_utc_now(),
                revoked_at=None,
                session_id=None,
                link_id=None,
            )

            conn.execute(
                """
                INSERT INTO session_assignments (
                    assignment_id,
                    tenant_id,
                    work_item_id,
                    assignee_principal_id,
                    role,
                    generation,
                    status,
                    created_at,
                    revoked_at,
                    session_id,
                    link_id
                )
                VALUES (?, ?, ?, ?, ?, ?, 'active', ?, NULL, NULL, NULL)
                """,
                (
                    assignment.assignment_id,
                    assignment.tenant_id,
                    assignment.work_item_id,
                    assignment.assignee_principal_id,
                    assignment.role,
                    assignment.generation,
                    assignment.created_at,
                ),
            )

            self._audit(
                conn,
                principal,
                "session.assignment.create",
                work_item_id=work_item_id,
                session_id=session_id,
                target_principal_id=assignee_principal_id,
                scope=role,
                request_id=request_id,
            )

            result = {
                "assignment_id": assignment.assignment_id,
                "tenant_id": assignment.tenant_id,
                "work_item_id": assignment.work_item_id,
                "assignee_principal_id": assignment.assignee_principal_id,
                "role": assignment.role,
                "generation": assignment.generation,
                "status": assignment.status,
                "created_at": assignment.created_at,
                "revoked_at": assignment.revoked_at,
                "session_id": assignment.session_id,
                "link_id": assignment.link_id,
            }
            self._operation_complete(
                conn,
                principal,
                "session.assignment.create",
                operation_id,
                result,
            )
            conn.execute("COMMIT")
            return assignment
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def revoke_assignment(
        self,
        principal: Principal,
        assignment_id: str,
        *,
        request_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> SessionAssignment:
        """Revoke an assignment. Only its WorkItem Owner may do so."""
        validate_assignment_id(assignment_id)

        operation_id = (
            idempotency_key if idempotency_key is not None else request_id
        )
        arguments = {"assignment_id": assignment_id}

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """
                SELECT assignment_id, tenant_id, work_item_id,
                       assignee_principal_id, role, generation, status,
                       created_at, revoked_at, session_id, link_id
                FROM session_assignments
                WHERE assignment_id = ?
                """,
                (assignment_id,),
            ).fetchone()
            if row is None:
                raise NotAuthorized()

            self._require_owner(conn, principal, row["work_item_id"])
            if row["tenant_id"] != principal.tenant_id:
                raise NotAuthorized()

            replay = self._operation_begin(
                conn,
                principal,
                "session.assignment.revoke",
                operation_id,
                arguments,
            )
            if replay is not _NO_OPERATION_RECEIPT:
                conn.execute("COMMIT")
                return SessionAssignment(**replay)

            if row["status"] == "active":
                revoked_at = _utc_now()
                changed = conn.execute(
                    """
                    UPDATE session_assignments
                    SET status = 'revoked', revoked_at = ?
                    WHERE assignment_id = ?
                      AND status = 'active'
                    """,
                    (revoked_at, assignment_id),
                ).rowcount
                if changed != 1:
                    raise AuthorityError(
                        "active assignment changed during revocation"
                    )
            elif row["status"] == "revoked":
                revoked_at = row["revoked_at"]
            else:
                raise AuthorityError(
                    "only an active assignment can be revoked"
                )

            self._audit(
                conn,
                principal,
                "session.assignment.revoke",
                work_item_id=row["work_item_id"],
                session_id=row["session_id"],
                link_id=row["link_id"],
                target_principal_id=row["assignee_principal_id"],
                scope=row["role"],
                request_id=request_id,
            )

            result = {
                "assignment_id": row["assignment_id"],
                "tenant_id": row["tenant_id"],
                "work_item_id": row["work_item_id"],
                "assignee_principal_id": row["assignee_principal_id"],
                "role": row["role"],
                "generation": row["generation"],
                "status": "revoked",
                "created_at": row["created_at"],
                "revoked_at": revoked_at,
                "session_id": row["session_id"],
                "link_id": row["link_id"],
            }
            self._operation_complete(
                conn,
                principal,
                "session.assignment.revoke",
                operation_id,
                result,
            )
            conn.execute("COMMIT")
            return SessionAssignment(**result)
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def get_assignment(
        self,
        principal: Principal,
        assignment_id: str,
    ) -> SessionAssignment:
        """Get an assignment as its Owner, active Coordinator, or assignee."""
        validate_assignment_id(assignment_id)
        conn = self._connect()
        try:
            conn.execute("BEGIN")
            row = conn.execute(
                """
                SELECT assignment_id, tenant_id, work_item_id,
                       assignee_principal_id, role, generation, status,
                       created_at, revoked_at, session_id, link_id
                FROM session_assignments
                WHERE assignment_id = ?
                """,
                (assignment_id,),
            ).fetchone()
            if row is None or row["tenant_id"] != principal.tenant_id:
                raise NotAuthorized()

            is_assignee = (
                row["assignee_principal_id"] == principal.principal_id
            )
            is_owner = False
            try:
                self._require_owner(conn, principal, row["work_item_id"])
                is_owner = True
            except NotAuthorized:
                pass

            is_coordinator = self._has_active_coordinator_assignment(
                conn, principal, row["work_item_id"]
            )

            if not (is_assignee or is_owner or is_coordinator):
                raise NotAuthorized()

            result = _row_to_assignment(row)
            conn.execute("COMMIT")
            return result
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def list_assignments(
        self,
        principal: Principal,
        work_item_id: str,
        *,
        include_inactive: bool = False,
    ) -> List[SessionAssignment]:
        """List assignments as Owner/Coordinator, or only the caller's own."""
        validate_work_item_id(work_item_id)
        conn = self._connect()
        try:
            conn.execute("BEGIN")

            owner = False
            try:
                self._require_owner(conn, principal, work_item_id)
                owner = True
            except NotAuthorized:
                pass

            coordinator = self._has_active_coordinator_assignment(
                conn, principal, work_item_id
            )

            assignee = conn.execute(
                """
                SELECT 1
                FROM session_assignments
                WHERE tenant_id = ?
                  AND work_item_id = ?
                  AND assignee_principal_id = ?
                LIMIT 1
                """,
                (
                    principal.tenant_id,
                    work_item_id,
                    principal.principal_id,
                ),
            ).fetchone() is not None

            if not (owner or coordinator or assignee):
                raise NotAuthorized()

            sql = (
                "SELECT assignment_id, tenant_id, work_item_id, "
                "assignee_principal_id, role, generation, status, "
                "created_at, revoked_at, session_id, link_id "
                "FROM session_assignments "
                "WHERE tenant_id = ? AND work_item_id = ?"
            )
            params: List[Any] = [principal.tenant_id, work_item_id]

            if not include_inactive:
                sql += " AND status = 'active'"

            if not (owner or coordinator):
                sql += " AND assignee_principal_id = ?"
                params.append(principal.principal_id)

            sql += " ORDER BY assignee_principal_id, role, generation"

            rows = conn.execute(sql, params).fetchall()
            conn.execute("COMMIT")
            return [_row_to_assignment(row) for row in rows]
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def classify_session_link(
        self,
        principal: Principal,
        session_id: str,
    ) -> Optional[Dict[str, Any]]:
        """Classify a visible active link without exposing invisible sessions."""
        validate_conversation_id(session_id)
        conn = self._connect()
        try:
            conn.execute("BEGIN")
            link = conn.execute(
                """
                SELECT s.link_id, s.session_id, s.work_item_id,
                       s.linked_at, s.unlinked_at
                FROM session_links AS s
                JOIN work_items AS w ON w.work_item_id = s.work_item_id
                WHERE s.session_id = ?
                  AND s.unlinked_at IS NULL
                  AND w.status NOT IN ('completed', 'cancelled')
                """,
                (session_id,),
            ).fetchone()

            if link is None:
                conn.execute("COMMIT")
                return None

            retired = conn.execute(
                "SELECT 1 FROM session_retirements WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if retired is not None:
                conn.execute("COMMIT")
                return None

            is_owner = False
            try:
                self._require_owner(conn, principal, link["work_item_id"])
                is_owner = True
            except NotAuthorized:
                pass

            is_coordinator = self._has_active_coordinator_assignment(
                conn, principal, link["work_item_id"]
            )

            if not (is_owner or is_coordinator):
                # An assignee may classify only the exact SessionLink pinned
                # to their own active assignment.
                assignment = self._active_assignment_for_session(
                    conn,
                    principal,
                    session_id,
                    link["link_id"],
                    link["work_item_id"],
                )
                if assignment is None:
                    conn.execute("COMMIT")
                    return None
            else:
                assignment = conn.execute(
                    """
                    SELECT assignment_id, tenant_id, work_item_id,
                           assignee_principal_id, role, generation, status,
                           created_at, revoked_at, session_id, link_id
                    FROM session_assignments
                    WHERE tenant_id = ?
                      AND work_item_id = ?
                      AND session_id = ?
                      AND link_id = ?
                      AND status = 'active'
                    ORDER BY role, assignee_principal_id
                    LIMIT 1
                    """,
                    (
                        principal.tenant_id,
                        link["work_item_id"],
                        session_id,
                        link["link_id"],
                    ),
                ).fetchone()

            if assignment is not None:
                result = {
                    "classification": "assigned",
                    "assignment": _row_to_assignment(assignment),
                    "link": _row_to_session_link(link),
                }
            elif is_owner:
                result = {
                    "classification": LINK_CLASSIFICATION_UNASSIGNED_LEGACY,
                    "assignment": None,
                    "link": _row_to_session_link(link),
                }
            else:
                conn.execute("COMMIT")
                return None

            conn.execute("COMMIT")
            return result
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    # -- WorkItem operations -------------------------------------------------

    def create_work_item(
        self,
        principal: Principal,
        request_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        issue_ref: GitHubIssueRef | None = None,
        kind: Optional[str] = None,
        title: str | None = None,
        summary: str | None = None,
    ) -> WorkItem:
        """Create WorkItem and owner row atomically; no intermediate orphan."""
        title = validate_work_item_text(title, "title", 120)
        summary = validate_work_item_text(summary, "summary", 500)
        normalized_ref = (
            validate_github_issue_ref(issue_ref)
            if issue_ref is not None
            else None
        )
        resolved_kind = (
            kind
            if kind is not None
            else ("development" if normalized_ref is not None else "operational")
        )
        if resolved_kind not in CREATABLE_WORK_ITEM_KINDS:
            raise InvalidWorkItemKind(resolved_kind)
        if resolved_kind == "development" and normalized_ref is None:
            raise InvalidWorkItemKind(
                "development WorkItems require a linked GitHub Issue"
            )
        operation_id = idempotency_key if idempotency_key is not None else request_id
        now = _utc_now()
        work_item_id = "wi_" + str(uuid.uuid4())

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

        operation_arguments = {
            "github_repository_full_name": repository_full_name,
            "github_issue_number": issue_number,
            "github_issue_url": issue_url,
            "github_ref_state": github_ref_state,
            "kind": resolved_kind,
            "title": title,
            "summary": summary,
        }

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            replay = self._operation_begin(
                conn,
                principal,
                "work_item.create",
                operation_id,
                operation_arguments,
            )
            if replay is not _NO_OPERATION_RECEIPT:
                conn.execute("COMMIT")
                return _work_item_from_receipt(replay)

            # Keep WorkItem and owner creation in this same transaction.
            # Calling the raw store here would open a second SQLite connection
            # while this transaction holds the write lock and would break the
            # no-orphan atomicity guarantee.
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
                is_issue_duplicate = (
                    normalized_ref is not None
                    and (
                        "ux_work_items_github_issue" in message
                        or (
                            "UNIQUE constraint failed: "
                            "work_items.github_repository_full_name, "
                            "work_items.github_issue_number"
                        ) in message
                    )
                )
                if is_issue_duplicate:
                    raise DuplicateGitHubIssueRef(
                        "GitHub issue already linked: "
                        f"{normalized_ref.repository_full_name}"
                        f"#{normalized_ref.issue_number}"
                    ) from exc
                raise
            conn.execute(
                "INSERT INTO work_item_owners"
                "(work_item_id, tenant_id, owner_principal_id, created_at) "
                "VALUES (?, ?, ?, ?)",
                (work_item_id, principal.tenant_id, principal.principal_id, now),
            )
            self._audit(
                conn, principal, "work_item.create", work_item_id=work_item_id,
                request_id=request_id,
            )
            self._operation_complete(
                conn,
                principal,
                "work_item.create",
                operation_id,
                {
                    "work_item_id": work_item_id,
                    "status": "active",
                    "created_at": now,
                    "updated_at": now,
                    **operation_arguments,
                },
            )
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

        return WorkItem(
            work_item_id,
            "active",
            now,
            now,
            github_issue_ref=normalized_ref,
            github_ref_state=github_ref_state,
            kind=resolved_kind,
            title=title,
            summary=summary,
        )

    def get_work_item(self, principal: Principal, work_item_id: str) -> WorkItem:
        validate_work_item_id(work_item_id)
        conn = self._connect()
        try:
            self._require(conn, principal, work_item_id, "read")
            row = conn.execute(
                "SELECT work_item_id, status, created_at, updated_at, "
                "github_repository_full_name, github_issue_number, "
                "github_issue_url, github_ref_state, kind, title, summary "
                "FROM work_items WHERE work_item_id = ?",
                (work_item_id,),
            ).fetchone()
            if row is None:
                raise NotAuthorized()
            return _row_to_work_item(row)
        finally:
            conn.close()

    def list_work_items(
        self,
        principal: Principal,
        *,
        status: Optional[WorkItemStatus] = None,
        limit: int = DEFAULT_PAGE_SIZE,
        cursor: Optional[str] = None,
        page_size: Optional[int] = None,
    ) -> Page:
        """Keyset-paginated visible WorkItems; legacy limit remains supported."""
        if page_size is not None:
            if limit != DEFAULT_PAGE_SIZE:
                raise AuthorityError("specify either limit or page_size, not both")
            limit = page_size
        limit = _validate_page_size(limit)
        if status is not None and status not in STATUSES:
            raise AuthorityError("unknown WorkItem status")
        decoded = _decode_cursor(cursor, "work_items")
        conn = self._connect()
        try:
            sql = (
                "SELECT w.work_item_id, w.status, w.created_at, w.updated_at, "
                "w.github_repository_full_name, w.github_issue_number, "
                "w.github_issue_url, w.github_ref_state, w.kind, "
                "w.title, w.summary "
                "FROM work_items AS w "
                "JOIN work_item_owners AS o ON o.work_item_id = w.work_item_id "
                "WHERE o.tenant_id = ? AND (o.owner_principal_id = ? OR EXISTS "
                "(SELECT 1 FROM work_item_grants AS g "
                "WHERE g.work_item_id = w.work_item_id "
                "AND g.principal_id = ? AND g.scope = 'read'))"
            )
            params: List[Any] = [
                principal.tenant_id, principal.principal_id, principal.principal_id
            ]
            if status is not None:
                sql += " AND w.status = ?"
                params.append(status)
            if decoded is not None:
                sql += " AND (w.updated_at < ? OR "
                sql += "(w.updated_at = ? AND w.work_item_id > ?))"
                params.extend(
                    [decoded["updated_at"], decoded["updated_at"], decoded["work_item_id"]]
                )
            sql += " ORDER BY w.updated_at DESC, w.work_item_id ASC LIMIT ?"
            params.append(limit + 1)
            rows = conn.execute(sql, params).fetchall()
        finally:
            conn.close()
        has_more = len(rows) > limit
        visible = rows[:limit]
        next_cursor = None
        if has_more and visible:
            last = visible[-1]
            next_cursor = _encode_cursor(
                {
                    "kind": "work_items",
                    "updated_at": last["updated_at"],
                    "work_item_id": last["work_item_id"],
                }
            )
        return Page((_row_to_work_item(row) for row in visible), next_cursor)

    def list_activity(
        self,
        principal: Principal,
        *,
        limit: int = 20,
        include_terminal: bool = False,
    ) -> dict[str, Any]:
        """Return a bounded activity snapshot for WorkItems visible to principal."""
        if type(limit) is not int or not 1 <= limit <= 50:
            raise AuthorityError("activity limit must be in 1..50")
        if type(include_terminal) is not bool:
            raise AuthorityError("include_terminal must be a boolean")

        now = _utc_now()
        conn = self._connect()
        try:
            conn.execute("BEGIN")
            sql = """
                SELECT
                    w.work_item_id, w.kind, w.status, w.title, w.summary,
                    w.github_repository_full_name, w.github_issue_number,
                    w.created_at, w.updated_at,
                    (
                        SELECT json_object(
                            'version', s.spec_version,
                            'objective', s.objective,
                            'scope', s.scope,
                            'priority', s.priority
                        )
                        FROM work_item_specs AS s
                        WHERE s.work_item_id = w.work_item_id
                        ORDER BY s.spec_version DESC
                        LIMIT 1
                    ) AS latest_spec
                FROM work_items AS w
                JOIN work_item_owners AS o
                  ON o.work_item_id = w.work_item_id
                WHERE o.tenant_id = ?
                  AND (
                      o.owner_principal_id = ?
                      OR EXISTS (
                          SELECT 1 FROM work_item_grants AS g
                          WHERE g.work_item_id = w.work_item_id
                            AND g.principal_id = ?
                            AND g.scope = 'read'
                      )
                  )
            """
            params: list[Any] = [
                principal.tenant_id,
                principal.principal_id,
                principal.principal_id,
            ]
            count_sql = """
                SELECT COUNT(*)
                FROM work_items AS w
                JOIN work_item_owners AS o
                  ON o.work_item_id = w.work_item_id
                WHERE o.tenant_id = ?
                  AND (
                      o.owner_principal_id = ?
                      OR EXISTS (
                          SELECT 1 FROM work_item_grants AS g
                          WHERE g.work_item_id = w.work_item_id
                            AND g.principal_id = ?
                            AND g.scope = 'read'
                      )
                  )
            """
            if not include_terminal:
                sql += " AND w.status IN ('active', 'paused')"
                count_sql += " AND w.status IN ('active', 'paused')"
            total_count = conn.execute(count_sql, params).fetchone()[0]
            sql += " ORDER BY w.updated_at DESC, w.work_item_id ASC LIMIT ?"
            visible = conn.execute(sql, (*params, limit)).fetchall()
            visible_ids = [row["work_item_id"] for row in visible]

            links: list[dict[str, Any]] = []
            assignments: list[dict[str, Any]] = []
            total_links = 0
            total_assignments = 0
            if visible_ids:
                placeholders = ",".join("?" for _ in visible_ids)
                total_links = conn.execute(
                    f"""
                    SELECT COUNT(*) FROM session_links
                    WHERE work_item_id IN ({placeholders})
                      AND unlinked_at IS NULL
                    """,
                    visible_ids,
                ).fetchone()[0]
                total_assignments = conn.execute(
                    f"""
                    SELECT COUNT(*) FROM session_assignments
                    WHERE work_item_id IN ({placeholders})
                      AND status = 'active'
                      AND session_id IS NOT NULL
                    """,
                    visible_ids,
                ).fetchone()[0]
                links = [
                    dict(row)
                    for row in conn.execute(
                        f"""
                        SELECT link_id, work_item_id, session_id, linked_at
                        FROM session_links
                        WHERE work_item_id IN ({placeholders})
                          AND unlinked_at IS NULL
                        ORDER BY linked_at DESC, link_id
                        LIMIT 200
                        """,
                        visible_ids,
                    ).fetchall()
                ]
                assignments = [
                    dict(row)
                    for row in conn.execute(
                        f"""
                        SELECT assignment_id, work_item_id, session_id, role, status
                        FROM session_assignments
                        WHERE work_item_id IN ({placeholders})
                          AND status = 'active'
                          AND session_id IS NOT NULL
                        ORDER BY created_at DESC, assignment_id
                        LIMIT 200
                        """,
                        visible_ids,
                    ).fetchall()
                ]
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

        items = []
        for row in visible:
            spec = json.loads(row["latest_spec"]) if row["latest_spec"] else None
            repository = row["github_repository_full_name"]
            issue_number = row["github_issue_number"]
            items.append({
                "work_item_id": row["work_item_id"],
                "kind": row["kind"],
                "status": row["status"],
                "title": row["title"],
                "summary": row["summary"],
                "github_issue_ref": (
                    {
                        "repository_full_name": repository,
                        "issue_number": issue_number,
                    }
                    if repository is not None and issue_number is not None
                    else None
                ),
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
                "spec_state": "present" if spec is not None else "missing",
                "spec": spec,
                "pr_bindings": [],
            })
        return {
            "items": items,
            "links": links,
            "assignments": assignments,
            "omitted_count": max(0, int(total_count) - len(visible)),
            "omitted_links": max(0, int(total_links) - len(links)),
            "omitted_assignments": max(
                0, int(total_assignments) - len(assignments)
            ),
            "as_of": now,
        }

    def set_status(
        self,
        principal: Principal,
        work_item_id: str,
        status: WorkItemStatus | None = None,
        expected_updated_at: Optional[str] = None,
        request_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        title: str | None = None,
        summary: str | None = None,
    ) -> WorkItem:
        validate_work_item_id(work_item_id)
        title = validate_work_item_text(title, "title", 120)
        summary = validate_work_item_text(summary, "summary", 500)
        if status is None and title is None and summary is None:
            raise AuthorityError(
                "at least one of status, title, or summary is required"
            )
        if status is not None and status not in STATUSES:
            raise InvalidTransition("unknown status: %r" % (status,))
        if status in TERMINAL_STATUSES:
            raise InvalidTransition(
                "terminal status requires an Owner Acceptance or cancellation operation"
            )
        operation_id = idempotency_key if idempotency_key is not None else request_id
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._require(conn, principal, work_item_id, "write")
            replay = self._operation_begin(
                conn, principal, "work_item.update", operation_id,
                {"work_item_id": work_item_id, "status": status,
                 "title": title, "summary": summary,
                 "expected_updated_at": expected_updated_at},
            )
            if replay is not _NO_OPERATION_RECEIPT:
                conn.execute("COMMIT")
                return _work_item_from_receipt(replay)
            row = conn.execute(
                "SELECT status, updated_at, title, summary "
                "FROM work_items WHERE work_item_id = ?",
                (work_item_id,),
            ).fetchone()
            if row is None:
                raise NotAuthorized()
            if expected_updated_at is not None and row["updated_at"] != expected_updated_at:
                raise AuthorityError("work item has changed; refresh and retry")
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
                    stored = conn.execute(
                        "SELECT work_item_id, status, created_at, updated_at, "
                        "github_repository_full_name, github_issue_number, "
                        "github_issue_url, github_ref_state, kind, title, summary "
                        "FROM work_items WHERE work_item_id = ?",
                        (work_item_id,),
                    ).fetchone()
                    result = {
                        key: stored[key]
                        for key in (
                            "work_item_id", "status", "created_at", "updated_at",
                            "github_repository_full_name", "github_issue_number",
                            "github_issue_url", "github_ref_state", "kind",
                            "title", "summary",
                        )
                    }
                    self._operation_complete(
                        conn, principal, "work_item.update", operation_id, result
                    )
                    conn.execute("COMMIT")
                    return _row_to_work_item(stored)
            if status is not None and current != status:
                if self._has_in_flight_work_item_submit(conn, work_item_id, principal.tenant_id, principal.principal_id):
                    raise InvalidTransition(
                        "WorkItem status cannot change while a submit Job is unresolved"
                    )
                if status not in ALLOWED_TRANSITIONS[current]:
                    raise InvalidTransition(
                        "transition %s -> %s is not allowed" % (current, status)
                    )
            if (
                (status is not None and current != status)
                or (title is not None and title != row["title"])
                or (summary is not None and summary != row["summary"])
            ):
                changed_at = _utc_now()
                conn.execute(
                    """
                    UPDATE work_items
                    SET status = COALESCE(?, status),
                        title = COALESCE(?, title),
                        summary = COALESCE(?, summary),
                        updated_at = ?
                    WHERE work_item_id = ?
                    """,
                    (status, title, summary, changed_at, work_item_id),
                )
            self._audit(
                conn, principal, "work_item.update", work_item_id=work_item_id,
                request_id=request_id,
            )
            stored = conn.execute(
                "SELECT work_item_id, status, created_at, updated_at, "
                "github_repository_full_name, github_issue_number, "
                "github_issue_url, github_ref_state, kind, title, summary "
                "FROM work_items WHERE work_item_id = ?",
                (work_item_id,),
            ).fetchone()
            result = {
                "work_item_id": stored["work_item_id"],
                "status": stored["status"],
                "created_at": stored["created_at"],
                "updated_at": stored["updated_at"],
                "github_repository_full_name": stored["github_repository_full_name"],
                "github_issue_number": stored["github_issue_number"],
                "github_issue_url": stored["github_issue_url"],
                "github_ref_state": stored["github_ref_state"],
                "kind": stored["kind"],
                "title": stored["title"],
                "summary": stored["summary"],
            }
            self._operation_complete(
                conn, principal, "work_item.update", operation_id, result
            )
            conn.execute("COMMIT")
            return _row_to_work_item(stored)
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    @staticmethod
    def _has_in_flight_work_item_submit(
        conn: sqlite3.Connection,
        work_item_id: str,
        tenant_id: str,
        principal_id: str,
    ) -> bool:
        """Fail closed for bound and orphaned submit Jobs in this owner scope.

        Call only while holding the caller's BEGIN IMMEDIATE transaction so
        status changes serialize with submit admission and Job claim. A submit
        Job without its Attempt row is still ambiguous durable evidence and
        must block owner status changes rather than disappear in an INNER JOIN.
        """
        required_tables = {
            "chatgpt_work_item_attempts",
            "chatgpt_jobs",
            "chatgpt_work_item_submit_receipts",
        }
        existing_tables = {
            row["name"]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
            if row["name"] in required_tables
        }
        if not existing_tables:
            return False
        if existing_tables != required_tables:
            raise AuthorityError("ChatGPT submit queue schema is incomplete")

        # These sets are derived from the CREATE TABLE definitions and every
        # column referenced by the two queries below. Validate all dependencies
        # before issuing either state query so partial schemas fail closed.
        required_columns = {
            "chatgpt_work_item_attempts": {
                "attempt_id", "job_id", "work_item_id", "operation",
                "tenant_id", "principal_id", "account", "conversation_id",
            },
            "chatgpt_jobs": {
                "job_id", "tenant_id", "principal_id", "operation",
                "status", "outcome_unknown",
            },
            "chatgpt_work_item_submit_receipts": {
                "job_id", "attempt_id", "work_item_id", "tenant_id",
                "principal_id", "account", "conversation_id",
                "session_link_id", "state",
            },
        }
        for table, required in required_columns.items():
            actual = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(%s)" % table)
            }
            if not required.issubset(actual):
                missing = ", ".join(sorted(required - actual))
                raise AuthorityError(
                    "ChatGPT submit queue schema is incomplete: %s missing %s"
                    % (table, missing)
                )
        # session_links is a pre-existing WorkItemStore dependency used by
        # the receipt identity query; do not let its absence leak as SQL error.
        session_link_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(session_links)")
        }
        if not {"link_id", "session_id", "work_item_id"}.issubset(session_link_columns):
            raise AuthorityError("ChatGPT submit queue schema is incomplete: session_links")
        inconsistent_receipt = conn.execute(
            "SELECT 1 FROM chatgpt_work_item_attempts AS a "
            "JOIN chatgpt_jobs AS j ON j.job_id = a.job_id "
            "LEFT JOIN chatgpt_work_item_submit_receipts AS r "
            "ON r.job_id = j.job_id AND r.attempt_id = a.attempt_id "
            "WHERE a.work_item_id = ? AND a.operation = 'work_item.submit.v1' "
            "AND (r.attempt_id IS NULL OR r.work_item_id != a.work_item_id "
            "OR r.tenant_id != a.tenant_id OR r.principal_id != a.principal_id "
            "OR r.account != a.account OR r.conversation_id != a.conversation_id "
            "OR r.session_link_id IS NULL OR NOT EXISTS ("
            "SELECT 1 FROM session_links s WHERE s.link_id=r.session_link_id "
            "AND s.session_id=a.conversation_id AND s.work_item_id=a.work_item_id)) LIMIT 1",
            (work_item_id,),
        ).fetchone()
        if inconsistent_receipt is not None:
            raise AuthorityError("WorkItem submit receipt is missing or inconsistent")
        return conn.execute(
            "SELECT 1 FROM chatgpt_jobs AS j "
            "LEFT JOIN chatgpt_work_item_attempts AS a ON a.job_id = j.job_id "
            "LEFT JOIN chatgpt_work_item_submit_receipts AS r "
            "ON r.job_id = j.job_id AND r.attempt_id = a.attempt_id "
            "WHERE j.tenant_id = ? AND j.principal_id = ? "
            "AND j.operation = 'work_item.submit.v1' "
            "AND (a.job_id IS NULL OR "
            "(a.work_item_id = ? AND a.operation = 'work_item.submit.v1')) "
            "AND (j.status IN ('queued', 'running') "
            "OR (j.status = 'failed' AND j.outcome_unknown = 1) "
            "OR (a.work_item_id = ? AND r.state IN "
            "('POST_STARTED','EVIDENCE_DURABLE','OUTCOME_UNKNOWN'))) LIMIT 1",
            (tenant_id, principal_id, work_item_id, work_item_id),
        ).fetchone() is not None

    def finish_work_item(
        self,
        principal: Principal,
        work_item_id: str,
        status: str,
        request_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> WorkItem:
        """Complete or cancel a WorkItem as its immutable owner.

        Terminal state, audit, session auto-unlinks, and the optional Events
        outbox row commit in one SQLite transaction. Delegated write grants
        never authorize terminal transitions.
        """
        validate_work_item_id(work_item_id)
        if status not in TERMINAL_STATUSES:
            raise InvalidTransition("terminal status must be completed or cancelled")
        tool_name = "work_item.finish"
        operation_id = idempotency_key if idempotency_key is not None else request_id
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._require_owner(conn, principal, work_item_id)
            replay = self._operation_begin(
                conn, principal, tool_name, operation_id,
                {"work_item_id": work_item_id, "status": status},
            )
            if replay is not _NO_OPERATION_RECEIPT:
                conn.execute("COMMIT")
                return _work_item_from_receipt(replay)
            row = conn.execute(
                "SELECT status FROM work_items WHERE work_item_id = ?",
                (work_item_id,),
            ).fetchone()
            if row is None:
                raise NotAuthorized()
            current = row["status"]
            if current in TERMINAL_STATUSES or status not in ALLOWED_TRANSITIONS[current]:
                raise InvalidTransition("work item cannot transition from %s to %s" % (current, status))
            # WorkItem submit is executed by the in-process ChatGPT queue, but
            # its durable Job rows live in the same SQLite database.  The
            # BEGIN IMMEDIATE above serializes this check with job admission
            # and claim: finishing first makes a later admission fail its
            # active-WorkItem check; admitting/claiming first makes finishing
            # fail here.  Keep this conditional for authority-only databases
            # which do not install the ChatGPT queue schema.
            if self._has_in_flight_work_item_submit(conn, work_item_id, principal.tenant_id, principal.principal_id):
                raise InvalidTransition(
                    "WorkItem cannot finish while a submit Job is unresolved"
                )
            changed_at = _utc_now()
            conn.execute(
                "UPDATE work_items SET status = ?, updated_at = ? WHERE work_item_id = ?",
                (status, changed_at, work_item_id),
            )
            active_links = conn.execute(
                "SELECT link_id, session_id FROM session_links "
                "WHERE work_item_id = ? AND unlinked_at IS NULL "
                "ORDER BY linked_at, link_id",
                (work_item_id,),
            ).fetchall()
            # A WorkItem terminal transition is not a ChatGPT Job terminal
            # transition. Do not manufacture a Job event using work_item_id
            # as job_id; Job events are emitted only by chatgpt_jobs status
            # transitions in the shared database transaction.
            if self._completion_event_publisher is not None:
                owner = conn.execute(
                    "SELECT tenant_id, owner_principal_id FROM work_item_owners WHERE work_item_id = ?",
                    (work_item_id,),
                ).fetchone()
                if owner is None:
                    raise AuthorityError("WorkItem owner is missing")
                self._completion_event_publisher(
                    conn,
                    tenant_id=owner["tenant_id"],
                    principal_id=owner["owner_principal_id"],
                    work_item_id=work_item_id,
                    status=status,
                    completed_at=changed_at,
                    source_conversation_ids=[link["session_id"] for link in active_links],
                )
            for link in active_links:
                changed = conn.execute(
                    "UPDATE session_links SET unlinked_at = ? WHERE link_id = ? AND unlinked_at IS NULL",
                    (changed_at, link["link_id"]),
                ).rowcount
                if changed != 1:
                    raise AuthorityError("active link changed during terminal transition")
                self._audit(
                    conn, principal, "session.auto_unlink_terminal",
                    work_item_id=work_item_id, session_id=link["session_id"],
                    link_id=link["link_id"], request_id=request_id,
                )
            self._audit(
                conn, principal, "work_item.complete" if status == "completed" else "work_item.cancel",
                work_item_id=work_item_id, request_id=request_id,
            )
            stored = conn.execute(
                "SELECT work_item_id, status, created_at, updated_at, "
                "github_repository_full_name, github_issue_number, "
                "github_issue_url, github_ref_state, kind, title, summary "
                "FROM work_items WHERE work_item_id = ?",
                (work_item_id,),
            ).fetchone()
            result = {
                "work_item_id": stored["work_item_id"], "status": stored["status"],
                "created_at": stored["created_at"], "updated_at": stored["updated_at"],
                "github_repository_full_name": stored["github_repository_full_name"],
                "github_issue_number": stored["github_issue_number"],
                "github_issue_url": stored["github_issue_url"],
                "github_ref_state": stored["github_ref_state"],
                "kind": stored["kind"],
                "title": stored["title"],
                "summary": stored["summary"],
            }
            self._operation_complete(conn, principal, tool_name, operation_id, result)
            conn.execute("COMMIT")
            if self._completion_event_notifier is not None:
                try:
                    self._completion_event_notifier()
                except Exception:
                    _LOGGER.exception("dispatcher notification failed after WorkItem commit")
            return _row_to_work_item(stored)
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def create_work_item_spec(
        self,
        principal: Principal,
        work_item_id: str,
        *,
        objective: str,
        scope: str,
        non_goals: Sequence[str],
        acceptance_criteria: Sequence[str],
        priority: str,
        dependency_work_item_ids: Sequence[str] = (),
        schema_version: int = 1,
        source_issue_updated_at: Optional[str] = None,
        source_issue_digest: Optional[str] = None,
        knowledge_commit: str,
        knowledge_digest: str,
        request_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> WorkItemSpec:
        validate_work_item_id(work_item_id)
        for field_name, value in (
            ("objective", objective),
            ("scope", scope),
            ("knowledge_commit", knowledge_commit),
        ):
            if not isinstance(value, str) or not value.strip():
                raise AuthorityError(f"{field_name} must be a non-empty string")
        if not isinstance(non_goals, Sequence) or isinstance(non_goals, (str, bytes)):
            raise AuthorityError("non_goals must be a sequence of strings")
        if any(not isinstance(item, str) for item in non_goals):
            raise AuthorityError("non_goals must contain only strings")
        if (
            not isinstance(acceptance_criteria, Sequence)
            or isinstance(acceptance_criteria, (str, bytes))
            or not acceptance_criteria
            or any(
                not isinstance(item, str) or not item.strip()
                for item in acceptance_criteria
            )
        ):
            raise AuthorityError(
                "acceptance_criteria must contain non-empty strings"
            )
        if priority not in SPEC_PRIORITIES:
            raise AuthorityError("unknown WorkItemSpec priority")
        if (
            isinstance(schema_version, bool)
            or not isinstance(schema_version, int)
            or schema_version < 1
        ):
            raise AuthorityError("schema_version must be a positive integer")
        if not isinstance(knowledge_digest, str) or not SHA256_HEX_RE.fullmatch(
            knowledge_digest
        ):
            raise AuthorityError("knowledge_digest must be 64 lowercase hex characters")
        if source_issue_digest is not None and (
            not isinstance(source_issue_digest, str)
            or not SHA256_HEX_RE.fullmatch(source_issue_digest)
        ):
            raise AuthorityError(
                "source_issue_digest must be 64 lowercase hex characters"
            )
        if not isinstance(dependency_work_item_ids, Sequence) or isinstance(
            dependency_work_item_ids, (str, bytes)
        ):
            raise AuthorityError("dependency_work_item_ids must be a sequence")
        dependencies = tuple(dependency_work_item_ids)
        for dependency_id in dependencies:
            validate_work_item_id(dependency_id)
        if len(dependencies) != len(set(dependencies)):
            raise AuthorityError("duplicate WorkItem dependencies are not allowed")
        if work_item_id in dependencies:
            raise InvalidTransition("WorkItem cannot depend on itself")

        operation_id = (
            idempotency_key if idempotency_key is not None else request_id
        )
        arguments = {
            "work_item_id": work_item_id,
            "objective": objective,
            "scope": scope,
            "non_goals": list(non_goals),
            "acceptance_criteria": list(acceptance_criteria),
            "priority": priority,
            "dependency_work_item_ids": list(dependencies),
            "schema_version": schema_version,
            "source_issue_updated_at": source_issue_updated_at,
            "source_issue_digest": source_issue_digest,
            "knowledge_commit": knowledge_commit,
            "knowledge_digest": knowledge_digest,
        }
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._require_owner(conn, principal, work_item_id)
            replay = self._operation_begin(
                conn,
                principal,
                "work_item.spec.create",
                operation_id,
                arguments,
            )
            if replay is not _NO_OPERATION_RECEIPT:
                conn.execute("COMMIT")
                replay = dict(replay)
                replay["non_goals"] = tuple(replay["non_goals"])
                replay["acceptance_criteria"] = tuple(
                    replay["acceptance_criteria"]
                )
                replay["dependency_work_item_ids"] = tuple(
                    replay["dependency_work_item_ids"]
                )
                return WorkItemSpec(**replay)

            item = conn.execute(
                "SELECT status FROM work_items WHERE work_item_id = ?",
                (work_item_id,),
            ).fetchone()
            if item is None:
                raise NotAuthorized()
            if item["status"] in TERMINAL_STATUSES:
                raise InvalidTransition("cannot create a Spec for a terminal WorkItem")

            for dependency_id in dependencies:
                owner = conn.execute(
                    "SELECT 1 FROM work_item_owners "
                    "WHERE work_item_id = ? AND tenant_id = ?",
                    (dependency_id, principal.tenant_id),
                ).fetchone()
                if owner is None:
                    raise NotAuthorized()

            pending = list(dependencies)
            visited = set()
            while pending:
                node_id = pending.pop(0)
                if node_id in visited:
                    continue
                visited.add(node_id)
                if node_id == work_item_id:
                    raise InvalidTransition("WorkItem dependency cycle detected")
                latest = conn.execute(
                    "SELECT spec_id FROM work_item_specs "
                    "WHERE work_item_id = ? "
                    "ORDER BY spec_version DESC LIMIT 1",
                    (node_id,),
                ).fetchone()
                if latest is None:
                    continue
                edges = conn.execute(
                    "SELECT dependency_work_item_id "
                    "FROM work_item_spec_dependencies WHERE spec_id = ?",
                    (latest["spec_id"],),
                ).fetchall()
                pending.extend(edge["dependency_work_item_id"] for edge in edges)

            version_row = conn.execute(
                "SELECT COALESCE(MAX(spec_version), 0) + 1 AS next_version "
                "FROM work_item_specs WHERE work_item_id = ?",
                (work_item_id,),
            ).fetchone()
            spec_version = version_row["next_version"]
            spec_id = "spec_" + str(uuid.uuid4())
            created_at = _utc_now()
            non_goals_json = json.dumps(list(non_goals), separators=(",", ":"))
            criteria_json = json.dumps(
                list(acceptance_criteria), separators=(",", ":")
            )
            dependencies_json = json.dumps(list(dependencies), separators=(",", ":"))
            conn.execute(
                """
                INSERT INTO work_item_specs (
                    spec_id, tenant_id, work_item_id, spec_version,
                    objective, scope, non_goals, acceptance_criteria,
                    priority, dependency_work_item_ids, schema_version,
                    source_issue_updated_at, source_issue_digest,
                    knowledge_commit, knowledge_digest,
                    created_by_principal_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    spec_id,
                    principal.tenant_id,
                    work_item_id,
                    spec_version,
                    objective,
                    scope,
                    non_goals_json,
                    criteria_json,
                    priority,
                    dependencies_json,
                    schema_version,
                    source_issue_updated_at,
                    source_issue_digest,
                    knowledge_commit,
                    knowledge_digest,
                    principal.principal_id,
                    created_at,
                ),
            )
            conn.executemany(
                """
                INSERT INTO work_item_spec_dependencies (
                    spec_id, work_item_id, dependency_work_item_id
                ) VALUES (?, ?, ?)
                """,
                [
                    (spec_id, work_item_id, dependency_id)
                    for dependency_id in dependencies
                ],
            )
            result = {
                "spec_id": spec_id,
                "tenant_id": principal.tenant_id,
                "work_item_id": work_item_id,
                "spec_version": spec_version,
                "objective": objective,
                "scope": scope,
                "non_goals": list(non_goals),
                "acceptance_criteria": list(acceptance_criteria),
                "priority": priority,
                "dependency_work_item_ids": list(dependencies),
                "schema_version": schema_version,
                "source_issue_updated_at": source_issue_updated_at,
                "source_issue_digest": source_issue_digest,
                "knowledge_commit": knowledge_commit,
                "knowledge_digest": knowledge_digest,
                "created_by_principal_id": principal.principal_id,
                "created_at": created_at,
            }
            self._audit(
                conn,
                principal,
                "work_item.spec.create",
                work_item_id=work_item_id,
                request_id=request_id,
            )
            self._operation_complete(
                conn,
                principal,
                "work_item.spec.create",
                operation_id,
                result,
            )
            conn.execute("COMMIT")
            return WorkItemSpec(
                **{
                    **result,
                    "non_goals": tuple(result["non_goals"]),
                    "acceptance_criteria": tuple(result["acceptance_criteria"]),
                    "dependency_work_item_ids": tuple(
                        result["dependency_work_item_ids"]
                    ),
                }
            )
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def get_work_item_spec(
        self,
        principal: Principal,
        work_item_id: str,
        *,
        spec_version: Optional[int] = None,
    ) -> WorkItemSpec:
        validate_work_item_id(work_item_id)
        if spec_version is not None and (
            isinstance(spec_version, bool)
            or not isinstance(spec_version, int)
            or spec_version < 1
        ):
            raise AuthorityError("spec_version must be a positive integer")
        conn = self._connect()
        try:
            self._require(conn, principal, work_item_id, "read")
            if spec_version is None:
                row = conn.execute(
                    "SELECT * FROM work_item_specs WHERE work_item_id = ? "
                    "ORDER BY spec_version DESC LIMIT 1",
                    (work_item_id,),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM work_item_specs "
                    "WHERE work_item_id = ? AND spec_version = ?",
                    (work_item_id, spec_version),
                ).fetchone()
            if row is None:
                raise NotAuthorized()
            return _row_to_spec(row)
        finally:
            conn.close()

    def list_work_item_specs(
        self, principal: Principal, work_item_id: str
    ) -> List[WorkItemSpec]:
        validate_work_item_id(work_item_id)
        conn = self._connect()
        try:
            self._require(conn, principal, work_item_id, "read")
            rows = conn.execute(
                "SELECT * FROM work_item_specs WHERE work_item_id = ? "
                "ORDER BY spec_version ASC",
                (work_item_id,),
            ).fetchall()
            return [_row_to_spec(row) for row in rows]
        finally:
            conn.close()

    def accept_work_item(
        self,
        principal: Principal,
        work_item_id: str,
        *,
        spec_version: int,
        worker_assignment_id: str,
        reviewer_assignment_id: str,
        accepted_head_sha: str,
        evidence_refs: Sequence[str],
        expected_updated_at: Optional[str] = None,
        request_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        validate_work_item_id(work_item_id)
        if (
            isinstance(spec_version, bool)
            or not isinstance(spec_version, int)
            or spec_version < 1
        ):
            raise AuthorityError("spec_version must be a positive integer")
        validate_assignment_id(worker_assignment_id)
        validate_assignment_id(reviewer_assignment_id)
        if worker_assignment_id == reviewer_assignment_id:
            raise InvalidTransition("worker and reviewer assignments must differ")
        if not isinstance(accepted_head_sha, str) or not GIT_SHA_RE.fullmatch(
            accepted_head_sha
        ):
            raise AuthorityError("accepted_head_sha must be 40 lowercase hex characters")
        if (
            not isinstance(evidence_refs, Sequence)
            or isinstance(evidence_refs, (str, bytes))
            or not 1 <= len(evidence_refs) <= 64
            or any(not isinstance(ref, str) or not ref.strip() for ref in evidence_refs)
        ):
            raise AuthorityError("evidence_refs must contain 1 to 64 non-empty strings")
        evidence = tuple(evidence_refs)
        operation_id = (
            idempotency_key if idempotency_key is not None else request_id
        )
        arguments = {
            "work_item_id": work_item_id,
            "spec_version": spec_version,
            "worker_assignment_id": worker_assignment_id,
            "reviewer_assignment_id": reviewer_assignment_id,
            "accepted_head_sha": accepted_head_sha,
            "evidence_refs": list(evidence),
            "expected_updated_at": expected_updated_at,
        }
        conn = self._connect()
        notify_after_commit = False
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._require_owner(conn, principal, work_item_id)
            replay = self._operation_begin(
                conn,
                principal,
                "work_item.accept",
                operation_id,
                arguments,
            )
            if replay is not _NO_OPERATION_RECEIPT:
                conn.execute("COMMIT")
                return replay

            stored = conn.execute(
                "SELECT work_item_id, status, created_at, updated_at, "
                "github_repository_full_name, github_issue_number, "
                "github_issue_url, github_ref_state, kind "
                "FROM work_items WHERE work_item_id = ?",
                (work_item_id,),
            ).fetchone()
            if stored is None:
                raise NotAuthorized()
            if stored["status"] in TERMINAL_STATUSES:
                raise InvalidTransition("terminal WorkItems cannot be accepted")
            if (
                expected_updated_at is not None
                and stored["updated_at"] != expected_updated_at
            ):
                raise AuthorityError("work item has changed; refresh and retry")
            if self._has_in_flight_work_item_submit(
                conn,
                work_item_id,
                principal.tenant_id,
                principal.principal_id,
            ):
                raise InvalidTransition(
                    "WorkItem has an in-flight submission and cannot be accepted"
                )

            spec = conn.execute(
                "SELECT spec_id, spec_version FROM work_item_specs "
                "WHERE work_item_id = ? ORDER BY spec_version DESC LIMIT 1",
                (work_item_id,),
            ).fetchone()
            if spec is None or spec["spec_version"] != spec_version:
                raise InvalidTransition(
                    "Acceptance must target the latest WorkItemSpec version"
                )

            dependencies = conn.execute(
                "SELECT dependency_work_item_id "
                "FROM work_item_spec_dependencies WHERE spec_id = ?",
                (spec["spec_id"],),
            ).fetchall()
            for dependency in dependencies:
                dependency_id = dependency["dependency_work_item_id"]
                dependency_item = conn.execute(
                    "SELECT status FROM work_items WHERE work_item_id = ?",
                    (dependency_id,),
                ).fetchone()
                dependency_spec = conn.execute(
                    "SELECT spec_version FROM work_item_specs "
                    "WHERE work_item_id = ? "
                    "ORDER BY spec_version DESC LIMIT 1",
                    (dependency_id,),
                ).fetchone()
                dependency_acceptance = conn.execute(
                    "SELECT spec_version FROM work_item_acceptances "
                    "WHERE work_item_id = ?",
                    (dependency_id,),
                ).fetchone()
                if (
                    dependency_item is None
                    or dependency_item["status"] != "completed"
                    or dependency_spec is None
                    or dependency_acceptance is None
                    or dependency_acceptance["spec_version"]
                    != dependency_spec["spec_version"]
                ):
                    raise InvalidTransition(
                        "hard dependency lacks Acceptance for its latest Spec version"
                    )

            worker = conn.execute(
                "SELECT * FROM session_assignments "
                "WHERE assignment_id = ? AND tenant_id = ? AND work_item_id = ? "
                "AND status = 'active' AND role = 'worker'",
                (worker_assignment_id, principal.tenant_id, work_item_id),
            ).fetchone()
            reviewer = conn.execute(
                "SELECT * FROM session_assignments "
                "WHERE assignment_id = ? AND tenant_id = ? AND work_item_id = ? "
                "AND status = 'active' AND role = 'reviewer'",
                (reviewer_assignment_id, principal.tenant_id, work_item_id),
            ).fetchone()
            if (
                worker is None
                or reviewer is None
                or worker["session_id"] is None
                or worker["link_id"] is None
                or reviewer["session_id"] is None
                or reviewer["link_id"] is None
                or worker["session_id"] == reviewer["session_id"]
            ):
                raise InvalidTransition(
                    "acceptance requires distinct active worker and reviewer sessions"
                )

            acceptance_id = "acc_" + str(uuid.uuid4())
            accepted_at = _utc_now()
            evidence_json = json.dumps(list(evidence), separators=(",", ":"))
            conn.execute(
                """
                INSERT INTO work_item_acceptances (
                    acceptance_id, tenant_id, work_item_id, spec_version,
                    worker_assignment_id, reviewer_assignment_id,
                    accepted_head_sha, evidence_refs_json,
                    accepted_by_principal_id, accepted_at, request_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    acceptance_id,
                    principal.tenant_id,
                    work_item_id,
                    spec_version,
                    worker_assignment_id,
                    reviewer_assignment_id,
                    accepted_head_sha,
                    evidence_json,
                    principal.principal_id,
                    accepted_at,
                    request_id,
                ),
            )
            conn.execute(
                "UPDATE work_items SET status = 'completed', updated_at = ? "
                "WHERE work_item_id = ?",
                (accepted_at, work_item_id),
            )
            conn.execute(
                "UPDATE session_assignments SET status = 'completed' "
                "WHERE work_item_id = ? AND status = 'active'",
                (work_item_id,),
            )
            active_links = conn.execute(
                "SELECT link_id, session_id FROM session_links "
                "WHERE work_item_id = ? AND unlinked_at IS NULL",
                (work_item_id,),
            ).fetchall()
            if self._completion_event_publisher is not None:
                self._completion_event_publisher(
                    conn,
                    tenant_id=principal.tenant_id,
                    principal_id=principal.principal_id,
                    work_item_id=work_item_id,
                    status="completed",
                    completed_at=accepted_at,
                    source_conversation_ids=[
                        link["session_id"] for link in active_links
                    ],
                )
            conn.execute(
                "UPDATE session_links SET unlinked_at = ? "
                "WHERE work_item_id = ? AND unlinked_at IS NULL",
                (accepted_at, work_item_id),
            )
            if active_links:
                self._audit(
                    conn,
                    principal,
                    "session.auto_unlink_terminal",
                    work_item_id=work_item_id,
                    request_id=request_id,
                )
            self._audit(
                conn,
                principal,
                "work_item.accept",
                work_item_id=work_item_id,
                request_id=request_id,
            )

            issue_ref = None
            if stored["github_ref_state"] == "linked":
                issue_ref = {
                    "repository_full_name": stored["github_repository_full_name"],
                    "issue_number": stored["github_issue_number"],
                    "issue_url": stored["github_issue_url"],
                }
            work_item_result = {
                "work_item_id": stored["work_item_id"],
                "status": "completed",
                "created_at": stored["created_at"],
                "updated_at": accepted_at,
                "github_issue_ref": issue_ref,
                "github_ref_state": stored["github_ref_state"],
                "kind": stored["kind"],
            }
            acceptance_result = {
                "acceptance_id": acceptance_id,
                "tenant_id": principal.tenant_id,
                "work_item_id": work_item_id,
                "spec_version": spec_version,
                "worker_assignment_id": worker_assignment_id,
                "reviewer_assignment_id": reviewer_assignment_id,
                "accepted_head_sha": accepted_head_sha,
                "evidence_refs": list(evidence),
                "accepted_by_principal_id": principal.principal_id,
                "accepted_at": accepted_at,
                "request_id": request_id,
            }
            result = {
                "work_item": work_item_result,
                "acceptance": acceptance_result,
            }
            self._operation_complete(
                conn,
                principal,
                "work_item.accept",
                operation_id,
                result,
            )
            conn.execute("COMMIT")
            notify_after_commit = True
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

        if notify_after_commit and self._completion_event_notifier is not None:
            try:
                self._completion_event_notifier()
            except Exception:
                _LOGGER.exception("dispatcher notification failed after WorkItem commit")
        return result

    # -- Grants --------------------------------------------------------------

    def grant(
        self,
        principal: Principal,
        work_item_id: str,
        target_principal_id: str,
        scope: Scope,
        request_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        validate_work_item_id(work_item_id)
        _validate_scope(scope)
        arguments = {
            "work_item_id": work_item_id,
            "target_principal_id": target_principal_id,
            "scope": scope,
        }
        operation_id = idempotency_key if idempotency_key is not None else request_id
        try:
            self._resolve_grant_target(principal, target_principal_id)
        except (InvalidPrincipal, PrincipalDirectoryUnavailable):
            # Replay a committed grant even if the principal directory is now
            # unavailable or the target was subsequently disabled.
            if operation_id is not None:
                replay_conn = self._connect()
                try:
                    replay_conn.execute("BEGIN IMMEDIATE")
                    self._require_owner(replay_conn, principal, work_item_id)
                    replay = self._operation_begin(
                        replay_conn, principal, "work_item.grant", operation_id, arguments
                    )
                    if replay is not _NO_OPERATION_RECEIPT:
                        replay_conn.execute("COMMIT")
                        return replay
                    replay_conn.execute("ROLLBACK")
                except BaseException:
                    if replay_conn.in_transaction:
                        replay_conn.execute("ROLLBACK")
                    raise
                finally:
                    replay_conn.close()
            raise
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._require_owner(conn, principal, work_item_id)
            replay = self._operation_begin(
                conn, principal, "work_item.grant", operation_id, arguments
            )
            if replay is not _NO_OPERATION_RECEIPT:
                conn.execute("COMMIT")
                return replay
            conn.execute(
                "INSERT INTO work_item_grants"
                "(work_item_id, principal_id, scope, granted_at) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(work_item_id, principal_id, scope) DO NOTHING",
                (work_item_id, target_principal_id, scope, _utc_now()),
            )
            self._audit(
                conn, principal, "work_item.grant", work_item_id=work_item_id,
                target_principal_id=target_principal_id, scope=scope,
                request_id=request_id,
            )
            result = {
                "work_item_id": work_item_id,
                "target_principal_id": target_principal_id,
                "scope": scope,
                "granted": True,
            }
            self._operation_complete(
                conn, principal, "work_item.grant", operation_id, result
            )
            conn.execute("COMMIT")
            return result
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def revoke(
        self,
        principal: Principal,
        work_item_id: str,
        target_principal_id: str,
        scope: Scope,
        request_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        validate_work_item_id(work_item_id)
        _validate_scope(scope)
        _validate_principal_id(target_principal_id, "target_principal_id")
        arguments = {
            "work_item_id": work_item_id,
            "target_principal_id": target_principal_id,
            "scope": scope,
        }
        operation_id = idempotency_key if idempotency_key is not None else request_id
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._require_owner(conn, principal, work_item_id)
            replay = self._operation_begin(
                conn, principal, "work_item.revoke", operation_id, arguments
            )
            if replay is not _NO_OPERATION_RECEIPT:
                conn.execute("COMMIT")
                return replay
            conn.execute(
                "DELETE FROM work_item_grants "
                "WHERE work_item_id = ? AND principal_id = ? AND scope = ?",
                (work_item_id, target_principal_id, scope),
            )
            self._audit(
                conn, principal, "work_item.revoke", work_item_id=work_item_id,
                target_principal_id=target_principal_id, scope=scope,
                request_id=request_id,
            )
            result = {
                "work_item_id": work_item_id,
                "target_principal_id": target_principal_id,
                "scope": scope,
                "revoked": True,
            }
            self._operation_complete(
                conn, principal, "work_item.revoke", operation_id, result
            )
            conn.execute("COMMIT")
            return result
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    # -- Trusted landing evidence and Session links -------------------------


    def finalize_work_item_submit(self, principal: Principal, job_id: str, attempt_id: str, *, pre_commit_guard=None) -> Dict[str, Any]:
        """Atomically finalize a send against its existing WorkItem SessionLink.

        session.send Attempts never create or replace SessionLinks; provisioning
        is the sole path allowed to create a link.
        """
        if not isinstance(job_id, str) or not job_id.startswith("cgj_"):
            raise AuthorityError("invalid WorkItem submit Job id")
        if not isinstance(attempt_id, str) or not re.fullmatch(
            r"att_[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}",
            attempt_id,
        ):
            raise AuthorityError("invalid WorkItem submit Attempt id")

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if pre_commit_guard is not None and not pre_commit_guard():
                raise InvalidTransition("stale reconciliation fencing token before WorkItem finalization")
            row = conn.execute(
                "SELECT j.*,a.attempt_id,a.work_item_id,a.tenant_id AS attempt_tenant_id,"
                "a.principal_id AS attempt_principal_id,a.account AS attempt_account,"
                "a.conversation_id AS attempt_conversation_id,a.operation AS attempt_operation,"
                "a.request_digest AS attempt_request_digest,"
                "r.state AS receipt_state,r.evidence_json,r.evidence_sha256,r.archive_path,"
                "r.archive_sha256,r.archive_size,r.work_item_id AS receipt_work_item_id,"
                "r.tenant_id AS receipt_tenant_id,r.principal_id AS receipt_principal_id,"
                "r.account AS receipt_account,r.conversation_id AS receipt_conversation_id,"
                "r.session_link_id AS receipt_session_link_id "
                "FROM chatgpt_jobs j "
                "JOIN chatgpt_work_item_attempts a ON a.job_id=j.job_id "
                "JOIN chatgpt_work_item_submit_receipts r ON r.job_id=j.job_id AND r.attempt_id=a.attempt_id "
                "WHERE j.job_id=? AND a.attempt_id=?",
                (job_id, attempt_id),
            ).fetchone()
            if row is None:
                raise NotAuthorized()
            if row["tenant_id"] != principal.tenant_id or row["principal_id"] != principal.principal_id:
                raise NotAuthorized()
            identity = (
                row["operation"] == "work_item.submit.v1"
                and row["attempt_operation"] == "work_item.submit.v1"
                and row["tenant_id"] == row["attempt_tenant_id"] == row["receipt_tenant_id"]
                and row["principal_id"] == row["attempt_principal_id"] == row["receipt_principal_id"]
                and row["work_item_id"] == row["receipt_work_item_id"]
                and row["attempt_account"] == row["receipt_account"]
                and row["conversation_id"] == row["attempt_conversation_id"] == row["receipt_conversation_id"]
                and row["requested_account"] == row["attempt_account"]
                and row["payload_hash"] == row["attempt_request_digest"]
                and bool(row["receipt_session_link_id"])
            )
            if not identity:
                raise AuthorityError("WorkItem submit Job/Attempt/receipt identity mismatch")
            if row["receipt_state"] in ("FINALIZED", "REJECTED"):
                encoded = row["evidence_json"]
                if not isinstance(encoded, str) or hashlib.sha256(encoded.encode("utf-8")).hexdigest() != row["evidence_sha256"]:
                    raise AuthorityError("terminal WorkItem submit evidence digest mismatch")
                if row["receipt_state"] == "FINALIZED" and row["status"] == "succeeded":
                    result = json.loads(row["result_json"] or "{}")
                    conn.execute("COMMIT")
                    return result
                if row["receipt_state"] == "REJECTED" and row["status"] == "failed":
                    error = json.loads(row["error_json"] or "{}")
                    conn.execute("COMMIT")
                    return {"status": "rejected", "job_id": job_id, "error": error}
                raise InvalidTransition("terminal WorkItem submit receipt and Job status disagree")
            if row["receipt_state"] != "EVIDENCE_DURABLE":
                raise QuarantineNotCleared("WorkItem submit evidence is not durably verified")
            if row["status"] not in ("running", "failed"):
                raise InvalidTransition("WorkItem submit Job is not eligible for finalization")
            if row["status"] == "failed":
                prior_error = json.loads(row["error_json"] or "{}")
                if prior_error.get("code") != "FINALIZATION_PENDING":
                    raise InvalidTransition("failed WorkItem submit Job is not awaiting finalization")
            encoded = row["evidence_json"]
            if not isinstance(encoded, str) or hashlib.sha256(encoded.encode("utf-8")).hexdigest() != row["evidence_sha256"]:
                raise AuthorityError("WorkItem submit evidence digest mismatch")
            evidence = json.loads(encoded)
            expected = {
                "evidence_version": 1,
                "attempt_operation": "work_item.submit.v1",
                "remote_operation": "session.send",
                "attempt_id": attempt_id,
                "work_item_id": row["work_item_id"],
                "target_conversation_id": row["attempt_conversation_id"],
                "conversation_id": row["attempt_conversation_id"],
                "session_link_id": row["receipt_session_link_id"],
                "account": row["attempt_account"],
                "http_status": 200,
                "send_certainty": "SUBMITTED",
                "reply_complete": True,
                "reply_state": "captured",
                "archive_path": row["archive_path"],
                "archive_sha256": row["archive_sha256"],
                "archive_size": row["archive_size"],
            }
            if any(evidence.get(key) != value for key, value in expected.items()):
                raise AuthorityError("WorkItem submit evidence does not match its durable receipt")
            self._require_owner(conn, principal, row["work_item_id"])
            item = conn.execute(
                "SELECT status FROM work_items WHERE work_item_id=?",
                (row["work_item_id"],),
            ).fetchone()
            if item is None or item["status"] != "active":
                raise InvalidTransition("WorkItem must remain active during submit finalization")
            owner = conn.execute(
                "SELECT tenant_id,principal_id,account FROM chatgpt_session_owners WHERE conversation_id=?",
                (row["attempt_conversation_id"],),
            ).fetchone()
            if (
                owner is None
                or owner["tenant_id"] != principal.tenant_id
                or owner["principal_id"] != principal.principal_id
                or owner["account"] != row["attempt_account"]
            ):
                raise AuthorityError("WorkItem submit conversation owner/account binding mismatch")

            now = _utc_now()
            bound_link = conn.execute(
                "SELECT link_id,session_id,work_item_id FROM session_links WHERE link_id=?",
                (row["receipt_session_link_id"],),
            ).fetchone()
            if (
                bound_link is None
                or bound_link["session_id"] != row["attempt_conversation_id"]
                or bound_link["work_item_id"] != row["work_item_id"]
            ):
                error = {"code": "SESSION_LINK_REQUIRED", "retryable": False}
                conn.execute(
                    "UPDATE chatgpt_work_item_submit_receipts SET state='REJECTED' "
                    "WHERE job_id=? AND attempt_id=? AND state='EVIDENCE_DURABLE'",
                    (job_id, attempt_id),
                )
                conn.execute(
                    "UPDATE chatgpt_jobs SET status='failed',error_json=?,outcome_unknown=0,completed_at=? "
                    "WHERE job_id=? AND status IN ('running','failed')",
                    (json.dumps(error), now, job_id),
                )
                self._audit(
                    conn, principal, "work_item.submit_rejected", work_item_id=row["work_item_id"],
                    session_id=row["attempt_conversation_id"], request_id=job_id,
                )
                if pre_commit_guard is not None and not pre_commit_guard():
                    raise InvalidTransition("stale reconciliation fencing token before WorkItem rejection")
                conn.execute("COMMIT")
                return {"status": "rejected", "job_id": job_id, "error": error}
            landing = conn.execute(
                "SELECT event_id,session_id,match,evidence_complete,consumed_at,rejected_at,link_id "
                "FROM authority_landing_events WHERE work_item_id=? AND attempt_id=?",
                (row["work_item_id"], attempt_id),
            ).fetchone()
            if landing is None:
                event_id = "le_" + str(uuid.uuid4())
                conn.execute(
                    "INSERT INTO authority_landing_events "
                    "(event_id,session_id,work_item_id,attempt_id,link_id,match,evidence_complete,created_at,consumed_at,rejected_at,rejection_reason) "
                    "VALUES(?,?,?,?,NULL,'confirmed',1,?,NULL,NULL,NULL)",
                    (event_id, row["attempt_conversation_id"], row["work_item_id"], attempt_id, now),
                )
            else:
                event_id = landing["event_id"]
                if (
                    landing["session_id"] != row["attempt_conversation_id"]
                    or landing["match"] != "confirmed"
                    or not landing["evidence_complete"]
                    or landing["consumed_at"] is not None
                    or landing["rejected_at"] is not None
                    or landing["link_id"] is not None
                ):
                    raise QuarantineNotCleared("WorkItem Attempt landing event conflicts with durable evidence")
            # Bind this submit to the exact SessionLink captured at admission.
            # Do not reactivate or replace a historical link during finalization.
            link_id = row["receipt_session_link_id"]
            consumed = conn.execute(
                "UPDATE authority_landing_events SET consumed_at=?,link_id=? "
                "WHERE event_id=? AND session_id=? AND work_item_id=? AND attempt_id=? "
                "AND match='confirmed' AND evidence_complete=1 AND consumed_at IS NULL "
                "AND rejected_at IS NULL AND link_id IS NULL",
                (now, link_id, event_id, row["attempt_conversation_id"], row["work_item_id"], attempt_id),
            ).rowcount
            if consumed != 1:
                raise QuarantineNotCleared("WorkItem Attempt landing evidence was consumed concurrently")
            result = {
                "job_id": job_id,
                "attempt_id": attempt_id,
                "work_item_id": row["work_item_id"],
                "conversation_id": row["attempt_conversation_id"],
                "account": row["attempt_account"],
                "link_id": link_id,
                "evidence_sha256": row["evidence_sha256"],
                "archive_sha256": row["archive_sha256"],
                "reply_sha256": evidence["reply_sha256"],
                "reply_chars": evidence["reply_chars"],
                "reply_state": "captured",
                "receipt_durable": True,
            }
            self._audit(
                conn, principal, "work_item.submit", work_item_id=row["work_item_id"],
                session_id=row["attempt_conversation_id"], link_id=link_id, request_id=job_id,
            )
            receipt_changed = conn.execute(
                "UPDATE chatgpt_work_item_submit_receipts SET state='FINALIZED',finalized_at=? "
                "WHERE job_id=? AND attempt_id=? AND state='EVIDENCE_DURABLE'",
                (now, job_id, attempt_id),
            ).rowcount
            job_changed = conn.execute(
                "UPDATE chatgpt_jobs SET status='succeeded',conversation_id=?,resolved_account=?,"
                "result_json=?,error_json=NULL,outcome_unknown=0,completed_at=? "
                "WHERE job_id=? AND tenant_id=? AND principal_id=? AND status IN ('running','failed')",
                (row["attempt_conversation_id"], row["attempt_account"],
                 json.dumps(result, ensure_ascii=False, sort_keys=True), now,
                 job_id, principal.tenant_id, principal.principal_id),
            ).rowcount
            if receipt_changed != 1 or job_changed != 1:
                raise AuthorityError("WorkItem submit finalization lost its state transition")
            if pre_commit_guard is not None and not pre_commit_guard():
                raise InvalidTransition("stale reconciliation fencing token before WorkItem commit")
            conn.execute("COMMIT")
            return result
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


    def _record_trusted_landing(
        self,
        session_id: str,
        match: str,
        evidence_complete: bool,
        work_item_id: str,
        attempt_id: str,
        *,
        tenant_id: Optional[str] = None,
        principal_id: Optional[str] = None,
        assignment_id: Optional[str] = None,
        assignment_generation: Optional[int] = None,
    ) -> str:
        """Record immutable landing evidence for a WorkItem send attempt."""
        validate_conversation_id(session_id)
        validate_work_item_id(work_item_id)

        if match not in ("confirmed", "mismatch", "ambiguous"):
            raise QuarantineNotCleared("unknown landing match result")
        if not isinstance(evidence_complete, bool):
            raise QuarantineNotCleared("evidence_complete must be boolean")
        if not isinstance(attempt_id, str) or not attempt_id.startswith("att_"):
            raise QuarantineNotCleared("attempt_id must use the att_ prefix")

        attempt_suffix = attempt_id[4:]
        try:
            parsed_attempt = uuid.UUID(attempt_suffix)
        except (ValueError, TypeError, AttributeError) as exc:
            raise QuarantineNotCleared(
                "attempt_id must contain a UUIDv4"
            ) from exc
        if (
            parsed_attempt.version != 4
            or str(parsed_attempt) != attempt_suffix
            or len(attempt_id) != 40
        ):
            raise QuarantineNotCleared(
                "attempt_id must be att_ followed by a canonical lowercase UUIDv4"
            )

        v2_values = (
            tenant_id,
            principal_id,
            assignment_id,
            assignment_generation,
        )
        is_v2 = any(value is not None for value in v2_values)
        if is_v2:
            if any(value is None for value in v2_values):
                raise QuarantineNotCleared(
                    "Assignment-bound landing evidence requires all four v2 fields"
                )
            # Principal validates tenant_id and principal_id together.
            Principal(tenant_id, principal_id)
            validate_assignment_id(assignment_id)
            validate_assignment_generation(assignment_generation)

        proposed_event_id = "le_" + str(uuid.uuid4())
        created_at = _utc_now()

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")

            if is_v2:
                assignment = conn.execute(
                    """
                    SELECT assignment_id, session_id
                    FROM session_assignments
                    WHERE assignment_id = ?
                      AND work_item_id = ?
                      AND tenant_id = ?
                      AND assignee_principal_id = ?
                      AND generation = ?
                      AND status = 'active'
                    """,
                    (
                        assignment_id,
                        work_item_id,
                        tenant_id,
                        principal_id,
                        assignment_generation,
                    ),
                ).fetchone()
                if assignment is None:
                    raise QuarantineNotCleared(
                        "active Assignment does not match this landing receipt"
                    )
                if (
                    assignment["session_id"] is not None
                    and assignment["session_id"] != session_id
                ):
                    raise QuarantineNotCleared(
                        "Assignment is already bound to a different Session"
                    )

            conn.execute(
                """
                INSERT INTO authority_landing_events (
                    event_id,
                    session_id,
                    match,
                    evidence_complete,
                    created_at,
                    consumed_at,
                    work_item_id,
                    attempt_id,
                    link_id,
                    rejected_at,
                    rejection_reason,
                    tenant_id,
                    principal_id,
                    assignment_id,
                    assignment_generation
                )
                VALUES (?, ?, ?, ?, ?, NULL, ?, ?, NULL, NULL, NULL,
                        ?, ?, ?, ?)
                ON CONFLICT DO NOTHING
                """,
                (
                    proposed_event_id,
                    session_id,
                    match,
                    int(evidence_complete),
                    created_at,
                    work_item_id,
                    attempt_id,
                    tenant_id if is_v2 else None,
                    principal_id if is_v2 else None,
                    assignment_id if is_v2 else None,
                    assignment_generation if is_v2 else None,
                ),
            )

            receipt = conn.execute(
                """
                SELECT
                    event_id,
                    session_id,
                    work_item_id,
                    attempt_id,
                    match,
                    evidence_complete,
                    tenant_id,
                    principal_id,
                    assignment_id,
                    assignment_generation
                FROM authority_landing_events
                WHERE work_item_id = ? AND attempt_id = ?
                """,
                (work_item_id, attempt_id),
            ).fetchone()
            if receipt is None:
                raise AuthorityError(
                    "landing receipt insert conflicted without an Attempt receipt"
                )

            if (
                receipt["session_id"] != session_id
                or receipt["match"] != match
                or bool(receipt["evidence_complete"]) != evidence_complete
                or receipt["tenant_id"] != (tenant_id if is_v2 else None)
                or receipt["principal_id"] != (principal_id if is_v2 else None)
                or receipt["assignment_id"] != (assignment_id if is_v2 else None)
                or receipt["assignment_generation"]
                != (assignment_generation if is_v2 else None)
            ):
                raise QuarantineNotCleared(
                    "this WorkItem Attempt already has a different immutable landing receipt"
                )

            event_id = receipt["event_id"]
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

        return event_id

    def link_session(
        self,
        principal: Principal,
        session_id: str,
        work_item_id: str,
        attempt_id: str,
        evidence: Any = None,
        request_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        *,
        assignment_id: Optional[str] = None,
        assignment_generation: Optional[int] = None,
    ) -> SessionLink:
        """Consume an exact legacy or Assignment-bound landing receipt."""
        validate_conversation_id(session_id)
        validate_work_item_id(work_item_id)

        if not isinstance(attempt_id, str) or not attempt_id.startswith("att_"):
            raise QuarantineNotCleared("attempt_id must use the att_ prefix")
        try:
            parsed_attempt = uuid.UUID(attempt_id[4:])
        except (ValueError, TypeError, AttributeError) as exc:
            raise QuarantineNotCleared(
                "attempt_id must contain a UUIDv4"
            ) from exc
        if (
            parsed_attempt.version != 4
            or str(parsed_attempt) != attempt_id[4:]
            or len(attempt_id) != 40
        ):
            raise QuarantineNotCleared(
                "attempt_id must be att_ followed by a canonical lowercase UUIDv4"
            )

        if evidence is not None:
            raise QuarantineNotCleared(
                "caller-supplied landing evidence is not accepted"
            )

        is_v2 = assignment_id is not None or assignment_generation is not None
        if is_v2:
            if assignment_id is None or assignment_generation is None:
                raise QuarantineNotCleared(
                    "Assignment-bound linking requires both Assignment fields"
                )
            validate_assignment_id(assignment_id)
            validate_assignment_generation(assignment_generation)

        operation_id = (
            idempotency_key if idempotency_key is not None else request_id
        )
        operation_arguments = {
            "session_id": session_id,
            "work_item_id": work_item_id,
            "attempt_id": attempt_id,
        }
        if is_v2:
            operation_arguments.update(
                {
                    "assignment_id": assignment_id,
                    "assignment_generation": assignment_generation,
                }
            )

        binding_predicate = (
            """
              AND tenant_id = ?
              AND principal_id = ?
              AND assignment_id = ?
              AND assignment_generation = ?
            """
            if is_v2
            else """
              AND tenant_id IS NULL
              AND principal_id IS NULL
              AND assignment_id IS NULL
              AND assignment_generation IS NULL
            """
        )
        binding_parameters = (
            (
                principal.tenant_id,
                principal.principal_id,
                assignment_id,
                assignment_generation,
            )
            if is_v2
            else ()
        )

        def reject_after_rollback(event_id: str, reason: str) -> None:
            """Persist rejection only against the exact receipt variant."""
            rejected_at = _utc_now()
            reject_conn = self._connect()
            try:
                reject_conn.execute("BEGIN IMMEDIATE")
                changed = reject_conn.execute(
                    f"""
                    UPDATE authority_landing_events
                    SET rejected_at = ?, rejection_reason = ?
                    WHERE event_id = ?
                      AND session_id = ?
                      AND work_item_id = ?
                      AND attempt_id = ?
                      AND match = 'confirmed'
                      AND evidence_complete = 1
                      AND consumed_at IS NULL
                      AND rejected_at IS NULL
                      {binding_predicate}
                    """,
                    (
                        rejected_at,
                        reason,
                        event_id,
                        session_id,
                        work_item_id,
                        attempt_id,
                        *binding_parameters,
                    ),
                ).rowcount
                if changed != 1:
                    raise AuthorityError(
                        "could not persist landing rejection: "
                        "the exact pending event was not updated"
                    )
                reject_conn.execute("COMMIT")
            except BaseException:
                if reject_conn.in_transaction:
                    reject_conn.execute("ROLLBACK")
                raise
            finally:
                reject_conn.close()

        def has_active_link() -> bool:
            check_conn = self._connect()
            try:
                row = check_conn.execute(
                    """
                    SELECT 1
                    FROM session_links
                    WHERE session_id = ? AND unlinked_at IS NULL
                    LIMIT 1
                    """,
                    (session_id,),
                ).fetchone()
                return row is not None
            finally:
                check_conn.close()

        conn = self._connect()
        link_id = "sl_" + str(uuid.uuid4())
        now = _utc_now()
        selected_event_id = None

        try:
            conn.execute("BEGIN IMMEDIATE")

            if is_v2:
                assignment = conn.execute(
                    """
                    SELECT assignment_id, session_id, link_id
                    FROM session_assignments
                    WHERE assignment_id = ?
                      AND work_item_id = ?
                      AND tenant_id = ?
                      AND assignee_principal_id = ?
                      AND generation = ?
                      AND status = 'active'
                    """,
                    (
                        assignment_id,
                        work_item_id,
                        principal.tenant_id,
                        principal.principal_id,
                        assignment_generation,
                    ),
                ).fetchone()
                if assignment is None:
                    raise NotAuthorized()
                if (
                    assignment["session_id"] is not None
                    or assignment["link_id"] is not None
                ):
                    raise QuarantineNotCleared(
                        "Assignment has already been bound to a Session link"
                    )
            else:
                # Preserve the exact v0.1 Owner authorization path.
                self._require_owner(conn, principal, work_item_id)

            replay = self._operation_begin(
                conn,
                principal,
                "session.link",
                operation_id,
                operation_arguments,
            )
            if replay is not _NO_OPERATION_RECEIPT:
                conn.execute("COMMIT")
                return SessionLink(**replay)

            item = conn.execute(
                "SELECT status FROM work_items WHERE work_item_id = ?",
                (work_item_id,),
            ).fetchone()
            if item is None:
                raise NotAuthorized()
            if item["status"] in TERMINAL_STATUSES:
                raise InvalidTransition(
                    "terminal WorkItem cannot receive a Session link"
                )

            landing = conn.execute(
                f"""
                SELECT event_id
                FROM authority_landing_events
                WHERE session_id = ?
                  AND work_item_id = ?
                  AND attempt_id = ?
                  AND match = 'confirmed'
                  AND evidence_complete = 1
                  AND consumed_at IS NULL
                  AND rejected_at IS NULL
                  AND link_id IS NULL
                  {binding_predicate}
                ORDER BY created_at DESC, event_id DESC
                LIMIT 1
                """,
                (
                    session_id,
                    work_item_id,
                    attempt_id,
                    *binding_parameters,
                ),
            ).fetchone()

            if landing is None:
                raise QuarantineNotCleared(
                    "a confirmed, complete, unused landing record for this "
                    "WorkItem attempt and authorization binding is required"
                )

            selected_event_id = landing["event_id"]

            retired = conn.execute(
                "SELECT 1 FROM session_retirements WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if retired is not None:
                raise SessionRetired("session has been retired")

            active = conn.execute(
                """
                SELECT 1
                FROM session_links
                WHERE session_id = ? AND unlinked_at IS NULL
                LIMIT 1
                """,
                (session_id,),
            ).fetchone()
            if active is not None:
                raise SessionAlreadyLinked(
                    "session already has an active WorkItem link"
                )

            conn.execute(
                """
                INSERT INTO session_links (
                    link_id, session_id, work_item_id, linked_at, unlinked_at
                )
                VALUES (?, ?, ?, ?, NULL)
                """,
                (link_id, session_id, work_item_id, now),
            )

            consumed = conn.execute(
                f"""
                UPDATE authority_landing_events
                SET consumed_at = ?, link_id = ?
                WHERE event_id = ?
                  AND session_id = ?
                  AND work_item_id = ?
                  AND attempt_id = ?
                  AND match = 'confirmed'
                  AND evidence_complete = 1
                  AND consumed_at IS NULL
                  AND rejected_at IS NULL
                  AND link_id IS NULL
                  {binding_predicate}
                """,
                (
                    now,
                    link_id,
                    selected_event_id,
                    session_id,
                    work_item_id,
                    attempt_id,
                    *binding_parameters,
                ),
            ).rowcount
            if consumed != 1:
                raise QuarantineNotCleared(
                    "landing evidence was consumed or changed concurrently"
                )

            if is_v2:
                bound = conn.execute(
                    """
                    UPDATE session_assignments
                    SET session_id = ?, link_id = ?
                    WHERE assignment_id = ?
                      AND work_item_id = ?
                      AND tenant_id = ?
                      AND assignee_principal_id = ?
                      AND generation = ?
                      AND status = 'active'
                      AND session_id IS NULL
                      AND link_id IS NULL
                    """,
                    (
                        session_id,
                        link_id,
                        assignment_id,
                        work_item_id,
                        principal.tenant_id,
                        principal.principal_id,
                        assignment_generation,
                    ),
                ).rowcount
                if bound != 1:
                    raise QuarantineNotCleared(
                        "Assignment could not be bound exactly once"
                    )

            self._audit(
                conn,
                principal,
                "session.link",
                work_item_id=work_item_id,
                session_id=session_id,
                link_id=link_id,
                request_id=request_id,
            )
            result = {
                "link_id": link_id,
                "session_id": session_id,
                "work_item_id": work_item_id,
                "linked_at": now,
                "unlinked_at": None,
            }
            self._operation_complete(
                conn, principal, "session.link", operation_id, result
            )
            conn.execute("COMMIT")

        except SessionAlreadyLinked:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            conn.close()
            conn = None

            if selected_event_id is None:
                raise

            reject_after_rollback(
                selected_event_id,
                "session_already_linked",
            )
            raise

        except sqlite3.IntegrityError as exc:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            conn.close()
            conn = None

            # IntegrityError alone is not enough to classify this as a
            # duplicate active link. Confirm the exact session conflict
            # after rollback; otherwise preserve the original DB exception.
            if selected_event_id is not None and has_active_link():
                reject_after_rollback(
                    selected_event_id,
                    "session_already_linked",
                )
                raise SessionAlreadyLinked(
                    "session already has an active WorkItem link"
                ) from exc
            raise

        except BaseException:
            if conn is not None and conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

        finally:
            if conn is not None:
                conn.close()

        return SessionLink(**result)

    def unlink_session(
        self,
        principal: Principal,
        session_id: str,
        expected_link_id: str,
        request_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> Optional[SessionLink]:
        """Unlink atomically; absent and unauthorized links both return None."""
        validate_conversation_id(session_id)
        validate_link_id(expected_link_id)
        arguments = {
            "session_id": session_id,
            "expected_link_id": expected_link_id,
        }
        operation_id = idempotency_key if idempotency_key is not None else request_id
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            replay = self._operation_begin(
                conn, principal, "session.unlink", operation_id, arguments
            )
            if replay is not _NO_OPERATION_RECEIPT:
                conn.execute("COMMIT")
                return SessionLink(**replay) if replay is not None else None
            row = conn.execute(
                "SELECT link_id, session_id, work_item_id, linked_at, unlinked_at "
                "FROM session_links WHERE session_id = ? AND unlinked_at IS NULL",
                (session_id,),
            ).fetchone()
            if row is None:
                self._operation_complete(
                    conn, principal, "session.unlink", operation_id, None
                )
                conn.execute("COMMIT")
                return None
            if row["link_id"] != expected_link_id:
                self._operation_complete(
                    conn, principal, "session.unlink", operation_id, None
                )
                conn.execute("COMMIT")
                return None
            try:
                self._require_owner(conn, principal, row["work_item_id"])
            except NotAuthorized:
                self._operation_complete(
                    conn, principal, "session.unlink", operation_id, None
                )
                conn.execute("COMMIT")
                return None
            if self._has_in_flight_work_item_submit(
                conn, row["work_item_id"], principal.tenant_id, principal.principal_id
            ):
                raise InvalidTransition(
                    "Session cannot be unlinked while its WorkItem submit Job is unresolved"
                )
            now = _utc_now()
            changed = conn.execute(
                "UPDATE session_links SET unlinked_at = ? "
                "WHERE link_id = ? AND unlinked_at IS NULL",
                (now, row["link_id"]),
            ).rowcount
            if changed != 1:
                raise AuthorityError("active link changed during unlink")
            self._audit(
                conn, principal, "session.unlink",
                work_item_id=row["work_item_id"], session_id=session_id,
                link_id=row["link_id"], request_id=request_id,
            )
            result = {
                "link_id": row["link_id"],
                "session_id": row["session_id"],
                "work_item_id": row["work_item_id"],
                "linked_at": row["linked_at"],
                "unlinked_at": now,
            }
            self._operation_complete(
                conn, principal, "session.unlink", operation_id, result
            )
            conn.execute("COMMIT")
            return SessionLink(**result)
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def list_sessions(
        self,
        principal: Principal,
        work_item_id: str,
        *,
        include_unlinked: bool = False,
        limit: int = DEFAULT_PAGE_SIZE,
        cursor: Optional[str] = None,
        page_size: Optional[int] = None,
    ) -> Page:
        validate_work_item_id(work_item_id)

        if page_size is not None:
            if limit != DEFAULT_PAGE_SIZE:
                raise AuthorityError(
                    "specify either limit or page_size, not both"
                )
            limit = page_size

        limit = _validate_page_size(limit)
        decoded = _decode_cursor(cursor, "sessions")

        conn = self._connect()
        try:
            conn.execute("BEGIN")

            try:
                self._require_owner(conn, principal, work_item_id)
                is_owner = True
            except NotAuthorized:
                is_owner = False

            is_coordinator = (
                not is_owner
                and self._has_active_coordinator_assignment(
                    conn, principal, work_item_id
                )
            )

            if is_owner:
                # Owners retain the original visibility of every link,
                # including unassigned legacy links.
                visibility_join = ""
                visibility_params: List[Any] = []

            elif is_coordinator:
                # Coordinators see only links bound to an active Assignment.
                visibility_join = """
                    JOIN session_assignments AS a
                      ON a.work_item_id = s.work_item_id
                     AND a.session_id = s.session_id
                     AND a.link_id = s.link_id
                     AND a.status = 'active'
                """
                visibility_params = []

            else:
                # A Worker or Reviewer must have at least one active
                # Assignment on this WorkItem. Generic grants do not qualify.
                own_assignment = conn.execute(
                    """
                    SELECT 1
                    FROM session_assignments
                    WHERE work_item_id = ?
                      AND tenant_id = ?
                      AND assignee_principal_id = ?
                      AND role IN ('worker', 'reviewer')
                      AND status = 'active'
                    LIMIT 1
                    """,
                    (
                        work_item_id,
                        principal.tenant_id,
                        principal.principal_id,
                    ),
                ).fetchone()

                if own_assignment is None:
                    raise NotAuthorized()

                visibility_join = """
                    JOIN session_assignments AS a
                      ON a.work_item_id = s.work_item_id
                     AND a.session_id = s.session_id
                     AND a.link_id = s.link_id
                     AND a.tenant_id = ?
                     AND a.assignee_principal_id = ?
                     AND a.role IN ('worker', 'reviewer')
                     AND a.status = 'active'
                """
                visibility_params = [
                    principal.tenant_id,
                    principal.principal_id,
                ]

            sql = (
                """
                SELECT DISTINCT
                    s.link_id,
                    s.session_id,
                    s.work_item_id,
                    s.linked_at,
                    s.unlinked_at
                FROM session_links AS s
                JOIN work_items AS w
                  ON w.work_item_id = s.work_item_id
                """
                + visibility_join
                + """
                WHERE s.work_item_id = ?
                """
            )
            params: List[Any] = [*visibility_params, work_item_id]

            if not include_unlinked:
                sql += """
                  AND s.unlinked_at IS NULL
                  AND w.status NOT IN ('completed', 'cancelled')
                """

            if decoded is not None:
                sql += """
                  AND (
                      s.linked_at > ?
                      OR (s.linked_at = ? AND s.link_id > ?)
                  )
                """
                params.extend(
                    [
                        decoded["linked_at"],
                        decoded["linked_at"],
                        decoded["link_id"],
                    ]
                )

            sql += """
                ORDER BY s.linked_at ASC, s.link_id ASC
                LIMIT ?
            """
            params.append(limit + 1)

            rows = conn.execute(sql, params).fetchall()
            conn.execute("COMMIT")

        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

        has_more = len(rows) > limit
        visible = rows[:limit]
        next_cursor = None

        if has_more and visible:
            last = visible[-1]
            next_cursor = _encode_cursor(
                {
                    "kind": "sessions",
                    "linked_at": last["linked_at"],
                    "link_id": last["link_id"],
                }
            )

        return Page(
            (_row_to_session_link(row) for row in visible),
            next_cursor,
        )

    def get_active_link(
        self,
        principal: Principal,
        session_id: str,
        *,
        assignment_id: Optional[str] = None,
        assignment_generation: Optional[int] = None,
    ) -> Optional[SessionLink]:
        validate_conversation_id(session_id)

        explicit_assignment = (
            assignment_id is not None or assignment_generation is not None
        )
        if explicit_assignment:
            if assignment_id is None or assignment_generation is None:
                raise InvalidIdentifier(
                    "Assignment ID and generation must be supplied together"
                )
            validate_assignment_id(assignment_id)
            validate_assignment_generation(assignment_generation)

        conn = self._connect()
        try:
            # Preserve the transaction shape: COMMIT failures must propagate
            # through the same rollback path.
            conn.execute("BEGIN")

            row = conn.execute(
                """
                SELECT
                    s.link_id,
                    s.session_id,
                    s.work_item_id,
                    s.linked_at,
                    s.unlinked_at
                FROM session_links AS s
                JOIN work_items AS w
                  ON w.work_item_id = s.work_item_id
                WHERE s.session_id = ?
                  AND s.unlinked_at IS NULL
                  AND w.status NOT IN ('completed', 'cancelled')
                """,
                (session_id,),
            ).fetchone()

            retired = conn.execute(
                """
                SELECT 1
                FROM session_retirements
                WHERE session_id = ?
                """,
                (session_id,),
            ).fetchone()

            if retired is not None or row is None:
                conn.execute("COMMIT")
                return None

            work_item_id = row["work_item_id"]
            link_id = row["link_id"]

            try:
                self._require_owner(conn, principal, work_item_id)
                is_owner = True
            except NotAuthorized:
                is_owner = False

            is_coordinator = (
                not is_owner
                and self._has_active_coordinator_assignment(
                    conn, principal, work_item_id
                )
            )

            if explicit_assignment:
                # The tenant is always constrained. The assignee may inspect
                # their own Assignment; Owner and active Coordinator may
                # inspect an Assignment on this WorkItem as well.
                if is_owner or is_coordinator:
                    assignment = conn.execute(
                        """
                        SELECT 1
                        FROM session_assignments
                        WHERE assignment_id = ?
                          AND generation = ?
                          AND work_item_id = ?
                          AND session_id = ?
                          AND link_id = ?
                          AND tenant_id = ?
                          AND status = 'active'
                        LIMIT 1
                        """,
                        (
                            assignment_id,
                            assignment_generation,
                            work_item_id,
                            session_id,
                            link_id,
                            principal.tenant_id,
                        ),
                    ).fetchone()
                else:
                    assignment = conn.execute(
                        """
                        SELECT 1
                        FROM session_assignments
                        WHERE assignment_id = ?
                          AND generation = ?
                          AND work_item_id = ?
                          AND session_id = ?
                          AND link_id = ?
                          AND tenant_id = ?
                          AND assignee_principal_id = ?
                          AND status = 'active'
                        LIMIT 1
                        """,
                        (
                            assignment_id,
                            assignment_generation,
                            work_item_id,
                            session_id,
                            link_id,
                            principal.tenant_id,
                            principal.principal_id,
                        ),
                    ).fetchone()

                if assignment is None:
                    conn.execute("COMMIT")
                    return None

            elif is_owner:
                # Owner can see assigned and unassigned_legacy links.
                pass

            elif is_coordinator:
                # Coordinator visibility requires an active Assignment bound
                # to this exact WorkItem, Session, and link.
                assignment = conn.execute(
                    """
                    SELECT 1
                    FROM session_assignments
                    WHERE work_item_id = ?
                      AND session_id = ?
                      AND link_id = ?
                      AND status = 'active'
                    LIMIT 1
                    """,
                    (work_item_id, session_id, link_id),
                ).fetchone()

                if assignment is None:
                    conn.execute("COMMIT")
                    return None

            else:
                # Worker/Reviewer visibility is restricted to their own
                # active Assignment. Generic WorkItem grants do not qualify.
                assignment = self._active_assignment_for_session(
                    conn,
                    principal,
                    session_id,
                    link_id,
                    work_item_id,
                )

                if assignment is None:
                    conn.execute("COMMIT")
                    return None

                if assignment["role"] not in ("worker", "reviewer"):
                    conn.execute("COMMIT")
                    return None

            result = _row_to_session_link(row)
            conn.execute("COMMIT")
            return result

        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
