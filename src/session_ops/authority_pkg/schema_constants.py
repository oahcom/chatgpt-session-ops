"""Authority schema, constants and original imports."""

from __future__ import annotations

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


from src.session_ops.sqlite_security import DEFAULT_SQLITE_BUSY_TIMEOUT_MS, apply_sqlite_connection_pragmas, prepare_private_sqlite_path, run_with_sqlite_lock_retry, secure_sqlite_artifacts, sqlite_connect_timeout_seconds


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


DB_TIMEOUT_SECONDS = DEFAULT_SQLITE_BUSY_TIMEOUT_MS / 1000.0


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


__all__ = [
    name for name in globals()
    if not name.startswith('__')
]
