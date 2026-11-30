"""Deterministic terminal predicates, merge authorization, and execution reconciliation.

AI/agent self-reported completion is deliberately excluded from TerminalEvidence.
It is not an observable evidence field accepted by evaluate(), and therefore
cannot be used to forge a terminal outcome.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass, replace
from typing import Callable


ACTIONS = frozenset(
    {
        "work_item.create",
        "work_item.update",
        "work_item.cancel",
        "session.link",
        "session.unlink",
        "execution.start",
        "execution.wait",
        "execution.reconcile",
        "review.request",
        "merge.request",
        "abandon.request",
    }
)

MERGE_REQUEST_ACTION = "merge.requested"


def assert_no_merge_action() -> None:
    """Ensure merge is not exposed as a direct work-item action."""
    if "merge" in ACTIONS:
        raise AssertionError("merge must not be a direct action")


ACTION_ENUM_PROOF = assert_no_merge_action()


class InvalidMergeGateTransition(ValueError):
    """Raised when a merge-gate record attempts an illegal transition."""


class AmbiguousTerminalCommand(ValueError):
    """Raised when more than one terminal command is present."""


ALLOWED_GATE_TRANSITIONS: dict[str, frozenset[str]] = {
    "requested": frozenset({"authorized", "rejected"}),
    "authorized": frozenset(),
    "rejected": frozenset(),
}


@dataclass(frozen=True)
class MergeGateRecord:
    pr_key: str
    state: str
    head_sha: str
    requested_at: int
    decided_at: int | None = None
    authority: str | None = None
    reason_code: str | None = None

    def transition(
        self,
        new_state: str,
        *,
        decided_at: int,
        authority: str,
        reason_code: str | None = None,
    ) -> "MergeGateRecord":
        allowed = ALLOWED_GATE_TRANSITIONS.get(self.state)
        if allowed is None or new_state not in allowed:
            raise InvalidMergeGateTransition(
                f"invalid merge-gate transition: {self.state!r} -> {new_state!r}"
            )
        if new_state == "authorized" and authority != "merge-gate":
            raise InvalidMergeGateTransition(
                "only merge-gate authority may authorize a merge"
            )
        return replace(
            self,
            state=new_state,
            decided_at=decided_at,
            authority=authority,
            reason_code=reason_code,
        )


@dataclass(frozen=True)
class MergeAuthorization:
    repository_full_name: str
    issue_number: int
    pr_number: int
    head_sha: str
    authorized_at: int
    authority: str = "merge-gate"

    def __post_init__(self) -> None:
        if self.authority != "merge-gate":
            raise ValueError("MergeAuthorization authority must be 'merge-gate'")
        if not self.repository_full_name or "/" not in self.repository_full_name:
            raise ValueError("repository_full_name must be owner/repository")
        if isinstance(self.issue_number, bool) or self.issue_number <= 0:
            raise ValueError("issue_number must be a positive integer")
        if isinstance(self.pr_number, bool) or self.pr_number <= 0:
            raise ValueError("pr_number must be a positive integer")
        if not self.head_sha:
            raise ValueError("head_sha must not be empty")


def authorize_merge(
    record: MergeGateRecord,
    *,
    repository_full_name: str,
    issue_number: int,
    pr_number: int,
    head_sha: str,
    authorized_at: int,
) -> tuple[MergeGateRecord, MergeAuthorization]:
    """Create the sole supported merge authorization decision."""
    authorization = MergeAuthorization(
        repository_full_name=repository_full_name,
        issue_number=issue_number,
        pr_number=pr_number,
        head_sha=head_sha,
        authorized_at=authorized_at,
        authority="merge-gate",
    )
    updated = record.transition(
        "authorized",
        decided_at=authorized_at,
        authority="merge-gate",
    )
    return updated, authorization


def reject_merge(
    record: MergeGateRecord,
    *,
    decided_at: int,
    reason_code: str,
) -> MergeGateRecord:
    """Create the sole supported merge rejection decision."""
    if not reason_code:
        raise ValueError("reason_code must not be empty")
    return record.transition(
        "rejected",
        decided_at=decided_at,
        authority="merge-gate",
        reason_code=reason_code,
    )


@dataclass(frozen=True)
class EscalationCommand:
    reason_code: str
    issued_by: str

    def __post_init__(self) -> None:
        if not self.reason_code:
            raise ValueError("reason_code must not be empty")
        if self.issued_by not in {"owner", "deterministic-escalator"}:
            raise ValueError(
                "issued_by must be 'owner' or 'deterministic-escalator'"
            )


@dataclass(frozen=True)
class AbandonCommand:
    actor: str
    abandoned_at: int
    reason: str

    def __post_init__(self) -> None:
        if not self.actor:
            raise ValueError("actor must not be empty")
        if not self.reason:
            raise ValueError("reason must not be empty")


@dataclass(frozen=True)
class TerminalEvidence:
    """Observable evidence snapshot consumed by the terminal predicate.

    AI/agent self-reported completion is deliberately excluded. Such a field
    is not part of this input type or evaluate()'s signature and cannot
    independently authorize or fabricate a terminal outcome.
    """

    work_item_id: str
    github_issue_ref: object | None
    pr_number: int | None
    pr_state: str | None
    pr_merged: bool
    pr_merge_commit_sha: str | None
    pr_head_sha: str | None
    ci_conclusion: str
    review_decision: str
    gate: MergeGateRecord | None
    issue_state: str
    abandon_command: AbandonCommand | None
    escalation_command: EscalationCommand | None = None


@dataclass(frozen=True)
class TerminalOutcome:
    terminal: str | None
    writer: str | None
    reason: str


def evaluate(evidence: TerminalEvidence) -> TerminalOutcome:
    """Evaluate observable evidence only; never trust agent self-reports."""
    commands = int(evidence.abandon_command is not None) + int(
        evidence.escalation_command is not None
    )
    if commands > 1:
        raise AmbiguousTerminalCommand(
            "multiple terminal commands are present"
        )

    if evidence.abandon_command is not None:
        return TerminalOutcome(
            terminal="ABANDONED",
            writer="abandonment-service.record_abandoned",
            reason="explicit_abandon_command",
        )

    if evidence.escalation_command is not None:
        return TerminalOutcome(
            terminal="ESCALATED",
            writer="deterministic-escalator.record_escalated",
            reason=evidence.escalation_command.reason_code,
        )

    gate_authorized = (
        evidence.gate is not None and evidence.gate.state == "authorized"
    )
    if (
        gate_authorized
        and evidence.pr_merged is True
        and bool(evidence.pr_merge_commit_sha)
        and evidence.gate is not None
        and evidence.gate.head_sha == evidence.pr_head_sha
        and evidence.issue_state == "closed"
    ):
        return TerminalOutcome(
            terminal="MERGED",
            writer="merge-gate.record_terminal_merged",
            reason="authorized_merge_confirmed",
        )

    if evidence.ci_conclusion == "success":
        return TerminalOutcome(
            terminal=None,
            writer=None,
            reason="ci_pass_is_not_authorization",
        )

    if evidence.review_decision == "APPROVED":
        return TerminalOutcome(
            terminal=None,
            writer=None,
            reason="approval_is_not_authorization",
        )

    if evidence.pr_state == "closed" and evidence.pr_merged is False:
        return TerminalOutcome(
            terminal=None,
            writer=None,
            reason="pr_closed_without_merge",
        )

    if gate_authorized:
        return TerminalOutcome(
            terminal=None,
            writer=None,
            reason="authorized_merge_not_confirmed",
        )

    return TerminalOutcome(
        terminal=None,
        writer=None,
        reason="no_terminal_authority",
    )


TERMINAL_DDL = """
CREATE TABLE IF NOT EXISTS execution_attempts (
    attempt_id TEXT PRIMARY KEY,
    work_item_id TEXT NOT NULL,
    operation TEXT NOT NULL,
    state TEXT NOT NULL CHECK (
        state IN ('pending', 'in_flight', 'unknown', 'completed', 'failed')
    ),
    lease_owner TEXT,
    lease_expires_at INTEGER,
    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    unknown_since INTEGER,
    deadline_at INTEGER,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    resolution TEXT,
    CHECK (state <> 'unknown' OR deadline_at IS NOT NULL)
);

CREATE INDEX IF NOT EXISTS ix_execution_attempts_state_deadline
    ON execution_attempts(state, deadline_at);

CREATE INDEX IF NOT EXISTS ix_execution_attempts_work_item
    ON execution_attempts(work_item_id);

CREATE TABLE IF NOT EXISTS merge_gate_records (
    gate_id TEXT PRIMARY KEY,
    pr_key TEXT NOT NULL UNIQUE,
    state TEXT NOT NULL CHECK (
        state IN ('requested', 'authorized', 'rejected')
    ),
    head_sha TEXT NOT NULL,
    requested_at INTEGER NOT NULL,
    decided_at INTEGER,
    authority TEXT,
    reason_code TEXT
);

CREATE TABLE IF NOT EXISTS terminal_outcomes (
    work_item_id TEXT PRIMARY KEY,
    terminal TEXT NOT NULL CHECK (
        terminal IN ('MERGED', 'ESCALATED', 'ABANDONED')
    ),
    writer TEXT NOT NULL,
    evidence_digest TEXT NOT NULL,
    recorded_at INTEGER NOT NULL
);

CREATE TRIGGER IF NOT EXISTS terminal_outcomes_no_update
BEFORE UPDATE ON terminal_outcomes
BEGIN
    SELECT RAISE(ABORT, 'terminal outcomes are immutable');
END;

CREATE TRIGGER IF NOT EXISTS terminal_outcomes_no_delete
BEFORE DELETE ON terminal_outcomes
BEGIN
    SELECT RAISE(ABORT, 'terminal outcomes are immutable');
END;

CREATE TABLE IF NOT EXISTS execution_reconcile_audit (
    audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
    attempt_id TEXT NOT NULL,
    from_state TEXT NOT NULL,
    to_state TEXT NOT NULL,
    owner TEXT,
    resolution TEXT,
    recorded_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS ix_execution_reconcile_audit_attempt
    ON execution_reconcile_audit(attempt_id, audit_id);

CREATE TRIGGER IF NOT EXISTS execution_reconcile_audit_no_update
BEFORE UPDATE ON execution_reconcile_audit
BEGIN
    SELECT RAISE(ABORT, 'execution reconcile audit is append-only');
END;

CREATE TRIGGER IF NOT EXISTS execution_reconcile_audit_no_delete
BEFORE DELETE ON execution_reconcile_audit
BEGIN
    SELECT RAISE(ABORT, 'execution reconcile audit is append-only');
END;
"""


def initialize_terminal_schema(conn: sqlite3.Connection) -> None:
    """Create terminal and reconciliation tables and indexes idempotently."""
    conn.executescript(TERMINAL_DDL)


class ExecutionUnknownReconciler:
    def __init__(
        self,
        conn_factory: Callable[[], sqlite3.Connection],
        *,
        lease_seconds: int = 60,
        max_unknown_seconds: int = 240,
    ) -> None:
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive")
        if max_unknown_seconds <= 0:
            raise ValueError("max_unknown_seconds must be positive")
        self._conn_factory = conn_factory
        self._lease_seconds = lease_seconds
        # chatgpt.job.wait has a 240-second single-hop upper bound. Reconciliation
        # may run across multiple hops, but deadline_at is fixed by mark_unknown
        # and is never extended by acquiring another lease.
        self._max_unknown_seconds = max_unknown_seconds

    def mark_unknown(self, attempt_id: str, *, now: int) -> bool:
        """Move an in-flight attempt to unknown and establish its fixed deadline."""
        conn = self._conn_factory()
        try:
            with conn:
                row = conn.execute(
                    """
                    SELECT state
                    FROM execution_attempts
                    WHERE attempt_id = ?
                    """,
                    (attempt_id,),
                ).fetchone()
                if row is None or row[0] != "in_flight":
                    return False

                deadline_at = now + self._max_unknown_seconds
                cursor = conn.execute(
                    """
                    UPDATE execution_attempts
                    SET state = 'unknown',
                        unknown_since = ?,
                        deadline_at = ?,
                        lease_owner = NULL,
                        lease_expires_at = NULL,
                        updated_at = ?
                    WHERE attempt_id = ?
                      AND state = 'in_flight'
                    """,
                    (now, deadline_at, now, attempt_id),
                )
                if cursor.rowcount != 1:
                    return False

                conn.execute(
                    """
                    INSERT INTO execution_reconcile_audit (
                        attempt_id, from_state, to_state, owner,
                        resolution, recorded_at
                    ) VALUES (?, 'in_flight', 'unknown', NULL, NULL, ?)
                    """,
                    (attempt_id, now),
                )
                return True
        finally:
            conn.close()

    def reconcile(
        self,
        attempt_id: str,
        *,
        observed: str | None,
        owner: str,
        now: int,
    ) -> str:
        """Reconcile one unknown attempt under a conditional, expiring lease."""
        if observed not in {None, "completed", "failed"}:
            raise ValueError("observed must be None, 'completed', or 'failed'")
        if not owner:
            raise ValueError("owner must not be empty")

        conn = self._conn_factory()
        try:
            with conn:
                row = conn.execute(
                    """
                    SELECT state
                    FROM execution_attempts
                    WHERE attempt_id = ?
                    """,
                    (attempt_id,),
                ).fetchone()
                if row is None:
                    raise KeyError(f"unknown execution attempt: {attempt_id}")

                current_state = row[0]
                if current_state in {"completed", "failed"}:
                    return current_state
                if current_state != "unknown":
                    return current_state

                # Conditional single-statement lease acquisition. A lease
                # contender succeeds only when rowcount is exactly one.
                lease_cursor = conn.execute(
                    """
                    UPDATE execution_attempts
                    SET lease_owner = ?,
                        lease_expires_at = ?,
                        attempt_count = attempt_count + 1,
                        updated_at = ?
                    WHERE attempt_id = ?
                      AND state = 'unknown'
                      AND (
                          lease_owner IS NULL
                          OR lease_expires_at <= ?
                      )
                    """,
                    (
                        owner,
                        now + self._lease_seconds,
                        now,
                        attempt_id,
                        now,
                    ),
                )
                if lease_cursor.rowcount != 1:
                    latest = conn.execute(
                        """
                        SELECT state
                        FROM execution_attempts
                        WHERE attempt_id = ?
                        """,
                        (attempt_id,),
                    ).fetchone()
                    if latest is None:
                        raise KeyError(
                            f"unknown execution attempt: {attempt_id}"
                        )
                    return latest[0]

                row = conn.execute(
                    """
                    SELECT state, deadline_at
                    FROM execution_attempts
                    WHERE attempt_id = ?
                    """,
                    (attempt_id,),
                ).fetchone()
                if row is None:
                    raise KeyError(f"unknown execution attempt: {attempt_id}")

                current_state, deadline_at = row
                if current_state in {"completed", "failed"}:
                    return current_state
                if current_state != "unknown":
                    return current_state

                resolution: str | None = None
                target_state: str | None = None

                if observed == "completed":
                    target_state = "completed"
                    resolution = "observed_completed"
                elif observed == "failed":
                    target_state = "failed"
                    resolution = "observed_failed"
                elif deadline_at is not None and now >= deadline_at:
                    target_state = "failed"
                    resolution = "unobservable_deadline_exceeded"

                if target_state is None:
                    return "unknown"

                update_cursor = conn.execute(
                    """
                    UPDATE execution_attempts
                    SET state = ?,
                        resolution = ?,
                        lease_owner = NULL,
                        lease_expires_at = NULL,
                        updated_at = ?
                    WHERE attempt_id = ?
                      AND state = 'unknown'
                      AND lease_owner = ?
                    """,
                    (
                        target_state,
                        resolution,
                        now,
                        attempt_id,
                        owner,
                    ),
                )
                if update_cursor.rowcount != 1:
                    latest = conn.execute(
                        """
                        SELECT state
                        FROM execution_attempts
                        WHERE attempt_id = ?
                        """,
                        (attempt_id,),
                    ).fetchone()
                    return latest[0] if latest is not None else "failed"

                conn.execute(
                    """
                    INSERT INTO execution_reconcile_audit (
                        attempt_id, from_state, to_state, owner,
                        resolution, recorded_at
                    ) VALUES (?, 'unknown', ?, ?, ?, ?)
                    """,
                    (attempt_id, target_state, owner, resolution, now),
                )
                return target_state
        finally:
            conn.close()


def terminal_evidence_digest(evidence: TerminalEvidence) -> str:
    """Return a stable digest for the observable evidence snapshot."""
    gate = evidence.gate
    abandon = evidence.abandon_command
    escalation = evidence.escalation_command
    issue_ref = evidence.github_issue_ref

    if issue_ref is None:
        issue_ref_value = None
    elif hasattr(issue_ref, "repository_full_name") and hasattr(
        issue_ref, "issue_number"
    ):
        issue_ref_value = {
            "repository_full_name": getattr(
                issue_ref, "repository_full_name"
            ),
            "issue_number": getattr(issue_ref, "issue_number"),
            "issue_url": getattr(issue_ref, "issue_url", None),
        }
    else:
        issue_ref_value = str(issue_ref)

    payload = {
        "work_item_id": evidence.work_item_id,
        "github_issue_ref": issue_ref_value,
        "pr_number": evidence.pr_number,
        "pr_state": evidence.pr_state,
        "pr_merged": evidence.pr_merged,
        "pr_merge_commit_sha": evidence.pr_merge_commit_sha,
        "pr_head_sha": evidence.pr_head_sha,
        "ci_conclusion": evidence.ci_conclusion,
        "review_decision": evidence.review_decision,
        "gate": (
            {
                "pr_key": gate.pr_key,
                "state": gate.state,
                "head_sha": gate.head_sha,
                "requested_at": gate.requested_at,
                "decided_at": gate.decided_at,
                "authority": gate.authority,
                "reason_code": gate.reason_code,
            }
            if gate is not None
            else None
        ),
        "issue_state": evidence.issue_state,
        "abandon_command": (
            {
                "actor": abandon.actor,
                "abandoned_at": abandon.abandoned_at,
                "reason": abandon.reason,
            }
            if abandon is not None
            else None
        ),
        "escalation_command": (
            {
                "reason_code": escalation.reason_code,
                "issued_by": escalation.issued_by,
            }
            if escalation is not None
            else None
        ),
    }
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()
