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
import os
import re
import secrets
import sqlite3
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Protocol, Tuple, Union

from src.session_ops.sqlite_security import prepare_private_sqlite_path, secure_sqlite_artifacts
from src.session_ops.assignment_policy import assignment_policy
from src.session_ops.work_items import (
    ALLOWED_TRANSITIONS,
    CONVERSATION_ID_RE,
    STATUSES,
    InvalidTransition,
    SessionAlreadyLinked,
    SessionLink,
    TERMINAL_STATUSES,
    WorkItem,
    WorkItemStatus,
    WorkItemStore,
)

Scope = str
SCOPES = ("read", "write")

PRINCIPAL_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}")
WORK_ITEM_ID_RE = re.compile(r"wi_[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
LINK_ID_RE = re.compile(r"sl_[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")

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
MAX_SPEC_TEXT_CHARS = 4000
MAX_SPEC_LIST_ITEMS = 50
PRIMARY_ISSUE_REPOSITORIES = frozenset({
    "oahcom/chatgpt-session-ops",
    "oahcom/ai-memory-adapter",
    "oahcom/AiMemoryBrainArchitecture",
})
_NO_OPERATION_RECEIPT = object()
DB_TIMEOUT_SECONDS = 3.0
ADAPTER_TIMEOUT_SECONDS = 8.0
REQUEST_TIMEOUT_SECONDS = 10.0


AUTHZ_DDL = """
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


CREATE TABLE IF NOT EXISTS work_item_specs (
    spec_id TEXT PRIMARY KEY NOT NULL,
    work_item_id TEXT NOT NULL,
    version INTEGER NOT NULL CHECK (version >= 1),
    schema_version INTEGER NOT NULL CHECK (schema_version = 1),
    objective TEXT NOT NULL CHECK (length(trim(objective)) BETWEEN 1 AND 4000),
    in_scope_json TEXT NOT NULL,
    non_goals_json TEXT NOT NULL,
    acceptance_criteria_json TEXT NOT NULL,
    priority INTEGER NOT NULL CHECK (priority BETWEEN 1 AND 5),
    source_issue_snapshot_json TEXT,
    source_issue_digest TEXT,
    source_issue_observed_at TEXT,
    source_issue_updated_at TEXT,
    knowledge_commit TEXT NOT NULL,
    knowledge_digest TEXT NOT NULL,
    knowledge_claims_json TEXT NOT NULL,
    created_by_principal_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (work_item_id, version),
    FOREIGN KEY (work_item_id) REFERENCES work_items(work_item_id)
        ON UPDATE RESTRICT ON DELETE RESTRICT,
    CHECK (
        (source_issue_snapshot_json IS NULL AND source_issue_digest IS NULL
         AND source_issue_observed_at IS NULL AND source_issue_updated_at IS NULL)
        OR
        (source_issue_snapshot_json IS NOT NULL AND source_issue_digest IS NOT NULL
         AND length(source_issue_digest) = 64 AND source_issue_observed_at IS NOT NULL
         AND source_issue_updated_at IS NOT NULL)
    )
);

CREATE TABLE IF NOT EXISTS work_item_dependencies (
    work_item_id TEXT NOT NULL,
    spec_version INTEGER NOT NULL CHECK (spec_version >= 1),
    depends_on_work_item_id TEXT NOT NULL,
    dependency_kind TEXT NOT NULL CHECK (dependency_kind = 'hard'),
    created_at TEXT NOT NULL,
    PRIMARY KEY (work_item_id, spec_version, depends_on_work_item_id),
    CHECK (work_item_id <> depends_on_work_item_id),
    FOREIGN KEY (work_item_id, spec_version)
        REFERENCES work_item_specs(work_item_id, version)
        ON UPDATE RESTRICT ON DELETE RESTRICT,
    FOREIGN KEY (depends_on_work_item_id)
        REFERENCES work_items(work_item_id)
        ON UPDATE RESTRICT ON DELETE RESTRICT
);

CREATE INDEX IF NOT EXISTS ix_work_item_specs_current
ON work_item_specs(work_item_id, version DESC);

CREATE INDEX IF NOT EXISTS ix_work_item_dependencies_target
ON work_item_dependencies(depends_on_work_item_id, work_item_id, spec_version);

CREATE TRIGGER IF NOT EXISTS trg_work_item_specs_no_update
BEFORE UPDATE ON work_item_specs
BEGIN
    SELECT RAISE(ABORT, 'WorkItemSpec versions are immutable');
END;

CREATE TRIGGER IF NOT EXISTS trg_work_item_specs_no_delete
BEFORE DELETE ON work_item_specs
BEGIN
    SELECT RAISE(ABORT, 'WorkItemSpec versions are immutable');
END;

CREATE TRIGGER IF NOT EXISTS trg_work_item_dependencies_no_update
BEFORE UPDATE ON work_item_dependencies
BEGIN
    SELECT RAISE(ABORT, 'WorkItem dependency edges are immutable');
END;

CREATE TRIGGER IF NOT EXISTS trg_work_item_dependencies_no_delete
BEFORE DELETE ON work_item_dependencies
BEGIN
    SELECT RAISE(ABORT, 'WorkItem dependency edges are immutable');
END;


CREATE TABLE IF NOT EXISTS work_item_capability_grants (
    grant_id TEXT PRIMARY KEY NOT NULL,
    work_item_id TEXT NOT NULL,
    principal_id TEXT NOT NULL,
    capability TEXT NOT NULL CHECK (capability IN (
        'read_context','worker','reviewer','coordinator','assign','accept','cancel','review'
    )),
    granted_by_principal_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    revoked_at TEXT,
    revoked_by_principal_id TEXT,
    revoke_reason TEXT,
    FOREIGN KEY (work_item_id) REFERENCES work_items(work_item_id)
        ON UPDATE RESTRICT ON DELETE RESTRICT,
    CHECK ((revoked_at IS NULL AND revoked_by_principal_id IS NULL AND revoke_reason IS NULL)
        OR (revoked_at IS NOT NULL AND revoked_by_principal_id IS NOT NULL AND revoke_reason IS NOT NULL))
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_work_item_capability_active
ON work_item_capability_grants(work_item_id,principal_id,capability)
WHERE revoked_at IS NULL;

CREATE TABLE IF NOT EXISTS work_item_capability_events (
    event_id TEXT PRIMARY KEY NOT NULL,
    grant_id TEXT NOT NULL,
    work_item_id TEXT NOT NULL,
    principal_id TEXT NOT NULL,
    capability TEXT NOT NULL,
    event_type TEXT NOT NULL CHECK (event_type IN ('granted','revoked')),
    actor_principal_id TEXT NOT NULL,
    reason TEXT,
    request_id TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY (grant_id) REFERENCES work_item_capability_grants(grant_id)
        ON UPDATE RESTRICT ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS work_item_assignment_reservations (
    reservation_id TEXT PRIMARY KEY NOT NULL,
    assignment_id TEXT NOT NULL UNIQUE,
    work_item_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    principal_id TEXT NOT NULL,
    requested_by_principal_id TEXT NOT NULL,
    capability_grant_id TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('worker','reviewer')),
    generation INTEGER NOT NULL CHECK (generation >= 1),
    spec_version INTEGER NOT NULL CHECK (spec_version >= 1),
    worker_assignment_id TEXT,
    base_sha TEXT,
    target_head_sha TEXT,
    session_link_id TEXT NOT NULL UNIQUE,
    attempt_id TEXT NOT NULL UNIQUE,
    job_id TEXT NOT NULL UNIQUE,
    idempotency_key TEXT NOT NULL,
    request_digest TEXT NOT NULL,
    prompt_template_version INTEGER NOT NULL,
    prompt_policy_digest TEXT NOT NULL,
    context_policy_digest TEXT NOT NULL,
    capability_profile_digest TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN (
        'PREPARED','POST_STARTED','EVIDENCE_DURABLE','PROVISIONED',
        'NOT_SUBMITTED','OUTCOME_UNKNOWN','REVOKED','REJECTED'
    )),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    post_started_at TEXT,
    FOREIGN KEY (work_item_id) REFERENCES work_items(work_item_id)
        ON UPDATE RESTRICT ON DELETE RESTRICT,
    FOREIGN KEY (capability_grant_id) REFERENCES work_item_capability_grants(grant_id)
        ON UPDATE RESTRICT ON DELETE RESTRICT,
    FOREIGN KEY (worker_assignment_id) REFERENCES work_item_assignments(assignment_id)
        ON UPDATE RESTRICT ON DELETE RESTRICT
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_work_item_assignment_generation
ON work_item_assignment_reservations(work_item_id,role,generation);
CREATE UNIQUE INDEX IF NOT EXISTS ux_work_item_assignment_idempotency
ON work_item_assignment_reservations(tenant_id,requested_by_principal_id,idempotency_key);
CREATE INDEX IF NOT EXISTS ix_work_item_assignment_reservations_state
ON work_item_assignment_reservations(work_item_id,state,created_at);


CREATE TABLE IF NOT EXISTS work_item_provision_receipts (
    attempt_id TEXT PRIMARY KEY NOT NULL,
    job_id TEXT NOT NULL UNIQUE,
    reservation_id TEXT NOT NULL UNIQUE,
    work_item_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    requested_by_principal_id TEXT NOT NULL,
    account TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('PREPARED','POST_STARTED','EVIDENCE_DURABLE','PROVISIONED','NOT_SUBMITTED','OUTCOME_UNKNOWN','REJECTED')),
    prompt_digest TEXT NOT NULL,
    evidence_json TEXT,
    evidence_digest TEXT,
    conversation_id TEXT,
    user_message_id TEXT,
    assistant_message_id TEXT,
    reply_sha256 TEXT,
    archive_path TEXT,
    archive_sha256 TEXT,
    archive_size INTEGER,
    created_at TEXT NOT NULL,
    post_started_at TEXT,
    evidence_durable_at TEXT,
    finalized_at TEXT,
    FOREIGN KEY (attempt_id) REFERENCES chatgpt_work_item_attempts(attempt_id) ON DELETE RESTRICT,
    FOREIGN KEY (job_id) REFERENCES chatgpt_jobs(job_id) ON DELETE RESTRICT,
    FOREIGN KEY (reservation_id) REFERENCES work_item_assignment_reservations(reservation_id) ON DELETE RESTRICT,
    FOREIGN KEY (work_item_id) REFERENCES work_items(work_item_id) ON DELETE RESTRICT,
    CHECK (state NOT IN ('POST_STARTED','EVIDENCE_DURABLE','PROVISIONED','OUTCOME_UNKNOWN') OR post_started_at IS NOT NULL),
    CHECK (state NOT IN ('EVIDENCE_DURABLE','PROVISIONED') OR (
        evidence_json IS NOT NULL AND evidence_digest IS NOT NULL
        AND conversation_id IS NOT NULL AND user_message_id IS NOT NULL
        AND assistant_message_id IS NOT NULL AND reply_sha256 IS NOT NULL
        AND archive_path IS NOT NULL AND archive_sha256 IS NOT NULL
        AND archive_size IS NOT NULL AND archive_size > 0
        AND evidence_durable_at IS NOT NULL
    )),
    CHECK (state != 'PROVISIONED' OR finalized_at IS NOT NULL)
);

CREATE TRIGGER IF NOT EXISTS trg_work_item_provision_receipt_identity_immutable
BEFORE UPDATE OF attempt_id,job_id,reservation_id,work_item_id,tenant_id,requested_by_principal_id,account,prompt_digest,created_at
ON work_item_provision_receipts
BEGIN SELECT RAISE(ABORT,'provision receipt identity is immutable'); END;
CREATE TRIGGER IF NOT EXISTS trg_work_item_provision_receipt_state_transition
BEFORE UPDATE OF state ON work_item_provision_receipts
WHEN NOT ((OLD.state='PREPARED' AND NEW.state IN ('POST_STARTED','NOT_SUBMITTED','REJECTED'))
 OR (OLD.state='POST_STARTED' AND NEW.state IN ('EVIDENCE_DURABLE','OUTCOME_UNKNOWN'))
 OR (OLD.state='EVIDENCE_DURABLE' AND NEW.state='PROVISIONED')
 OR (OLD.state='OUTCOME_UNKNOWN' AND NEW.state='REJECTED'))
BEGIN SELECT RAISE(ABORT,'invalid WorkItem provision receipt transition'); END;
CREATE TRIGGER IF NOT EXISTS trg_work_item_provision_receipt_evidence_immutable
BEFORE UPDATE ON work_item_provision_receipts
WHEN OLD.state IN ('EVIDENCE_DURABLE','PROVISIONED','REJECTED')
 AND (OLD.evidence_json IS NOT NEW.evidence_json
   OR OLD.evidence_digest IS NOT NEW.evidence_digest
   OR OLD.conversation_id IS NOT NEW.conversation_id
   OR OLD.user_message_id IS NOT NEW.user_message_id
   OR OLD.assistant_message_id IS NOT NEW.assistant_message_id
   OR OLD.reply_sha256 IS NOT NEW.reply_sha256
   OR OLD.archive_path IS NOT NEW.archive_path
   OR OLD.archive_sha256 IS NOT NEW.archive_sha256
   OR OLD.archive_size IS NOT NEW.archive_size
   OR OLD.evidence_durable_at IS NOT NEW.evidence_durable_at)
BEGIN SELECT RAISE(ABORT,'WorkItem provision evidence is immutable'); END;
CREATE TRIGGER IF NOT EXISTS trg_work_item_provision_receipt_no_delete
BEFORE DELETE ON work_item_provision_receipts
BEGIN SELECT RAISE(ABORT,'provision receipts are immutable'); END;
CREATE TRIGGER IF NOT EXISTS trg_work_item_provision_receipt_no_update_after_terminal
BEFORE UPDATE ON work_item_provision_receipts
WHEN OLD.state IN ('PROVISIONED','NOT_SUBMITTED','REJECTED')
BEGIN SELECT RAISE(ABORT,'terminal WorkItem provision receipts are immutable'); END;

CREATE TABLE IF NOT EXISTS work_item_assignments (
    assignment_id TEXT PRIMARY KEY NOT NULL,
    reservation_id TEXT NOT NULL UNIQUE,
    work_item_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    principal_id TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('worker','reviewer')),
    generation INTEGER NOT NULL CHECK (generation >= 1),
    spec_version INTEGER NOT NULL CHECK (spec_version >= 1),
    session_id TEXT NOT NULL UNIQUE,
    session_link_id TEXT NOT NULL UNIQUE,
    worker_assignment_id TEXT,
    base_sha TEXT,
    target_head_sha TEXT,
    prompt_template_version INTEGER NOT NULL,
    prompt_policy_digest TEXT NOT NULL,
    context_policy_digest TEXT NOT NULL,
    capability_profile_digest TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('active','superseded','revoked','completed')),
    created_at TEXT NOT NULL,
    activated_at TEXT NOT NULL,
    ended_at TEXT,
    FOREIGN KEY (reservation_id) REFERENCES work_item_assignment_reservations(reservation_id)
        ON UPDATE RESTRICT ON DELETE RESTRICT,
    FOREIGN KEY (work_item_id) REFERENCES work_items(work_item_id)
        ON UPDATE RESTRICT ON DELETE RESTRICT,
    FOREIGN KEY (session_link_id) REFERENCES session_links(link_id)
        ON UPDATE RESTRICT ON DELETE RESTRICT,
    FOREIGN KEY (worker_assignment_id) REFERENCES work_item_assignments(assignment_id)
        ON UPDATE RESTRICT ON DELETE RESTRICT
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_work_item_active_worker
ON work_item_assignments(work_item_id) WHERE role='worker' AND status='active';
CREATE UNIQUE INDEX IF NOT EXISTS ux_work_item_active_reviewer
ON work_item_assignments(work_item_id,worker_assignment_id,target_head_sha)
WHERE role='reviewer' AND status='active';

CREATE TABLE IF NOT EXISTS work_item_assignment_events (
    event_id TEXT PRIMARY KEY NOT NULL,
    assignment_id TEXT,
    reservation_id TEXT,
    work_item_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    from_state TEXT,
    to_state TEXT,
    actor_principal_id TEXT NOT NULL,
    reason TEXT,
    request_id TEXT,
    metadata_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (assignment_id) REFERENCES work_item_assignments(assignment_id)
        ON UPDATE RESTRICT ON DELETE RESTRICT,
    FOREIGN KEY (reservation_id) REFERENCES work_item_assignment_reservations(reservation_id)
        ON UPDATE RESTRICT ON DELETE RESTRICT,
    FOREIGN KEY (work_item_id) REFERENCES work_items(work_item_id)
        ON UPDATE RESTRICT ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS work_item_evidence (
    evidence_id TEXT PRIMARY KEY NOT NULL,
    work_item_id TEXT NOT NULL,
    spec_version INTEGER NOT NULL,
    assignment_id TEXT,
    attempt_id TEXT NOT NULL,
    evidence_type TEXT NOT NULL,
    head_sha TEXT,
    payload_json TEXT NOT NULL,
    payload_digest TEXT NOT NULL,
    verification_state TEXT NOT NULL CHECK (verification_state IN ('verified','rejected','pending')),
    created_by_principal_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (work_item_id) REFERENCES work_items(work_item_id)
        ON UPDATE RESTRICT ON DELETE RESTRICT,
    FOREIGN KEY (assignment_id) REFERENCES work_item_assignments(assignment_id)
        ON UPDATE RESTRICT ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS work_item_acceptances (
    acceptance_id TEXT PRIMARY KEY NOT NULL,
    work_item_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    spec_version INTEGER NOT NULL,
    worker_assignment_id TEXT NOT NULL,
    reviewer_assignment_id TEXT NOT NULL,
    head_sha TEXT NOT NULL,
    evidence_digest TEXT NOT NULL,
    accepted_by_principal_id TEXT NOT NULL,
    accepted_at TEXT NOT NULL,
    request_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    FOREIGN KEY (work_item_id) REFERENCES work_items(work_item_id)
        ON UPDATE RESTRICT ON DELETE RESTRICT,
    FOREIGN KEY (worker_assignment_id) REFERENCES work_item_assignments(assignment_id)
        ON UPDATE RESTRICT ON DELETE RESTRICT,
    FOREIGN KEY (reviewer_assignment_id) REFERENCES work_item_assignments(assignment_id)
        ON UPDATE RESTRICT ON DELETE RESTRICT,
    UNIQUE (work_item_id,revision,spec_version)
);

CREATE TABLE IF NOT EXISTS work_item_cancellations (
    cancellation_id TEXT PRIMARY KEY NOT NULL,
    work_item_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    spec_version INTEGER NOT NULL,
    cancelled_by_principal_id TEXT NOT NULL,
    reason TEXT NOT NULL,
    request_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    cancelled_at TEXT NOT NULL,
    FOREIGN KEY (work_item_id) REFERENCES work_items(work_item_id)
        ON UPDATE RESTRICT ON DELETE RESTRICT,
    UNIQUE (work_item_id,revision,spec_version)
);

CREATE TRIGGER IF NOT EXISTS trg_work_item_capability_grant_identity_immutable
BEFORE UPDATE OF grant_id,work_item_id,principal_id,capability,granted_by_principal_id,created_at
ON work_item_capability_grants
BEGIN
    SELECT RAISE(ABORT, 'WorkItem capability grant identity is immutable');
END;

CREATE TRIGGER IF NOT EXISTS trg_work_item_capability_grant_no_delete
BEFORE DELETE ON work_item_capability_grants
BEGIN
    SELECT RAISE(ABORT, 'WorkItem capability grant history is immutable');
END;

CREATE TRIGGER IF NOT EXISTS trg_work_item_capability_events_no_update
BEFORE UPDATE ON work_item_capability_events
BEGIN
    SELECT RAISE(ABORT, 'WorkItem capability event history is append-only');
END;
CREATE TRIGGER IF NOT EXISTS trg_work_item_capability_events_no_delete
BEFORE DELETE ON work_item_capability_events
BEGIN
    SELECT RAISE(ABORT, 'WorkItem capability event history is append-only');
END;
CREATE TRIGGER IF NOT EXISTS trg_work_item_capability_grant_revoke_only
BEFORE UPDATE ON work_item_capability_grants
WHEN NOT (
    OLD.revoked_at IS NULL AND NEW.revoked_at IS NOT NULL
    AND NEW.grant_id=OLD.grant_id AND NEW.work_item_id=OLD.work_item_id
    AND NEW.principal_id=OLD.principal_id AND NEW.capability=OLD.capability
    AND NEW.granted_by_principal_id=OLD.granted_by_principal_id
    AND NEW.created_at=OLD.created_at
    AND NEW.revoked_by_principal_id IS NOT NULL AND NEW.revoke_reason IS NOT NULL
)
BEGIN
    SELECT RAISE(ABORT, 'WorkItem capability grants may only be revoked once');
END;

CREATE TRIGGER IF NOT EXISTS trg_work_item_assignment_reservation_identity_immutable
BEFORE UPDATE OF reservation_id,assignment_id,work_item_id,tenant_id,principal_id,
    requested_by_principal_id,capability_grant_id,role,generation,
    spec_version,worker_assignment_id,base_sha,target_head_sha,session_link_id,attempt_id,job_id,
    idempotency_key,request_digest,prompt_template_version,prompt_policy_digest,
    context_policy_digest,capability_profile_digest,created_at
ON work_item_assignment_reservations
BEGIN
    SELECT RAISE(ABORT, 'Assignment reservation identity is immutable');
END;

CREATE TRIGGER IF NOT EXISTS trg_work_item_assignment_identity_immutable
BEFORE UPDATE OF assignment_id,reservation_id,work_item_id,tenant_id,principal_id,role,generation,
    spec_version,session_id,session_link_id,worker_assignment_id,base_sha,target_head_sha,
    prompt_template_version,prompt_policy_digest,context_policy_digest,capability_profile_digest,
    created_at,activated_at
ON work_item_assignments
BEGIN
    SELECT RAISE(ABORT, 'Assignment identity is immutable');
END;

CREATE TRIGGER IF NOT EXISTS trg_work_item_assignment_reservations_no_delete
BEFORE DELETE ON work_item_assignment_reservations
BEGIN
    SELECT RAISE(ABORT, 'Assignment reservation history is immutable');
END;

CREATE TRIGGER IF NOT EXISTS trg_work_item_assignment_reservations_no_update_after_terminal
BEFORE UPDATE ON work_item_assignment_reservations
WHEN OLD.state IN ('PROVISIONED','NOT_SUBMITTED','REVOKED','REJECTED')
BEGIN
    SELECT RAISE(ABORT, 'terminal Assignment reservations are immutable');
END;

CREATE TRIGGER IF NOT EXISTS trg_work_item_assignments_no_delete
BEFORE DELETE ON work_item_assignments
BEGIN
    SELECT RAISE(ABORT, 'Assignment identity is immutable');
END;

CREATE TRIGGER IF NOT EXISTS trg_work_item_assignments_no_update_after_terminal
BEFORE UPDATE ON work_item_assignments
WHEN OLD.status IN ('superseded','revoked','completed')
BEGIN
    SELECT RAISE(ABORT, 'terminal Assignment records are immutable');
END;

CREATE TRIGGER IF NOT EXISTS trg_work_item_assignment_state_transition
BEFORE UPDATE OF status ON work_item_assignments
WHEN NOT (
    OLD.status='active' AND NEW.status IN ('superseded','revoked','completed')
)
BEGIN
    SELECT RAISE(ABORT, 'invalid Assignment state transition');
END;

CREATE TRIGGER IF NOT EXISTS trg_work_item_assignment_reservation_state_transition
BEFORE UPDATE OF state ON work_item_assignment_reservations
WHEN NOT (
    (OLD.state='PREPARED' AND NEW.state IN ('POST_STARTED','NOT_SUBMITTED','REVOKED','REJECTED'))
    OR (OLD.state='POST_STARTED' AND NEW.state IN ('EVIDENCE_DURABLE','OUTCOME_UNKNOWN'))
    OR (OLD.state='EVIDENCE_DURABLE' AND NEW.state='PROVISIONED')
    OR (OLD.state='OUTCOME_UNKNOWN' AND NEW.state='REJECTED')
)
BEGIN
    SELECT RAISE(ABORT, 'invalid Assignment reservation state transition');
END;

CREATE UNIQUE INDEX IF NOT EXISTS ux_work_item_evidence_attempt_type
ON work_item_evidence(attempt_id,evidence_type);
CREATE UNIQUE INDEX IF NOT EXISTS ux_work_item_acceptance_idempotency
ON work_item_acceptances(work_item_id,idempotency_key);
CREATE UNIQUE INDEX IF NOT EXISTS ux_work_item_cancellation_idempotency
ON work_item_cancellations(work_item_id,idempotency_key);

CREATE TRIGGER IF NOT EXISTS trg_work_item_assignment_events_no_update
BEFORE UPDATE ON work_item_assignment_events
BEGIN
    SELECT RAISE(ABORT, 'Assignment event history is append-only');
END;
CREATE TRIGGER IF NOT EXISTS trg_work_item_assignment_events_no_delete
BEFORE DELETE ON work_item_assignment_events
BEGIN
    SELECT RAISE(ABORT, 'Assignment event history is append-only');
END;
CREATE TRIGGER IF NOT EXISTS trg_work_item_evidence_no_update
BEFORE UPDATE ON work_item_evidence
BEGIN
    SELECT RAISE(ABORT, 'WorkItem evidence is append-only');
END;
CREATE TRIGGER IF NOT EXISTS trg_work_item_evidence_no_delete
BEFORE DELETE ON work_item_evidence
BEGIN
    SELECT RAISE(ABORT, 'WorkItem evidence is append-only');
END;
CREATE TRIGGER IF NOT EXISTS trg_work_item_acceptances_no_update
BEFORE UPDATE ON work_item_acceptances
BEGIN
    SELECT RAISE(ABORT, 'Owner Acceptance is append-only');
END;
CREATE TRIGGER IF NOT EXISTS trg_work_item_acceptances_no_delete
BEFORE DELETE ON work_item_acceptances
BEGIN
    SELECT RAISE(ABORT, 'Owner Acceptance is append-only');
END;
CREATE TRIGGER IF NOT EXISTS trg_work_item_cancellations_no_update
BEFORE UPDATE ON work_item_cancellations
BEGIN
    SELECT RAISE(ABORT, 'WorkItem cancellation is append-only');
END;
CREATE TRIGGER IF NOT EXISTS trg_work_item_cancellations_no_delete
BEFORE DELETE ON work_item_cancellations
BEGIN
    SELECT RAISE(ABORT, 'WorkItem cancellation is append-only');
END;

CREATE TABLE IF NOT EXISTS authority_landing_events (
    event_id TEXT PRIMARY KEY NOT NULL,
    session_id TEXT NOT NULL,
    work_item_id TEXT,
    attempt_id TEXT,
    link_id TEXT,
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


class UnconfirmedSession(AuthorityError):
    """The session identifier is not in the accepted canonical form."""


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


def _spec_text(value: Any, field: str, *, max_chars: int = MAX_SPEC_TEXT_CHARS) -> str:
    if not isinstance(value, str):
        raise AuthorityError("%s must be text" % field)
    normalized = value.strip()
    if not normalized or len(normalized) > max_chars or "\x00" in normalized:
        raise AuthorityError("%s must contain 1..%d characters" % (field, max_chars))
    return normalized


def _spec_text_list(value: Any, field: str, *, required: bool) -> List[str]:
    if not isinstance(value, list) or len(value) > MAX_SPEC_LIST_ITEMS:
        raise AuthorityError("%s must be a list of at most %d strings" % (field, MAX_SPEC_LIST_ITEMS))
    if required and not value:
        raise AuthorityError("%s must not be empty" % field)
    result = [_spec_text(item, field + "[]", max_chars=1000) for item in value]
    if len(set(result)) != len(result):
        raise AuthorityError("%s must not contain duplicates" % field)
    return result


def _spec_timestamp(value: Any, field: str) -> str:
    normalized = _spec_text(value, field, max_chars=64)
    if not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})",
        normalized,
    ):
        raise AuthorityError("%s must be an RFC3339 timestamp with timezone" % field)
    return normalized


def _validate_idempotency_uuid4(value: Any) -> str:
    try:
        parsed = uuid.UUID(value)
    except (ValueError, TypeError, AttributeError) as exc:
        raise AuthorityError("idempotency_key must be a canonical UUIDv4") from exc
    if parsed.version != 4 or str(parsed) != value:
        raise AuthorityError("idempotency_key must be a canonical UUIDv4")
    return value


def _spec_sha(value: Any, field: str, length: int) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{%d}" % length, value):
        raise AuthorityError("%s must be %d lowercase hexadecimal characters" % (field, length))
    return value


def _canonical_work_item_spec(
    *, kind: str, objective: Any, in_scope: Any, non_goals: Any,
    acceptance_criteria: Any, priority: Any, dependencies: Any,
    primary_issue_repo: Any, primary_issue_number: Any,
    source_issue_snapshot: Any, source_issue_observed_at: Any,
    source_issue_updated_at: Any, knowledge_commit: Any,
    knowledge_digest: Any, knowledge_claims: Any,
) -> Dict[str, Any]:
    if kind not in ("development", "operational"):
        raise AuthorityError("kind must be development or operational")
    if isinstance(priority, bool) or not isinstance(priority, int) or not 1 <= priority <= 5:
        raise AuthorityError("priority must be an integer from 1 to 5")
    if not isinstance(dependencies, list) or len(dependencies) > MAX_SPEC_LIST_ITEMS:
        raise AuthorityError("dependencies must be a list of at most %d WorkItem IDs" % MAX_SPEC_LIST_ITEMS)
    normalized_dependencies = []
    for dependency in dependencies:
        validate_work_item_id(dependency)
        if dependency in normalized_dependencies:
            raise AuthorityError("dependencies must not contain duplicates")
        normalized_dependencies.append(dependency)
    normalized_dependencies.sort()

    repo = primary_issue_repo
    number = primary_issue_number
    snapshot_json = None
    source_digest = None
    observed_at = None
    source_updated_at = None
    has_issue_fields = any(value is not None for value in (
        repo, number, source_issue_snapshot, source_issue_observed_at, source_issue_updated_at
    ))
    if kind == "development" and not has_issue_fields:
        raise AuthorityError("development WorkItems require a primary Issue snapshot")
    if has_issue_fields:
        if not isinstance(repo, str) or repo not in PRIMARY_ISSUE_REPOSITORIES:
            raise AuthorityError("primary_issue_repo is not in the v1 repository allowlist")
        if isinstance(number, bool) or not isinstance(number, int) or number < 1:
            raise AuthorityError("primary_issue_number must be a positive integer")
        if not isinstance(source_issue_snapshot, dict):
            raise AuthorityError("source_issue_snapshot must be an object")
        if set(source_issue_snapshot) - {"title", "body", "state", "labels"}:
            raise AuthorityError("source_issue_snapshot contains unsupported fields")
        title = _spec_text(source_issue_snapshot.get("title"), "source_issue_snapshot.title", max_chars=512)
        body = source_issue_snapshot.get("body")
        if not isinstance(body, str) or len(body) > 50000 or "\x00" in body:
            raise AuthorityError("source_issue_snapshot.body must be text up to 50000 characters")
        state = source_issue_snapshot.get("state")
        if state not in ("open", "closed"):
            raise AuthorityError("source_issue_snapshot.state must be open or closed")
        labels = _spec_text_list(source_issue_snapshot.get("labels", []), "source_issue_snapshot.labels", required=False)
        labels = sorted(labels, key=lambda item: item.casefold())
        snapshot = {"title": title, "body": body, "state": state, "labels": labels}
        snapshot_json = json.dumps(snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        source_digest = hashlib.sha256(snapshot_json.encode("utf-8")).hexdigest()
        observed_at = _spec_timestamp(source_issue_observed_at, "source_issue_observed_at")
        source_updated_at = _spec_timestamp(source_issue_updated_at, "source_issue_updated_at")
    elif kind == "development":
        raise AuthorityError("development WorkItems require primary Issue provenance")

    return {
        "kind": kind,
        "objective": _spec_text(objective, "objective"),
        "in_scope": _spec_text_list(in_scope, "in_scope", required=True),
        "non_goals": _spec_text_list(non_goals, "non_goals", required=False),
        "acceptance_criteria": _spec_text_list(acceptance_criteria, "acceptance_criteria", required=True),
        "priority": priority,
        "dependencies": normalized_dependencies,
        "primary_issue_repo": repo,
        "primary_issue_number": number,
        "source_issue_snapshot_json": snapshot_json,
        "source_issue_digest": source_digest,
        "source_issue_observed_at": observed_at,
        "source_issue_updated_at": source_updated_at,
        "knowledge_commit": _spec_sha(knowledge_commit, "knowledge_commit", 40),
        "knowledge_digest": _spec_sha(knowledge_digest, "knowledge_digest", 64),
        "knowledge_claims": _spec_text_list(knowledge_claims, "knowledge_claims", required=True),
    }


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
    return WorkItem(
        work_item_id=row["work_item_id"],
        status=row["status"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _row_to_session_link(row: sqlite3.Row) -> SessionLink:
    return SessionLink(
        link_id=row["link_id"],
        session_id=row["session_id"],
        work_item_id=row["work_item_id"],
        linked_at=row["linked_at"],
        unlinked_at=row["unlinked_at"],
    )


class SecureWorkItemStore:
    """WorkItemStore plus transactional ownership, grants, links and audit."""

    def __init__(
        self,
        database_path: Path,
        store: Optional[WorkItemStore] = None,
        principal_directory: Optional[PrincipalDirectory] = None,
        completion_event_publisher: Optional[Callable[..., Any]] = None,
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

    def initialize(self) -> None:
        self._store.initialize()
        conn = self._connect()
        try:
            conn.executescript(AUTHZ_DDL)
            # V2 metadata is additive. Existing v0.1 WorkItems remain explicit
            # workflow_version=0 operational shells; never synthesize a Spec,
            # Assignment, Attempt or primary Issue for historical rows.
            conn.execute("BEGIN IMMEDIATE")
            try:
                work_item_columns = {
                    row["name"]
                    for row in conn.execute("PRAGMA table_info(work_items)").fetchall()
                }
                additions = {
                    "workflow_version": "INTEGER NOT NULL DEFAULT 0",
                    "kind": "TEXT NOT NULL DEFAULT 'legacy_unclassified'",
                    "primary_issue_repo": "TEXT",
                    "primary_issue_number": "INTEGER",
                    "revision": "INTEGER NOT NULL DEFAULT 0",
                    "current_spec_version": "INTEGER NOT NULL DEFAULT 0",
                }
                for column, definition in additions.items():
                    if column not in work_item_columns:
                        conn.execute(
                            "ALTER TABLE work_items ADD COLUMN %s %s" % (column, definition)
                        )
                conn.execute(
                    "UPDATE work_items SET workflow_version=0, kind='legacy_unclassified', "
                    "revision=0, current_spec_version=0 "
                    "WHERE workflow_version IS NULL OR kind IS NULL "
                    "OR revision IS NULL OR current_spec_version IS NULL"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS ix_work_items_v2_kind_revision "
                    "ON work_items(workflow_version, kind, revision, current_spec_version)"
                )
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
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
            conn.execute("PRAGMA busy_timeout = 3000")
            secure_sqlite_artifacts(self.database_path)
            return conn
        except BaseException:
            conn.close()
            raise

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

    # -- WorkItem operations -------------------------------------------------

    def create_work_item(
        self,
        principal: Principal,
        request_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> WorkItem:
        """Create WorkItem and owner row atomically; no intermediate orphan."""
        operation_id = idempotency_key if idempotency_key is not None else request_id
        now = _utc_now()
        work_item_id = "wi_" + str(uuid.uuid4())
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            replay = self._operation_begin(
                conn, principal, "work_item.create", operation_id, {}
            )
            if replay is not _NO_OPERATION_RECEIPT:
                conn.execute("COMMIT")
                return WorkItem(**replay)
            conn.execute(
                "INSERT INTO work_items(work_item_id, status, created_at, updated_at) "
                "VALUES (?, 'active', ?, ?)",
                (work_item_id, now, now),
            )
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
                conn, principal, "work_item.create", operation_id,
                {"work_item_id": work_item_id, "status": "active",
                 "created_at": now, "updated_at": now},
            )
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
        return WorkItem(work_item_id, "active", now, now)

    def create_work_item_v1(
        self,
        principal: Principal,
        *,
        kind: str,
        objective: str,
        in_scope: List[str],
        non_goals: List[str],
        acceptance_criteria: List[str],
        priority: int,
        knowledge_commit: str,
        knowledge_digest: str,
        knowledge_claims: List[str],
        idempotency_key: str,
        dependencies: Optional[List[str]] = None,
        primary_issue_repo: Optional[str] = None,
        primary_issue_number: Optional[int] = None,
        source_issue_snapshot: Optional[Dict[str, Any]] = None,
        source_issue_observed_at: Optional[str] = None,
        source_issue_updated_at: Optional[str] = None,
        request_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Create a v1 WorkItem, immutable initial Spec and hard edges atomically."""
        spec = _canonical_work_item_spec(
            kind=kind, objective=objective, in_scope=in_scope,
            non_goals=non_goals, acceptance_criteria=acceptance_criteria,
            priority=priority, dependencies=dependencies or [],
            primary_issue_repo=primary_issue_repo,
            primary_issue_number=primary_issue_number,
            source_issue_snapshot=source_issue_snapshot,
            source_issue_observed_at=source_issue_observed_at,
            source_issue_updated_at=source_issue_updated_at,
            knowledge_commit=knowledge_commit, knowledge_digest=knowledge_digest,
            knowledge_claims=knowledge_claims,
        )
        operation_id = _validate_idempotency_uuid4(idempotency_key)
        work_item_id = "wi_" + str(uuid.uuid4())
        spec_id = "wsp_" + str(uuid.uuid4())
        now = _utc_now()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            replay = self._operation_begin(
                conn, principal, "work_item.create.v1", operation_id, spec
            )
            if replay is not _NO_OPERATION_RECEIPT:
                conn.execute("COMMIT")
                return replay

            dependency_ids = spec["dependencies"]
            if dependency_ids:
                placeholders = ",".join("?" for _ in dependency_ids)
                rows = conn.execute(
                    "SELECT work_item_id FROM work_item_owners "
                    "WHERE tenant_id=? AND work_item_id IN (%s)" % placeholders,
                    (principal.tenant_id, *dependency_ids),
                ).fetchall()
                visible = {row["work_item_id"] for row in rows}
                if visible != set(dependency_ids):
                    raise NotAuthorized()

            conn.execute(
                "INSERT INTO work_items(work_item_id,status,created_at,updated_at,"
                "workflow_version,kind,primary_issue_repo,primary_issue_number,revision,current_spec_version) "
                "VALUES (?,'active',?,?,1,?,?,?,1,1)",
                (work_item_id, now, now, spec["kind"], spec["primary_issue_repo"], spec["primary_issue_number"]),
            )
            conn.execute(
                "INSERT INTO work_item_owners(work_item_id,tenant_id,owner_principal_id,created_at) "
                "VALUES (?,?,?,?)",
                (work_item_id, principal.tenant_id, principal.principal_id, now),
            )
            conn.execute(
                "INSERT INTO work_item_specs("
                "spec_id,work_item_id,version,schema_version,objective,in_scope_json,"
                "non_goals_json,acceptance_criteria_json,priority,source_issue_snapshot_json,"
                "source_issue_digest,source_issue_observed_at,source_issue_updated_at,"
                "knowledge_commit,knowledge_digest,knowledge_claims_json,created_by_principal_id,created_at) "
                "VALUES (?,?,1,1,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    spec_id, work_item_id, spec["objective"],
                    json.dumps(spec["in_scope"], separators=(",", ":"), ensure_ascii=False),
                    json.dumps(spec["non_goals"], separators=(",", ":"), ensure_ascii=False),
                    json.dumps(spec["acceptance_criteria"], separators=(",", ":"), ensure_ascii=False),
                    spec["priority"], spec["source_issue_snapshot_json"],
                    spec["source_issue_digest"], spec["source_issue_observed_at"],
                    spec["source_issue_updated_at"], spec["knowledge_commit"],
                    spec["knowledge_digest"],
                    json.dumps(spec["knowledge_claims"], separators=(",", ":"), ensure_ascii=False),
                    principal.principal_id, now,
                ),
            )
            for dependency_id in dependency_ids:
                conn.execute(
                    "INSERT INTO work_item_dependencies("
                    "work_item_id,spec_version,depends_on_work_item_id,dependency_kind,created_at) "
                    "VALUES (?,1,?,'hard',?)",
                    (work_item_id, dependency_id, now),
                )
            self._audit(
                conn, principal, "work_item.create.v1", work_item_id=work_item_id,
                request_id=request_id or operation_id,
            )
            result = {
                "work_item_id": work_item_id,
                "workflow_version": 1,
                "kind": spec["kind"],
                "status": "active",
                "revision": 1,
                "spec_version": 1,
                "primary_issue": (
                    {
                        "repository_full_name": spec["primary_issue_repo"],
                        "issue_number": spec["primary_issue_number"],
                        "url": "https://github.com/%s/issues/%d" % (
                            spec["primary_issue_repo"], spec["primary_issue_number"]
                        ),
                        "snapshot_digest": spec["source_issue_digest"],
                        "observed_at": spec["source_issue_observed_at"],
                        "updated_at": spec["source_issue_updated_at"],
                    } if spec["primary_issue_repo"] else None
                ),
                "spec": {
                    "spec_id": spec_id, "version": 1, "schema_version": 1,
                    "objective": spec["objective"], "in_scope": spec["in_scope"],
                    "non_goals": spec["non_goals"],
                    "acceptance_criteria": spec["acceptance_criteria"],
                    "priority": spec["priority"], "dependencies": dependency_ids,
                    "knowledge_commit": spec["knowledge_commit"],
                    "knowledge_digest": spec["knowledge_digest"],
                    "knowledge_claims": spec["knowledge_claims"],
                },
                "created_at": now, "updated_at": now,
            }
            self._operation_complete(conn, principal, "work_item.create.v1", operation_id, result)
            conn.execute("COMMIT")
            return result
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def get_work_item_v1(self, principal: Principal, work_item_id: str) -> Dict[str, Any]:
        validate_work_item_id(work_item_id)
        conn = self._connect()
        try:
            self._require(conn, principal, work_item_id, "read")
            row = conn.execute(
                "SELECT work_item_id,status,created_at,updated_at,workflow_version,kind,"
                "primary_issue_repo,primary_issue_number,revision,current_spec_version "
                "FROM work_items WHERE work_item_id=?",
                (work_item_id,),
            ).fetchone()
            if row is None or row["workflow_version"] != 1:
                raise NotAuthorized()
            result = dict(row)
            result["primary_issue"] = None
            result["spec"] = None
            if row["primary_issue_repo"]:
                result["primary_issue"] = {
                    "repository_full_name": row["primary_issue_repo"],
                    "issue_number": row["primary_issue_number"],
                    "url": "https://github.com/%s/issues/%d" % (
                        row["primary_issue_repo"], row["primary_issue_number"]
                    ),
                }
            if row["current_spec_version"]:
                spec_row = conn.execute(
                    "SELECT * FROM work_item_specs WHERE work_item_id=? AND version=?",
                    (work_item_id, row["current_spec_version"]),
                ).fetchone()
                if spec_row is None:
                    raise AuthorityError("current WorkItemSpec pointer is missing")
                spec = dict(spec_row)
                for field in ("in_scope_json", "non_goals_json", "acceptance_criteria_json", "knowledge_claims_json"):
                    spec[field[:-5]] = json.loads(spec.pop(field))
                if spec.get("source_issue_snapshot_json") is not None:
                    spec["source_issue_snapshot"] = json.loads(spec.pop("source_issue_snapshot_json"))
                dependencies = conn.execute(
                    "SELECT depends_on_work_item_id FROM work_item_dependencies "
                    "WHERE work_item_id=? AND spec_version=? ORDER BY depends_on_work_item_id",
                    (work_item_id, row["current_spec_version"]),
                ).fetchall()
                spec["dependencies"] = [item["depends_on_work_item_id"] for item in dependencies]
                result["spec"] = spec
                if result["primary_issue"] is not None:
                    result["primary_issue"]["snapshot_digest"] = spec_row["source_issue_digest"]
                    result["primary_issue"]["observed_at"] = spec_row["source_issue_observed_at"]
                    result["primary_issue"]["updated_at"] = spec_row["source_issue_updated_at"]
            return result
        finally:
            conn.close()

    @staticmethod
    def _validate_dependency_dag(
        conn: sqlite3.Connection, work_item_id: str, dependencies: List[str]
    ) -> None:
        rows = conn.execute(
            "SELECT d.work_item_id,d.depends_on_work_item_id "
            "FROM work_item_dependencies d JOIN work_items w "
            "ON w.work_item_id=d.work_item_id AND w.current_spec_version=d.spec_version"
        ).fetchall()
        adjacency: Dict[str, List[str]] = {}
        for row in rows:
            adjacency.setdefault(row["work_item_id"], []).append(row["depends_on_work_item_id"])
        adjacency[work_item_id] = list(dependencies)
        visiting = set()
        visited = set()

        def visit(node: str) -> None:
            if node in visiting:
                raise AuthorityError("WorkItem dependency graph contains a cycle")
            if node in visited:
                return
            visiting.add(node)
            for dependency in adjacency.get(node, []):
                visit(dependency)
            visiting.remove(node)
            visited.add(node)

        for node in tuple(adjacency):
            visit(node)

    def update_work_item_spec_v1(
        self,
        principal: Principal,
        work_item_id: str,
        *,
        kind: str,
        objective: str,
        in_scope: List[str],
        non_goals: List[str],
        acceptance_criteria: List[str],
        priority: int,
        knowledge_commit: str,
        knowledge_digest: str,
        knowledge_claims: List[str],
        idempotency_key: str,
        dependencies: Optional[List[str]] = None,
        primary_issue_repo: Optional[str] = None,
        primary_issue_number: Optional[int] = None,
        source_issue_snapshot: Optional[Dict[str, Any]] = None,
        source_issue_observed_at: Optional[str] = None,
        source_issue_updated_at: Optional[str] = None,
        request_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Append a new immutable Spec version and atomically switch the current pointer."""
        validate_work_item_id(work_item_id)
        spec = _canonical_work_item_spec(
            kind=kind, objective=objective, in_scope=in_scope,
            non_goals=non_goals, acceptance_criteria=acceptance_criteria,
            priority=priority, dependencies=dependencies or [],
            primary_issue_repo=primary_issue_repo,
            primary_issue_number=primary_issue_number,
            source_issue_snapshot=source_issue_snapshot,
            source_issue_observed_at=source_issue_observed_at,
            source_issue_updated_at=source_issue_updated_at,
            knowledge_commit=knowledge_commit, knowledge_digest=knowledge_digest,
            knowledge_claims=knowledge_claims,
        )
        _validate_idempotency_uuid4(idempotency_key)
        operation_payload = {"work_item_id": work_item_id, "spec": spec}
        spec_id = "wsp_" + str(uuid.uuid4())
        now = _utc_now()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._require_owner(conn, principal, work_item_id)
            replay = self._operation_begin(
                conn, principal, "work_item.spec.update.v1", idempotency_key, operation_payload
            )
            if replay is not _NO_OPERATION_RECEIPT:
                conn.execute("COMMIT")
                return replay
            item = conn.execute(
                "SELECT workflow_version,kind,primary_issue_repo,primary_issue_number,"
                "current_spec_version,revision,status FROM work_items WHERE work_item_id=?",
                (work_item_id,),
            ).fetchone()
            if item is None or item["workflow_version"] != 1:
                raise AuthorityError("only v1 WorkItems can receive a v1 Spec update")
            if item["status"] in TERMINAL_STATUSES:
                raise AuthorityError("terminal WorkItems cannot be re-specified")
            dependency_ids = spec["dependencies"]
            if dependency_ids:
                placeholders = ",".join("?" for _ in dependency_ids)
                rows = conn.execute(
                    "SELECT work_item_id FROM work_item_owners "
                    "WHERE tenant_id=? AND work_item_id IN (%s)" % placeholders,
                    (principal.tenant_id, *dependency_ids),
                ).fetchall()
                if {row["work_item_id"] for row in rows} != set(dependency_ids):
                    raise NotAuthorized()
            self._validate_dependency_dag(conn, work_item_id, dependency_ids)

            # A material Spec revision invalidates all prior active Assignments.
            # If provisioning crossed POST_STARTED, first reconcile the remote
            # side effect; never rewrite the spec under an ambiguous session.create.
            ambiguous_reservation = conn.execute(
                "SELECT reservation_id FROM work_item_assignment_reservations "
                "WHERE work_item_id=? AND state IN ('POST_STARTED','EVIDENCE_DURABLE','OUTCOME_UNKNOWN') LIMIT 1",
                (work_item_id,),
            ).fetchone()
            if ambiguous_reservation:
                raise InvalidTransition("reconcile the in-flight Assignment provisioning Attempt before re-specifying")

            attempts_exist = False
            table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chatgpt_work_item_attempts'"
            ).fetchone()
            if table is not None:
                attempts_exist = conn.execute(
                    "SELECT 1 FROM chatgpt_work_item_attempts WHERE work_item_id=? LIMIT 1",
                    (work_item_id,),
                ).fetchone() is not None
            assignments_exist = conn.execute(
                "SELECT 1 FROM work_item_assignments WHERE work_item_id=? LIMIT 1",
                (work_item_id,),
            ).fetchone() is not None
            identity_activated = attempts_exist or assignments_exist
            if identity_activated and (
                spec["primary_issue_repo"] != item["primary_issue_repo"]
                or spec["primary_issue_number"] != item["primary_issue_number"]
                or spec["kind"] != item["kind"]
            ):
                raise AuthorityError("WorkItem kind and primary Issue binding are immutable after the first Assignment or Attempt")

            # PREPARED reservations have not crossed the remote side-effect
            # boundary and can be safely revoked as part of this Spec change.
            prepared_reservations = conn.execute(
                "SELECT reservation_id,assignment_id,job_id FROM work_item_assignment_reservations "
                "WHERE work_item_id=? AND state='PREPARED'",
                (work_item_id,),
            ).fetchall()
            jobs_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chatgpt_jobs'"
            ).fetchone()
            for reservation in prepared_reservations:
                conn.execute(
                    "UPDATE work_item_assignment_reservations SET state='REVOKED',updated_at=? WHERE reservation_id=?",
                    (now, reservation["reservation_id"]),
                )
                if jobs_table is not None:
                    conn.execute(
                        "UPDATE chatgpt_jobs SET status='failed',error_json=?,completed_at=? "
                        "WHERE job_id=? AND status='queued'",
                        (json.dumps({"code": "SPEC_SUPERSEDED", "retryable": False}), now, reservation["job_id"]),
                    )
                conn.execute(
                    "INSERT INTO work_item_assignment_events("
                    "event_id,reservation_id,work_item_id,event_type,from_state,to_state,"
                    "actor_principal_id,reason,request_id,metadata_json,created_at) "
                    "VALUES (?,?,?,'reservation_revoked','PREPARED','REVOKED',?,?,?,?,?)",
                    ("waev_" + str(uuid.uuid4()), reservation["reservation_id"], work_item_id,
                     principal.principal_id, "Spec superseded", request_id or idempotency_key,
                     "{}", now),
                )

            active_assignments = conn.execute(
                "SELECT assignment_id,session_link_id FROM work_item_assignments "
                "WHERE work_item_id=? AND status='active'",
                (work_item_id,),
            ).fetchall()
            for assignment in active_assignments:
                conn.execute(
                    "UPDATE work_item_assignments SET status='superseded',ended_at=? WHERE assignment_id=?",
                    (now, assignment["assignment_id"]),
                )
                conn.execute(
                    "UPDATE session_links SET unlinked_at=? WHERE link_id=? AND unlinked_at IS NULL",
                    (now, assignment["session_link_id"]),
                )
                conn.execute(
                    "INSERT INTO work_item_assignment_events("
                    "event_id,assignment_id,work_item_id,event_type,from_state,to_state,"
                    "actor_principal_id,reason,request_id,metadata_json,created_at) "
                    "VALUES (?,?,?,'superseded','active','superseded',?,?,?,?,?)",
                    ("waev_" + str(uuid.uuid4()), assignment["assignment_id"], work_item_id,
                     principal.principal_id, "Spec superseded", request_id or idempotency_key,
                     "{}", now),
                )

            version = item["current_spec_version"] + 1
            conn.execute(
                "INSERT INTO work_item_specs("
                "spec_id,work_item_id,version,schema_version,objective,in_scope_json,"
                "non_goals_json,acceptance_criteria_json,priority,source_issue_snapshot_json,"
                "source_issue_digest,source_issue_observed_at,source_issue_updated_at,"
                "knowledge_commit,knowledge_digest,knowledge_claims_json,created_by_principal_id,created_at) "
                "VALUES (?,?,?,1,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    spec_id, work_item_id, version, spec["objective"],
                    json.dumps(spec["in_scope"], separators=(",", ":"), ensure_ascii=False),
                    json.dumps(spec["non_goals"], separators=(",", ":"), ensure_ascii=False),
                    json.dumps(spec["acceptance_criteria"], separators=(",", ":"), ensure_ascii=False),
                    spec["priority"], spec["source_issue_snapshot_json"],
                    spec["source_issue_digest"], spec["source_issue_observed_at"],
                    spec["source_issue_updated_at"], spec["knowledge_commit"],
                    spec["knowledge_digest"],
                    json.dumps(spec["knowledge_claims"], separators=(",", ":"), ensure_ascii=False),
                    principal.principal_id, now,
                ),
            )
            for dependency_id in dependency_ids:
                conn.execute(
                    "INSERT INTO work_item_dependencies("
                    "work_item_id,spec_version,depends_on_work_item_id,dependency_kind,created_at) "
                    "VALUES (?,?,?,'hard',?)",
                    (work_item_id, version, dependency_id, now),
                )
            conn.execute(
                "UPDATE work_items SET kind=?,primary_issue_repo=?,primary_issue_number=?,"
                "current_spec_version=?,revision=revision+1,updated_at=? WHERE work_item_id=?",
                (spec["kind"], spec["primary_issue_repo"], spec["primary_issue_number"], version, now, work_item_id),
            )
            self._audit(
                conn, principal, "work_item.spec.update.v1", work_item_id=work_item_id,
                request_id=request_id or idempotency_key,
            )
            result = {
                "work_item_id": work_item_id, "workflow_version": 1,
                "kind": spec["kind"], "revision": item["revision"] + 1,
                "spec_version": version, "spec_id": spec_id,
                "dependencies": dependency_ids, "updated_at": now,
                "primary_issue": (
                    {"repository_full_name": spec["primary_issue_repo"],
                     "issue_number": spec["primary_issue_number"],
                     "url": "https://github.com/%s/issues/%d" % (spec["primary_issue_repo"], spec["primary_issue_number"]),
                     "snapshot_digest": spec["source_issue_digest"]}
                    if spec["primary_issue_repo"] else None
                ),
            }
            self._operation_complete(
                conn, principal, "work_item.spec.update.v1", idempotency_key, result
            )
            conn.execute("COMMIT")
            return result
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def reserve_work_item_assignment_v1(
        self,
        principal: Principal,
        work_item_id: str,
        *,
        target_principal_id: str,
        role: str,
        spec_version: int,
        idempotency_key: str,
        base_sha: Optional[str] = None,
        worker_assignment_id: Optional[str] = None,
        target_head_sha: Optional[str] = None,
        request_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Reserve an immutable Worker/Reviewer identity before any remote POST.

        This operation preallocates Assignment, SessionLink, Attempt and Job IDs,
        but intentionally does not enqueue a Job or create a ChatGPT session.
        The private provisioner consumes this PREPARED reservation in a later step.
        """
        validate_work_item_id(work_item_id)
        _validate_idempotency_uuid4(idempotency_key)
        _validate_principal_id(target_principal_id, "target_principal_id")
        if role not in ("worker", "reviewer"):
            raise AuthorityError("role must be worker or reviewer")
        if type(spec_version) is not int or spec_version < 1:
            raise AuthorityError("spec_version must be a positive integer")
        sha_re = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
        if role == "worker":
            if not isinstance(base_sha, str) or not sha_re.fullmatch(base_sha):
                raise AuthorityError("Worker reservation requires a canonical base_sha")
            if worker_assignment_id is not None or target_head_sha is not None:
                raise AuthorityError("Worker reservation cannot include Reviewer tuple fields")
        else:
            if base_sha is not None:
                raise AuthorityError("Reviewer reservation cannot include base_sha")
            if not isinstance(worker_assignment_id, str) or not re.fullmatch(
                r"wa_[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}",
                worker_assignment_id,
            ):
                raise AuthorityError("Reviewer reservation requires a canonical worker_assignment_id")
            if not isinstance(target_head_sha, str) or not sha_re.fullmatch(target_head_sha):
                raise AuthorityError("Reviewer reservation requires a canonical target_head_sha")
        policy = assignment_policy(role)
        request = {
            "work_item_id": work_item_id,
            "target_principal_id": target_principal_id,
            "role": role,
            "spec_version": spec_version,
            "base_sha": base_sha,
            "worker_assignment_id": worker_assignment_id,
            "target_head_sha": target_head_sha,
            "prompt_template_version": policy["prompt_template_version"],
            "prompt_policy_digest": policy["prompt_policy_digest"],
            "context_policy_digest": policy["context_policy_digest"],
            "capability_profile_digest": policy["capability_profile_digest"],
        }
        request_digest = hashlib.sha256(json.dumps(
            request, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")).hexdigest()
        reservation_id = "war_" + str(uuid.uuid4())
        assignment_id = "wa_" + str(uuid.uuid4())
        session_link_id = "sl_" + str(uuid.uuid4())
        attempt_id = "att_" + str(uuid.uuid4())
        job_id = "cgj_" + str(uuid.uuid4())
        now = _utc_now()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._require_owner(conn, principal, work_item_id)
            replay = self._operation_begin(
                conn, principal, "work_item.assignment.reserve.v1", idempotency_key, request
            )
            if replay is not _NO_OPERATION_RECEIPT:
                conn.execute("COMMIT")
                return replay
            item = conn.execute(
                "SELECT workflow_version,status,current_spec_version,revision "
                "FROM work_items WHERE work_item_id=?",
                (work_item_id,),
            ).fetchone()
            if item is None or item["workflow_version"] != 1:
                raise InvalidTransition("Assignment reservation requires a v1 WorkItem")
            if item["status"] != "active":
                raise InvalidTransition("only active WorkItems can receive Assignments")
            if item["current_spec_version"] != spec_version:
                raise InvalidTransition("Assignment reservation targets a stale WorkItemSpec version")

            target = self._resolve_grant_target(principal, target_principal_id)
            if target.principal_id == principal.principal_id:
                raise AuthorityError("Owner cannot be assigned Worker or Reviewer role")
            grant = conn.execute(
                "SELECT grant_id FROM work_item_capability_grants "
                "WHERE work_item_id=? AND principal_id=? AND capability=? AND revoked_at IS NULL",
                (work_item_id, target.principal_id, role),
            ).fetchone()
            if grant is None:
                raise NotAuthorized()

            # Every hard dependency must have an Owner Acceptance for its current
            # revision/Spec before a new Worker or Reviewer identity is reserved.
            unresolved_dependencies = conn.execute(
                "SELECT d.depends_on_work_item_id FROM work_item_dependencies d "
                "JOIN work_items dep ON dep.work_item_id=d.depends_on_work_item_id "
                "LEFT JOIN work_item_acceptances a ON a.work_item_id=dep.work_item_id "
                "AND a.revision=dep.revision AND a.spec_version=dep.current_spec_version "
                "WHERE d.work_item_id=? AND d.spec_version=? AND a.acceptance_id IS NULL LIMIT 1",
                (work_item_id, spec_version),
            ).fetchone()
            if unresolved_dependencies:
                raise InvalidTransition("all hard dependencies must be accepted before Assignment reservation")

            if role == "worker":
                active = conn.execute(
                    "SELECT reservation_id,state FROM work_item_assignment_reservations "
                    "WHERE work_item_id=? AND role='worker' "
                    "AND state IN ('PREPARED','POST_STARTED','EVIDENCE_DURABLE','OUTCOME_UNKNOWN','PROVISIONED') LIMIT 1",
                    (work_item_id,),
                ).fetchone()
                active_assignment = conn.execute(
                    "SELECT assignment_id FROM work_item_assignments "
                    "WHERE work_item_id=? AND role='worker' AND status='active' LIMIT 1",
                    (work_item_id,),
                ).fetchone()
                if active or active_assignment:
                    raise InvalidTransition("WorkItem already has an active or unresolved Worker Assignment")
            else:
                worker = conn.execute(
                    "SELECT a.assignment_id,a.principal_id,a.spec_version,a.status "
                    "FROM work_item_assignments a "
                    "JOIN work_item_assignment_reservations r ON r.reservation_id=a.reservation_id "
                    "WHERE a.assignment_id=? AND a.work_item_id=? AND a.role='worker' "
                    "AND a.status='active' AND r.state='PROVISIONED'",
                    (worker_assignment_id, work_item_id),
                ).fetchone()
                if worker is None or worker["spec_version"] != spec_version:
                    raise InvalidTransition("Reviewer reservation requires the active Worker Assignment for this Spec")
                # Principal identity is not session identity: the same enabled
                # principal may hold both role grants. The T4 Landing transaction
                # must create a fresh Reviewer session_id; work_item_assignments
                # enforces session_id UNIQUE across all Assignments.
                verified_head = conn.execute(
                    "SELECT 1 FROM work_item_evidence WHERE assignment_id=? "
                    "AND evidence_type='worker_head' AND head_sha=? "
                    "AND verification_state='verified' LIMIT 1",
                    (worker_assignment_id, target_head_sha),
                ).fetchone()
                if verified_head is None:
                    raise InvalidTransition("Reviewer target_head_sha must match verified Worker head evidence")
                prior_reviewer = conn.execute(
                    "SELECT 1 FROM work_item_assignments WHERE work_item_id=? AND role='reviewer' "
                    "AND worker_assignment_id=? AND target_head_sha=? LIMIT 1",
                    (work_item_id, worker_assignment_id, target_head_sha),
                ).fetchone()
                pending_reviewer = conn.execute(
                    "SELECT 1 FROM work_item_assignment_reservations WHERE work_item_id=? AND role='reviewer' "
                    "AND worker_assignment_id=? AND target_head_sha=? "
                    "AND state IN ('PREPARED','POST_STARTED','EVIDENCE_DURABLE','OUTCOME_UNKNOWN','PROVISIONED') LIMIT 1",
                    (work_item_id, worker_assignment_id, target_head_sha),
                ).fetchone()
                if prior_reviewer or pending_reviewer:
                    raise InvalidTransition("this Worker Assignment head already has a Reviewer reservation or decision")

            generation_row = conn.execute(
                "SELECT COALESCE(MAX(generation),0)+1 AS next_generation "
                "FROM work_item_assignment_reservations WHERE work_item_id=? AND role=?",
                (work_item_id, role),
            ).fetchone()
            generation = generation_row["next_generation"]
            conn.execute(
                "INSERT INTO work_item_assignment_reservations("
                "reservation_id,assignment_id,work_item_id,tenant_id,principal_id,"
                "requested_by_principal_id,capability_grant_id,role,generation,"
                "spec_version,worker_assignment_id,base_sha,target_head_sha,session_link_id,attempt_id,"
                "job_id,idempotency_key,request_digest,prompt_template_version,prompt_policy_digest,"
                "context_policy_digest,capability_profile_digest,state,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'PREPARED',?,?)",
                (reservation_id, assignment_id, work_item_id, principal.tenant_id,
                 target.principal_id, principal.principal_id, grant["grant_id"], role,
                 generation, spec_version, worker_assignment_id,
                 base_sha, target_head_sha, session_link_id, attempt_id, job_id,
                 idempotency_key, request_digest, policy["prompt_template_version"],
                 policy["prompt_policy_digest"], policy["context_policy_digest"],
                 policy["capability_profile_digest"], now, now),
            )
            conn.execute(
                "INSERT INTO work_item_assignment_events("
                "event_id,assignment_id,reservation_id,work_item_id,event_type,from_state,to_state,"
                "actor_principal_id,reason,request_id,metadata_json,created_at) "
                "VALUES (?,NULL,?,?, 'reservation_prepared',NULL,'PREPARED',?,?,?,?,?)",
                ("waev_" + str(uuid.uuid4()), reservation_id, work_item_id,
                 principal.principal_id, "Owner reserved %s Assignment" % role,
                 request_id or idempotency_key,
                 json.dumps({"request_digest": request_digest, "spec_version": spec_version,
                             "target_principal_id": target.principal_id,
                             "requested_by_principal_id": principal.principal_id,
                             "capability_grant_id": grant["grant_id"],
                             "prompt_policy_digest": policy["prompt_policy_digest"],
                             "context_policy_digest": policy["context_policy_digest"],
                             "capability_profile_digest": policy["capability_profile_digest"]},
                            sort_keys=True, separators=(",", ":")), now),
            )
            self._audit(
                conn, principal, "work_item.assignment.reserve.v1",
                work_item_id=work_item_id, target_principal_id=target.principal_id,
                scope=role, request_id=request_id or idempotency_key,
            )
            result = {
                "reservation_id": reservation_id,
                "assignment_id": assignment_id,
                "attempt_id": attempt_id,
                "job_id": job_id,
                "session_link_id": session_link_id,
                "work_item_id": work_item_id,
                "tenant_id": principal.tenant_id,
                "principal_id": target.principal_id,
                "requested_by_principal_id": principal.principal_id,
                "capability_grant_id": grant["grant_id"],
                "role": role,
                "generation": generation,
                "spec_version": spec_version,
                "state": "PREPARED",
                "prompt_template_version": policy["prompt_template_version"],
                "prompt_policy_digest": policy["prompt_policy_digest"],
                "context_policy_digest": policy["context_policy_digest"],
                "capability_profile_digest": policy["capability_profile_digest"],
                "dispatch_ready": False,
                "created_at": now,
            }
            self._operation_complete(
                conn, principal, "work_item.assignment.reserve.v1", idempotency_key, result
            )
            conn.execute("COMMIT")
            return result
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def list_work_items_v1(
        self,
        principal: Principal,
        *,
        status: Optional[WorkItemStatus] = None,
        limit: int = DEFAULT_PAGE_SIZE,
        cursor: Optional[str] = None,
    ) -> Page:
        """List only v1 WorkItems owned by this principal; role reads use Assignment APIs."""
        limit = _validate_page_size(limit)
        if status is not None and status not in STATUSES:
            raise AuthorityError("unknown WorkItem status")
        decoded = _decode_cursor(cursor, "work_items_v1")
        conn = self._connect()
        try:
            sql = (
                "SELECT w.work_item_id,w.updated_at FROM work_items w "
                "JOIN work_item_owners o ON o.work_item_id=w.work_item_id "
                "WHERE w.workflow_version=1 AND o.tenant_id=? AND o.owner_principal_id=?"
            )
            params: List[Any] = [principal.tenant_id, principal.principal_id]
            if status is not None:
                sql += " AND w.status=?"
                params.append(status)
            if decoded is not None:
                sql += " AND (w.updated_at < ? OR (w.updated_at=? AND w.work_item_id>?))"
                params.extend([decoded["updated_at"], decoded["updated_at"], decoded["work_item_id"]])
            sql += " ORDER BY w.updated_at DESC,w.work_item_id ASC LIMIT ?"
            params.append(limit + 1)
            rows = conn.execute(sql, params).fetchall()
        finally:
            conn.close()
        has_more = len(rows) > limit
        visible = rows[:limit]
        items = [self.get_work_item_v1(principal, row["work_item_id"]) for row in visible]
        next_cursor = None
        if has_more and visible:
            last = visible[-1]
            next_cursor = _encode_cursor({
                "kind": "work_items_v1",
                "updated_at": last["updated_at"],
                "work_item_id": last["work_item_id"],
            })
        return Page(items, next_cursor)

    def get_work_item(self, principal: Principal, work_item_id: str) -> WorkItem:
        validate_work_item_id(work_item_id)
        conn = self._connect()
        try:
            self._require(conn, principal, work_item_id, "read")
            row = conn.execute(
                "SELECT work_item_id, status, created_at, updated_at, workflow_version "
                "FROM work_items WHERE work_item_id = ?",
                (work_item_id,),
            ).fetchone()
            if row is None or row["workflow_version"] != 0:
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
                "SELECT w.work_item_id, w.status, w.created_at, w.updated_at "
                "FROM work_items AS w "
                "JOIN work_item_owners AS o ON o.work_item_id = w.work_item_id "
                "WHERE w.workflow_version = 0 AND o.tenant_id = ? AND (o.owner_principal_id = ? OR EXISTS "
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

    def set_status(
        self,
        principal: Principal,
        work_item_id: str,
        status: WorkItemStatus,
        expected_updated_at: Optional[str] = None,
        request_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> WorkItem:
        validate_work_item_id(work_item_id)
        if status not in STATUSES:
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
                 "expected_updated_at": expected_updated_at},
            )
            if replay is not _NO_OPERATION_RECEIPT:
                conn.execute("COMMIT")
                return WorkItem(**replay)
            row = conn.execute(
                "SELECT status, updated_at, workflow_version FROM work_items WHERE work_item_id = ?",
                (work_item_id,),
            ).fetchone()
            if row is None or row["workflow_version"] != 0:
                raise NotAuthorized()
            if expected_updated_at is not None and row["updated_at"] != expected_updated_at:
                raise AuthorityError("work item has changed; refresh and retry")
            current = row["status"]
            if current != status:
                if self._has_in_flight_work_item_submit(conn, work_item_id, principal.tenant_id, principal.principal_id):
                    raise InvalidTransition(
                        "WorkItem status cannot change while a submit Job is unresolved"
                    )
                if current in TERMINAL_STATUSES:
                    raise InvalidTransition(
                        "terminal work item %s cannot transition to %s"
                        % (work_item_id, status)
                    )
                if status not in ALLOWED_TRANSITIONS[current]:
                    raise InvalidTransition(
                        "transition %s -> %s is not allowed" % (current, status)
                    )
                changed_at = _utc_now()
                conn.execute(
                    "UPDATE work_items SET status = ?, updated_at = ? "
                    "WHERE work_item_id = ?",
                    (status, changed_at, work_item_id),
                )
            self._audit(
                conn, principal, "work_item.update", work_item_id=work_item_id,
                request_id=request_id,
            )
            stored = conn.execute(
                "SELECT work_item_id, status, created_at, updated_at "
                "FROM work_items WHERE work_item_id = ?",
                (work_item_id,),
            ).fetchone()
            result = {
                "work_item_id": stored["work_item_id"],
                "status": stored["status"],
                "created_at": stored["created_at"],
                "updated_at": stored["updated_at"],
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
        schema_count = conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' "
            "AND name IN ('chatgpt_work_item_attempts', 'chatgpt_jobs')"
        ).fetchone()[0]
        if schema_count == 1:
            raise AuthorityError("ChatGPT submit queue schema is incomplete")
        if schema_count == 0:
            return False
        receipt_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='chatgpt_work_item_submit_receipts'"
        ).fetchone()
        if receipt_table is None:
            raise AuthorityError("ChatGPT submit queue schema is incomplete")
        required_job_columns = {
            "job_id", "tenant_id", "principal_id", "operation", "status", "outcome_unknown"
        }
        required_attempt_columns = {"job_id", "work_item_id", "operation"}
        required_receipt_columns = {
            "job_id", "attempt_id", "work_item_id", "tenant_id", "principal_id",
            "account", "conversation_id", "session_link_id", "state",
        }
        job_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(chatgpt_jobs)")
        }
        attempt_columns = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(chatgpt_work_item_attempts)")
        }
        receipt_columns = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(chatgpt_work_item_submit_receipts)")
        }
        if not required_job_columns.issubset(job_columns) or not required_attempt_columns.issubset(
            attempt_columns
        ) or not required_receipt_columns.issubset(receipt_columns):
            raise AuthorityError("ChatGPT submit queue schema is incomplete")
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
                return WorkItem(**replay)
            row = conn.execute(
                "SELECT status,workflow_version FROM work_items WHERE work_item_id = ?",
                (work_item_id,),
            ).fetchone()
            if row is None:
                raise NotAuthorized()
            if row["workflow_version"] == 1:
                raise InvalidTransition(
                    "v1 WorkItems require work_item.accept.v1 or work_item.cancel.v1"
                )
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
            if self._completion_event_publisher is not None:
                owner = conn.execute(
                    "SELECT tenant_id, owner_principal_id FROM work_item_owners WHERE work_item_id = ?",
                    (work_item_id,),
                ).fetchone()
                if owner is None:
                    raise AuthorityError("WorkItem owner is missing")
                event_id = "evt_" + uuid.uuid5(
                    uuid.NAMESPACE_URL, "chatgpt-session-ops:%s" % work_item_id
                ).hex
                source_conversations = [link["session_id"] for link in active_links]
                event_conversation = (
                    {"source_conversation_ids": source_conversations}
                    if source_conversations else {}
                )
                self._completion_event_publisher(
                    conn,
                    tenant_id=owner["tenant_id"],
                    principal_id=owner["owner_principal_id"],
                    job_id=work_item_id,
                    summary="Work item completed" if status == "completed" else "Work item cancelled",
                    event_id=event_id,
                    completed_at=changed_at,
                    status="succeeded" if status == "completed" else "failed",
                    **event_conversation,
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
                "SELECT work_item_id, status, created_at, updated_at FROM work_items WHERE work_item_id = ?",
                (work_item_id,),
            ).fetchone()
            result = {
                "work_item_id": stored["work_item_id"], "status": stored["status"],
                "created_at": stored["created_at"], "updated_at": stored["updated_at"],
            }
            self._operation_complete(conn, principal, tool_name, operation_id, result)
            conn.execute("COMMIT")
            return _row_to_work_item(stored)
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    # -- V1 capability delegation ------------------------------------------

    def grant_work_item_capability_v1(
        self, principal: Principal, work_item_id: str, target_principal_id: str,
        capability: str, reason: str, idempotency_key: str,
        request_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        validate_work_item_id(work_item_id)
        _validate_idempotency_uuid4(idempotency_key)
        allowed = {"read_context", "worker", "reviewer", "coordinator", "assign", "accept", "cancel", "review"}
        if capability not in allowed:
            raise AuthorityError("unsupported WorkItem capability")
        _validate_principal_id(target_principal_id, "target_principal_id")
        reason = _spec_text(reason, "reason", max_chars=1000)
        args = {
            "work_item_id": work_item_id, "target_principal_id": target_principal_id,
            "capability": capability, "reason": reason,
        }
        grant_id = "wcap_" + str(uuid.uuid4())
        now = _utc_now()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._require_owner(conn, principal, work_item_id)
            item = conn.execute(
                "SELECT workflow_version FROM work_items WHERE work_item_id=?",
                (work_item_id,),
            ).fetchone()
            if item is None or item["workflow_version"] != 1:
                raise InvalidTransition("v1 capability delegation requires a v1 WorkItem")
            replay = self._operation_begin(
                conn, principal, "work_item.capability.grant.v1", idempotency_key, args
            )
            if replay is not _NO_OPERATION_RECEIPT:
                conn.execute("COMMIT")
                return replay
            # Resolve only after idempotency replay: a previously committed
            # grant remains replayable even if its target is later disabled.
            # New grants re-check enabled/same-tenant membership before insert.
            target = self._resolve_grant_target(principal, target_principal_id)
            if target.principal_id == principal.principal_id and capability in ("worker", "reviewer"):
                raise AuthorityError("Owner cannot be assigned Worker or Reviewer role")
            existing = conn.execute(
                "SELECT grant_id FROM work_item_capability_grants "
                "WHERE work_item_id=? AND principal_id=? AND capability=? AND revoked_at IS NULL",
                (work_item_id, target.principal_id, capability),
            ).fetchone()
            if existing:
                raise AuthorityError("an active grant for this capability already exists")
            conn.execute(
                "INSERT INTO work_item_capability_grants("
                "grant_id,work_item_id,principal_id,capability,granted_by_principal_id,created_at) "
                "VALUES (?,?,?,?,?,?)",
                (grant_id, work_item_id, target.principal_id, capability, principal.principal_id, now),
            )
            conn.execute(
                "INSERT INTO work_item_capability_events("
                "event_id,grant_id,work_item_id,principal_id,capability,event_type,"
                "actor_principal_id,reason,request_id,created_at) "
                "VALUES (?,?,?,?,?,'granted',?,?,?,?)",
                ("wcev_" + str(uuid.uuid4()), grant_id, work_item_id,
                 target.principal_id, capability, principal.principal_id, reason,
                 request_id or idempotency_key, now),
            )
            self._audit(conn, principal, "work_item.capability.grant.v1", work_item_id=work_item_id,
                        request_id=request_id or idempotency_key)
            result = {"grant_id": grant_id, "work_item_id": work_item_id,
                      "principal_id": target.principal_id, "capability": capability,
                      "status": "active", "created_at": now}
            self._operation_complete(conn, principal, "work_item.capability.grant.v1", idempotency_key, result)
            conn.execute("COMMIT")
            return result
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def revoke_work_item_capability_v1(
        self, principal: Principal, work_item_id: str, grant_id: str,
        reason: str, idempotency_key: str, request_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        validate_work_item_id(work_item_id)
        _validate_idempotency_uuid4(idempotency_key)
        reason = _spec_text(reason, "reason", max_chars=1000)
        args = {"work_item_id": work_item_id, "grant_id": grant_id, "reason": reason}
        now = _utc_now()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._require_owner(conn, principal, work_item_id)
            item = conn.execute(
                "SELECT workflow_version FROM work_items WHERE work_item_id=?",
                (work_item_id,),
            ).fetchone()
            if item is None or item["workflow_version"] != 1:
                raise InvalidTransition("v1 capability delegation requires a v1 WorkItem")
            replay = self._operation_begin(
                conn, principal, "work_item.capability.revoke.v1", idempotency_key, args
            )
            if replay is not _NO_OPERATION_RECEIPT:
                conn.execute("COMMIT")
                return replay
            grant = conn.execute(
                "SELECT * FROM work_item_capability_grants WHERE grant_id=? AND work_item_id=?",
                (grant_id, work_item_id),
            ).fetchone()
            if grant is None or grant["revoked_at"] is not None:
                raise NotAuthorized()
            if grant["capability"] in ("worker", "reviewer"):
                ambiguous = conn.execute(
                    "SELECT 1 FROM work_item_assignment_reservations "
                    "WHERE work_item_id=? AND principal_id=? AND role=? "
                    "AND state IN ('POST_STARTED','EVIDENCE_DURABLE','OUTCOME_UNKNOWN') LIMIT 1",
                    (work_item_id, grant["principal_id"], grant["capability"]),
                ).fetchone()
                if ambiguous:
                    raise InvalidTransition("reconcile the in-flight provisioning Attempt before revoking capability")
                submit_receipts = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chatgpt_work_item_submit_receipts'"
                ).fetchone()
                if submit_receipts is not None:
                    in_flight_submit = conn.execute(
                        "SELECT 1 FROM chatgpt_work_item_attempts a "
                        "JOIN chatgpt_work_item_submit_receipts r ON r.attempt_id=a.attempt_id "
                        "WHERE a.work_item_id=? AND a.principal_id=? "
                        "AND r.state IN ('POST_STARTED','EVIDENCE_DURABLE','OUTCOME_UNKNOWN') LIMIT 1",
                        (work_item_id, grant["principal_id"]),
                    ).fetchone()
                    if in_flight_submit:
                        raise InvalidTransition("reconcile the in-flight Worker/Reviewer submit Attempt before revoking capability")
                reservations = conn.execute(
                    "SELECT reservation_id,job_id FROM work_item_assignment_reservations "
                    "WHERE work_item_id=? AND principal_id=? AND role=? AND state='PREPARED'",
                    (work_item_id, grant["principal_id"], grant["capability"]),
                ).fetchall()
                jobs_table = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chatgpt_jobs'"
                ).fetchone()
                for reservation in reservations:
                    conn.execute(
                        "UPDATE work_item_assignment_reservations SET state='REVOKED',updated_at=? WHERE reservation_id=?",
                        (now, reservation["reservation_id"]),
                    )
                    if jobs_table is not None:
                        conn.execute(
                            "UPDATE chatgpt_jobs SET status='failed',error_json=?,completed_at=? "
                            "WHERE job_id=? AND status='queued'",
                            (json.dumps({"code": "ASSIGNMENT_REVOKED", "retryable": False}), now, reservation["job_id"]),
                        )
                    conn.execute(
                        "INSERT INTO work_item_assignment_events("
                        "event_id,reservation_id,work_item_id,event_type,from_state,to_state,"
                        "actor_principal_id,reason,request_id,metadata_json,created_at) "
                        "VALUES (?,?,?,'reservation_revoked','PREPARED','REVOKED',?,?,?,?,?)",
                        ("waev_" + str(uuid.uuid4()), reservation["reservation_id"], work_item_id,
                         principal.principal_id, reason, request_id or idempotency_key,
                         "{}", now),
                    )
                assignments = conn.execute(
                    "SELECT assignment_id,session_link_id FROM work_item_assignments "
                    "WHERE work_item_id=? AND principal_id=? AND role=? AND status='active'",
                    (work_item_id, grant["principal_id"], grant["capability"]),
                ).fetchall()
                for assignment in assignments:
                    revoke_ids = [(assignment["assignment_id"], assignment["session_link_id"])]
                    if grant["capability"] == "worker":
                        reviewers = conn.execute(
                            "SELECT assignment_id,session_link_id FROM work_item_assignments "
                            "WHERE worker_assignment_id=? AND role='reviewer' AND status='active'",
                            (assignment["assignment_id"],),
                        ).fetchall()
                        revoke_ids.extend((item["assignment_id"], item["session_link_id"]) for item in reviewers)
                    for revoke_id, link_id in revoke_ids:
                        conn.execute(
                            "UPDATE work_item_assignments SET status='revoked',ended_at=? WHERE assignment_id=?",
                            (now, revoke_id),
                        )
                        conn.execute(
                            "UPDATE session_links SET unlinked_at=? WHERE link_id=? AND unlinked_at IS NULL",
                            (now, link_id),
                        )
                        conn.execute(
                            "INSERT INTO work_item_assignment_events("
                            "event_id,assignment_id,work_item_id,event_type,from_state,to_state,"
                            "actor_principal_id,reason,request_id,metadata_json,created_at) "
                            "VALUES (?,?,?,'revoked','active','revoked',?,?,?,?,?)",
                            ("waev_" + str(uuid.uuid4()), revoke_id, work_item_id,
                             principal.principal_id, reason, request_id or idempotency_key,
                             "{}", now),
                        )
            conn.execute(
                "UPDATE work_item_capability_grants SET revoked_at=?,revoked_by_principal_id=?,revoke_reason=? WHERE grant_id=?",
                (now, principal.principal_id, reason, grant_id),
            )
            conn.execute(
                "INSERT INTO work_item_capability_events("
                "event_id,grant_id,work_item_id,principal_id,capability,event_type,"
                "actor_principal_id,reason,request_id,created_at) "
                "VALUES (?,?,?,?,?,'revoked',?,?,?,?)",
                ("wcev_" + str(uuid.uuid4()), grant_id, work_item_id,
                 grant["principal_id"], grant["capability"], principal.principal_id,
                 reason, request_id or idempotency_key, now),
            )
            self._audit(conn, principal, "work_item.capability.revoke.v1", work_item_id=work_item_id,
                        request_id=request_id or idempotency_key)
            result = {"grant_id": grant_id, "work_item_id": work_item_id,
                      "principal_id": grant["principal_id"], "capability": grant["capability"],
                      "status": "revoked", "revoked_at": now}
            self._operation_complete(conn, principal, "work_item.capability.revoke.v1", idempotency_key, result)
            conn.execute("COMMIT")
            return result
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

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
            item_version = conn.execute(
                "SELECT workflow_version FROM work_items WHERE work_item_id=?",
                (work_item_id,),
            ).fetchone()
            if item_version is None or item_version["workflow_version"] != 0:
                raise InvalidTransition("v0.1 grant tools cannot change v1 WorkItem capabilities")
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
            item_version = conn.execute(
                "SELECT workflow_version FROM work_items WHERE work_item_id=?",
                (work_item_id,),
            ).fetchone()
            if item_version is None or item_version["workflow_version"] != 0:
                raise InvalidTransition("v0.1 grant tools cannot change v1 WorkItem capabilities")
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


    def finalize_work_item_submit(self, principal: Principal, job_id: str, attempt_id: str) -> Dict[str, Any]:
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
    ) -> str:
        """Record landing evidence bound to one WorkItem send attempt.

        This is an internal trusted-sender hook, not an MCP operation.
        The caller must be the real send pipeline after verifying the actual
        conversation identity, complete reply, and archived reply file.
        """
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

        proposed_event_id = "le_" + str(uuid.uuid4())
        created_at = _utc_now()

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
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
                    rejection_reason
                )
                VALUES (?, ?, ?, ?, ?, NULL, ?, ?, NULL, NULL, NULL)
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
                ),
            )
            receipt = conn.execute(
                "SELECT event_id, session_id, work_item_id, attempt_id, "
                "match, evidence_complete FROM authority_landing_events "
                "WHERE work_item_id = ? AND attempt_id = ?",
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
    ) -> SessionLink:
        """Consume only evidence bound to this exact WorkItem attempt.

        Caller-supplied evidence remains unsupported. A confirmed event is
        consumed atomically with link creation and audit insertion.

        A same-session active-link conflict is a deterministic rejection.
        Its REJECTED terminal state is written only after the link transaction
        has rolled back, using a separate connection and transaction.
        """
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

        operation_id = idempotency_key if idempotency_key is not None else request_id

        def reject_after_rollback(event_id: str, reason: str) -> None:
            """Persist a deterministic rejection in its own transaction.

            Failure to persist the rejection is deliberately propagated.
            The caller must not report REJECTED unless this transaction commits.
            """
            rejected_at = _utc_now()
            reject_conn = self._connect()
            try:
                reject_conn.execute("BEGIN IMMEDIATE")
                changed = reject_conn.execute(
                    """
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
                    """,
                    (
                        rejected_at,
                        reason,
                        event_id,
                        session_id,
                        work_item_id,
                        attempt_id,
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

            # Generic WorkItem write grants do not authorize Session identity
            # creation. Until Assignment-scoped capabilities are available,
            # only the WorkItem Owner may consume trusted landing evidence.
            self._require_owner(conn, principal, work_item_id)
            replay = self._operation_begin(
                conn, principal, "session.link", operation_id,
                {
                    "session_id": session_id,
                    "work_item_id": work_item_id,
                    "attempt_id": attempt_id,
                },
            )
            if replay is not _NO_OPERATION_RECEIPT:
                conn.execute("COMMIT")
                return SessionLink(**replay)

            item = conn.execute(
                "SELECT status,workflow_version FROM work_items WHERE work_item_id = ?",
                (work_item_id,),
            ).fetchone()
            if item is None:
                raise NotAuthorized()
            if item["workflow_version"] == 1:
                raise InvalidTransition("v1 SessionLinks are created only by verified Assignment provisioning")
            if item["status"] in TERMINAL_STATUSES:
                raise InvalidTransition(
                    "terminal WorkItem cannot receive a Session link"
                )

            landing = conn.execute(
                """
                SELECT event_id
                FROM authority_landing_events
                WHERE session_id = ?
                  AND work_item_id = ?
                  AND attempt_id = ?
                  AND match = 'confirmed'
                  AND evidence_complete = 1
                  AND consumed_at IS NULL
                  AND rejected_at IS NULL
                ORDER BY created_at DESC, event_id DESC
                LIMIT 1
                """,
                (session_id, work_item_id, attempt_id),
            ).fetchone()

            if landing is None:
                raise QuarantineNotCleared(
                    "a confirmed, complete, unused landing record for this "
                    "WorkItem attempt is required"
                )

            selected_event_id = landing["event_id"]

            # Check the deterministic conflict before consuming the evidence.
            # The unique index remains the race-safe final enforcement.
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
                """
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
                """,
                (
                    now,
                    link_id,
                    selected_event_id,
                    session_id,
                    work_item_id,
                    attempt_id,
                ),
            ).rowcount
            if consumed != 1:
                raise QuarantineNotCleared(
                    "landing evidence was consumed or changed concurrently"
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
                "SELECT s.link_id, s.session_id, s.work_item_id, s.linked_at, s.unlinked_at, w.workflow_version "
                "FROM session_links s JOIN work_items w ON w.work_item_id=s.work_item_id "
                "WHERE s.session_id = ? AND s.unlinked_at IS NULL",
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
            if row["workflow_version"] == 1:
                raise InvalidTransition("v0.1 unlink cannot mutate a v1 Assignment SessionLink")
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
                raise AuthorityError("specify either limit or page_size, not both")
            limit = page_size
        limit = _validate_page_size(limit)
        decoded = _decode_cursor(cursor, "sessions")
        conn = self._connect()
        try:
            conn.execute("BEGIN")
            # Session/link identifiers are not ordinary WorkItem metadata.
            # Generic read grants must not enumerate execution identities.
            # The v2 Assignment-scoped read path is not implemented yet.
            self._require_owner(conn, principal, work_item_id)
            item_version = conn.execute(
                "SELECT workflow_version FROM work_items WHERE work_item_id=?",
                (work_item_id,),
            ).fetchone()
            if item_version is None or item_version["workflow_version"] != 0:
                raise NotAuthorized()
            sql = (
                "SELECT s.link_id, s.session_id, s.work_item_id, "
                "s.linked_at, s.unlinked_at "
                "FROM session_links AS s "
                "JOIN work_items AS w ON w.work_item_id = s.work_item_id "
                "WHERE s.work_item_id = ?"
            )
            params: List[Any] = [work_item_id]
            if not include_unlinked:
                sql += " AND s.unlinked_at IS NULL "
                sql += "AND w.status NOT IN ('completed', 'cancelled')"
            if decoded is not None:
                sql += (
                    " AND (s.linked_at > ? "
                    "OR (s.linked_at = ? AND s.link_id > ?))"
                )
                params.extend(
                    [decoded["linked_at"], decoded["linked_at"], decoded["link_id"]]
                )
            sql += " ORDER BY s.linked_at ASC, s.link_id ASC LIMIT ?"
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
        return Page((_row_to_session_link(row) for row in visible), next_cursor)

    def get_active_link(
        self, principal: Principal, session_id: str
    ) -> Optional[SessionLink]:
        """Return a visible active link; missing and invisible both return None."""
        validate_conversation_id(session_id)
        conn = self._connect()
        try:
            conn.execute("BEGIN")
            row = conn.execute(
                "SELECT s.link_id, s.session_id, s.work_item_id, "
                "s.linked_at, s.unlinked_at "
                "FROM session_links AS s "
                "JOIN work_items AS w ON w.work_item_id = s.work_item_id "
                "WHERE s.session_id = ? AND s.unlinked_at IS NULL "
                "AND w.workflow_version=0 "
                "AND w.status NOT IN ('completed', 'cancelled')",
                (session_id,),
            ).fetchone()
            if row is None:
                conn.execute("COMMIT")
                return None
            try:
                self._require_owner(conn, principal, row["work_item_id"])
            except NotAuthorized:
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
