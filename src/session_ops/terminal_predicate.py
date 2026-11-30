"""Deterministic terminal predicates, merge authorization, and execution reconciliation.

AI/agent self-reported completion is deliberately excluded from TerminalEvidence.
It is not an observable evidence field accepted by evaluate(), and therefore
cannot be used to forge a terminal outcome.

initialize_terminal_schema() uses sqlite3.Connection.executescript(), which
implicitly commits any pending transaction. Callers MUST NOT invoke it inside
an outer transaction.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass, replace
from typing import Callable

from src.session_ops.github_issue_ref import GitHubIssueRef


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
COMMAND_AUTHORITIES = frozenset({"owner", "deterministic-escalator"})


def assert_no_merge_action() -> None:
    """Ensure merge is not exposed as a direct work-item action."""
    if "merge" in ACTIONS:
        raise AssertionError("merge must not be a direct action")


ACTION_ENUM_PROOF = assert_no_merge_action()


class InvalidMergeGateTransition(ValueError):
    """Raised when a merge-gate record attempts an illegal transition."""


class AmbiguousTerminalCommand(ValueError):
    """Raised when terminal commands conflict with each other or a merge."""


ALLOWED_GATE_TRANSITIONS: dict[str, frozenset[str]] = {
    "requested": frozenset({"authorized", "rejected"}),
    "authorized": frozenset(),
    "rejected": frozenset(),
}


def _require_epoch(value: int, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer epoch")


def _require_issue_number(value: int, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    if not 1 <= value <= 2_147_483_647:
        raise ValueError(f"{name} must be between 1 and 2147483647")


def _normalize_repository_full_name(value: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("repository_full_name must be owner/repository")
    # Parse through the same URL/reference validator used by WorkItem linkage.
    parsed = GitHubIssueRef.parse(
        value,
        1,
        f"https://github.com/{value}/issues/1",
    )
    return parsed.repository_full_name


@dataclass(frozen=True)
class MergeGateRecord:
    pr_key: str
    state: str
    head_sha: str
    requested_at: int
    decided_at: int | None = None
    authority: str | None = None
    reason_code: str | None = None
    merge_commit_sha: str | None = None
    expires_at: int | None = None

    def __post_init__(self) -> None:
        if self.state not in {"requested", "authorized", "rejected"}:
            raise ValueError("invalid merge gate state")
        if (
            isinstance(self.requested_at, bool)
            or not isinstance(self.requested_at, int)
            or self.requested_at < 0
        ):
            raise ValueError("requested_at must be an epoch-seconds integer")

        if self.state == "authorized":
            if self.authority != "merge-gate":
                raise ValueError("authorized gate requires merge-gate authority")
            if not isinstance(self.merge_commit_sha, str) or not self.merge_commit_sha:
                raise ValueError("authorized gate requires merge_commit_sha")
            if (
                self.expires_at is None
                or isinstance(self.expires_at, bool)
                or not isinstance(self.expires_at, int)
                or self.expires_at < 0
            ):
                raise ValueError("authorized gate requires expires_at")
            if (
                self.decided_at is None
                or isinstance(self.decided_at, bool)
                or not isinstance(self.decided_at, int)
                or self.decided_at < self.requested_at
            ):
                raise ValueError(
                    "authorized gate decided_at must be at or after requested_at"
                )

        if self.state == "rejected":
            if (
                self.decided_at is None
                or isinstance(self.decided_at, bool)
                or not isinstance(self.decided_at, int)
            ):
                raise ValueError("rejected gate requires decided_at")
            if not isinstance(self.authority, str) or not self.authority:
                raise ValueError("rejected gate requires authority")

    def transition(
        self,
        new_state: str,
        *,
        decided_at: int,
        authority: str,
        reason_code: str | None = None,
        merge_commit_sha: str | None = None,
        expires_at: int | None = None,
    ) -> "MergeGateRecord":
        allowed = ALLOWED_GATE_TRANSITIONS.get(self.state)
        if allowed is None or new_state not in allowed:
            raise InvalidMergeGateTransition(
                f"invalid merge-gate transition: {self.state!r} -> {new_state!r}"
            )
        if new_state == "authorized":
            if authority != "merge-gate":
                raise InvalidMergeGateTransition(
                    "only merge-gate authority may authorize a merge"
                )
            if not merge_commit_sha:
                raise InvalidMergeGateTransition(
                    "authorized merge requires merge_commit_sha"
                )
            if expires_at is None:
                raise InvalidMergeGateTransition(
                    "authorized merge requires expires_at"
                )
            _require_epoch(expires_at, "expires_at")
        return replace(
            self,
            state=new_state,
            decided_at=decided_at,
            authority=authority,
            reason_code=reason_code,
            merge_commit_sha=merge_commit_sha,
            expires_at=expires_at,
        )


@dataclass(frozen=True)
class MergeAuthorization:
    repository_full_name: str
    issue_number: int
    pr_number: int
    head_sha: str
    authorized_at: int
    merge_commit_sha: str
    expires_at: int
    authority: str = "merge-gate"

    def __post_init__(self) -> None:
        if self.authority != "merge-gate":
            raise ValueError("MergeAuthorization authority must be 'merge-gate'")
        object.__setattr__(
            self,
            "repository_full_name",
            _normalize_repository_full_name(self.repository_full_name),
        )
        _require_issue_number(self.issue_number, "issue_number")
        _require_issue_number(self.pr_number, "pr_number")
        if not isinstance(self.head_sha, str) or not self.head_sha:
            raise ValueError("head_sha must not be empty")
        if not isinstance(self.merge_commit_sha, str) or not self.merge_commit_sha:
            raise ValueError("merge_commit_sha must not be empty")
        _require_epoch(self.authorized_at, "authorized_at")
        _require_epoch(self.expires_at, "expires_at")
        if self.expires_at <= self.authorized_at:
            raise ValueError("expires_at must be later than authorized_at")


def authorize_merge(
    record: MergeGateRecord,
    *,
    repository_full_name: str,
    issue_number: int,
    pr_number: int,
    head_sha: str,
    authorized_at: int,
    merge_commit_sha: str,
    expires_at: int,
) -> tuple[MergeGateRecord, MergeAuthorization]:
    """Create the sole supported merge authorization decision."""
    authorization = MergeAuthorization(
        repository_full_name=repository_full_name,
        issue_number=issue_number,
        pr_number=pr_number,
        head_sha=head_sha,
        authorized_at=authorized_at,
        merge_commit_sha=merge_commit_sha,
        expires_at=expires_at,
        authority="merge-gate",
    )
    if record.head_sha != head_sha:
        raise InvalidMergeGateTransition(
            "authorization head_sha must match the requested gate head_sha"
        )
    updated = record.transition(
        "authorized",
        decided_at=authorized_at,
        authority="merge-gate",
        merge_commit_sha=merge_commit_sha,
        expires_at=expires_at,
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
    authority: str

    def __post_init__(self) -> None:
        if not self.reason_code:
            raise ValueError("reason_code must not be empty")
        if self.authority not in COMMAND_AUTHORITIES:
            raise ValueError("authority must be owner or deterministic-escalator")
        if self.authority != "deterministic-escalator":
            raise ValueError(
                "EscalationCommand authority must be 'deterministic-escalator'"
            )


@dataclass(frozen=True)
class AbandonCommand:
    actor: str
    abandoned_at: int
    reason: str
    authority: str

    def __post_init__(self) -> None:
        if not self.actor:
            raise ValueError("actor must not be empty")
        if not self.reason:
            raise ValueError("reason must not be empty")
        if self.authority not in COMMAND_AUTHORITIES:
            raise ValueError("authority must be owner or deterministic-escalator")
        if self.authority != "owner":
            raise ValueError("AbandonCommand authority must be 'owner'")
        _require_epoch(self.abandoned_at, "abandoned_at")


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
    observed_at: int = 0


@dataclass(frozen=True)
class TerminalOutcome:
    terminal: str | None
    writer: str | None
    reason: str


def _merged_evidence_reason(evidence: TerminalEvidence) -> str | None:
    """Return None only when the complete authorized MERGED chain is valid."""
    gate = evidence.gate
    if gate is None or gate.state != "authorized":
        return "no_terminal_authority"
    if gate.head_sha != evidence.pr_head_sha:
        return "stale_merge_authorization"
    if gate.merge_commit_sha != evidence.pr_merge_commit_sha:
        return "merge_commit_mismatch"
    if evidence.pr_merged is not True:
        return "authorized_merge_not_confirmed"
    if evidence.issue_state != "closed":
        return "issue_not_closed"
    if gate.expires_at is None or evidence.observed_at > gate.expires_at:
        return "stale_merge_authorization"
    if not evidence.pr_merge_commit_sha:
        return "merge_commit_mismatch"
    return None


def evaluate(evidence: TerminalEvidence) -> TerminalOutcome:
    """Evaluate observable evidence only; never trust agent self-reports."""
    merged_reason = _merged_evidence_reason(evidence)
    merged = merged_reason is None

    has_abandon = evidence.abandon_command is not None
    has_escalation = evidence.escalation_command is not None

    if (has_abandon or has_escalation) and merged:
        raise AmbiguousTerminalCommand(
            "terminal command conflicts with authorized MERGED evidence"
        )
    if has_abandon and has_escalation:
        raise AmbiguousTerminalCommand(
            "multiple terminal commands are present"
        )

    if merged:
        return TerminalOutcome(
            terminal="MERGED",
            writer="merge-gate.record_terminal_merged",
            reason="authorized_merge_confirmed",
        )

    if has_abandon:
        return TerminalOutcome(
            terminal="ABANDONED",
            writer="abandonment-service.record_abandoned",
            reason="explicit_abandon_command",
        )

    if has_escalation:
        return TerminalOutcome(
            terminal="ESCALATED",
            writer="deterministic-escalator.record_escalated",
            reason=evidence.escalation_command.reason_code,
        )

    if evidence.gate is not None and evidence.gate.state == "authorized":
        return TerminalOutcome(
            terminal=None,
            writer=None,
            reason=merged_reason or "authorized_merge_not_confirmed",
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
    lease_token INTEGER NOT NULL DEFAULT 0,
    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    unknown_since INTEGER,
    next_reconcile_at INTEGER,
    deadline_at INTEGER,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    resolution TEXT,
    CHECK (state <> 'unknown' OR deadline_at IS NOT NULL)
);

CREATE INDEX IF NOT EXISTS ix_execution_attempts_state_deadline
    ON execution_attempts(state, deadline_at);

CREATE INDEX IF NOT EXISTS ix_execution_attempts_due
    ON execution_attempts(state, next_reconcile_at, lease_expires_at);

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
    reason_code TEXT,
    merge_commit_sha TEXT,
    expires_at INTEGER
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
    """Create schema idempotently and verify required tables and columns.

    sqlite3.Connection.executescript() implicitly commits pending transactions.
    Callers MUST NOT wrap this function in an outer transaction.
    """
    conn.executescript(TERMINAL_DDL)

    required_columns = {
        "execution_attempts": {
            "attempt_id",
            "state",
            "lease_token",
            "next_reconcile_at",
            "deadline_at",
        },
        "merge_gate_records": {
            "gate_id",
            "pr_key",
            "state",
            "head_sha",
            "merge_commit_sha",
            "expires_at",
        },
        "terminal_outcomes": {
            "work_item_id",
            "terminal",
            "writer",
            "evidence_digest",
            "recorded_at",
        },
        "execution_reconcile_audit": {
            "audit_id",
            "attempt_id",
            "from_state",
            "to_state",
            "recorded_at",
        },
    }

    for table_name, expected_columns in required_columns.items():
        exists = conn.execute(
            """
            SELECT 1
            FROM sqlite_master
            WHERE type = 'table' AND name = ?
            """,
            (table_name,),
        ).fetchone()
        if exists is None:
            raise RuntimeError(
                f"terminal schema self-check failed: missing table {table_name}"
            )
        actual_columns = {
            row[1]
            for row in conn.execute(
                f"PRAGMA table_info({table_name})"
            ).fetchall()
        }
        missing = expected_columns - actual_columns
        if missing:
            raise RuntimeError(
                f"terminal schema self-check failed: {table_name} "
                f"missing columns {sorted(missing)}"
            )


@dataclass(frozen=True)
class ReconcileResult:
    state: str
    lease_token: int


class ExecutionUnknownReconciler:
    def __init__(
        self,
        conn_factory: Callable[[], sqlite3.Connection],
        *,
        lease_seconds: int = 60,
        max_unknown_seconds: int = 240,
        reconcile_interval: int = 30,
    ) -> None:
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive")
        if max_unknown_seconds <= 0:
            raise ValueError("max_unknown_seconds must be positive")
        if reconcile_interval <= 0:
            raise ValueError("reconcile_interval must be positive")
        self._conn_factory = conn_factory
        self._lease_seconds = lease_seconds
        self._max_unknown_seconds = max_unknown_seconds
        self._reconcile_interval = reconcile_interval

    def mark_unknown(self, attempt_id: str, *, now: int) -> bool:
        """Move an in-flight attempt to unknown and establish its fixed schedule."""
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

                cursor = conn.execute(
                    """
                    UPDATE execution_attempts
                    SET state = 'unknown',
                        unknown_since = ?,
                        next_reconcile_at = ?,
                        deadline_at = ?,
                        lease_owner = NULL,
                        lease_expires_at = NULL,
                        updated_at = ?
                    WHERE attempt_id = ?
                      AND state = 'in_flight'
                    """,
                    (
                        now,
                        now + self._reconcile_interval,
                        now + self._max_unknown_seconds,
                        now,
                        attempt_id,
                    ),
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

    def claim_due(self, now: int, limit: int) -> list[str]:
        """List due unknown attempts whose leases are available for claiming."""
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise ValueError("limit must be a positive integer")
        conn = self._conn_factory()
        try:
            rows = conn.execute(
                """
                SELECT attempt_id
                FROM execution_attempts
                WHERE state = 'unknown'
                  AND next_reconcile_at <= ?
                  AND (lease_owner IS NULL OR lease_expires_at <= ?)
                ORDER BY next_reconcile_at, attempt_id
                LIMIT ?
                """,
                (now, now, limit),
            ).fetchall()
            return [row[0] for row in rows]
        finally:
            conn.close()

    def sweep(self, now: int, limit: int) -> int:
        """Force deadline-expired unknown attempts to failed without worker evidence."""
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise ValueError("limit must be a positive integer")
        conn = self._conn_factory()
        try:
            with conn:
                rows = conn.execute(
                    """
                    SELECT attempt_id
                    FROM execution_attempts
                    WHERE state = 'unknown'
                      AND deadline_at <= ?
                    ORDER BY deadline_at, attempt_id
                    LIMIT ?
                    """,
                    (now, limit),
                ).fetchall()
                attempt_ids = [row[0] for row in rows]
                if not attempt_ids:
                    return 0

                swept_count = 0
                for attempt_id in attempt_ids:
                    cursor = conn.execute(
                        """
                        UPDATE execution_attempts
                        SET state = 'failed',
                            resolution = 'unobservable_deadline_exceeded',
                            lease_owner = NULL,
                            lease_expires_at = NULL,
                            next_reconcile_at = NULL,
                            updated_at = ?
                        WHERE attempt_id = ?
                          AND state = 'unknown'
                          AND deadline_at <= ?
                        """,
                        (now, attempt_id, now),
                    )
                    if cursor.rowcount == 1:
                        swept_count += 1
                        conn.execute(
                            """
                            INSERT INTO execution_reconcile_audit (
                                attempt_id, from_state, to_state, owner,
                                resolution, recorded_at
                            ) VALUES (
                                ?, 'unknown', 'failed', NULL,
                                'unobservable_deadline_exceeded', ?
                            )
                            """,
                            (attempt_id, now),
                        )
                return swept_count
        finally:
            conn.close()

    def reconcile(
        self,
        attempt_id: str,
        *,
        observed: str | None,
        owner: str,
        now: int,
    ) -> tuple[str, int]:
        """Reconcile an unknown attempt using an expiring, fenced lease."""
        if observed not in {None, "completed", "failed"}:
            raise ValueError("observed must be None, 'completed', or 'failed'")
        if not owner:
            raise ValueError("owner must not be empty")

        conn = self._conn_factory()
        try:
            with conn:
                row = conn.execute(
                    """
                    SELECT state, lease_token
                    FROM execution_attempts
                    WHERE attempt_id = ?
                    """,
                    (attempt_id,),
                ).fetchone()
                if row is None:
                    raise KeyError(f"unknown execution attempt: {attempt_id}")

                current_state, current_token = row
                if current_state in {"completed", "failed"}:
                    return current_state, current_token
                if current_state != "unknown":
                    return current_state, current_token

                lease_cursor = conn.execute(
                    """
                    UPDATE execution_attempts
                    SET lease_owner = ?,
                        lease_expires_at = ?,
                        lease_token = lease_token + 1,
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
                        SELECT state, lease_token
                        FROM execution_attempts
                        WHERE attempt_id = ?
                        """,
                        (attempt_id,),
                    ).fetchone()
                    if latest is None:
                        raise KeyError(
                            f"unknown execution attempt: {attempt_id}"
                        )
                    return latest[0], latest[1]

                row = conn.execute(
                    """
                    SELECT state, deadline_at, lease_token
                    FROM execution_attempts
                    WHERE attempt_id = ?
                    """,
                    (attempt_id,),
                ).fetchone()
                if row is None:
                    raise KeyError(f"unknown execution attempt: {attempt_id}")
                current_state, deadline_at, lease_token = row

                if current_state != "unknown":
                    return current_state, lease_token

                target_state: str | None = None
                resolution: str | None = None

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
                    conn.execute(
                        """
                        UPDATE execution_attempts
                        SET next_reconcile_at = ?,
                            updated_at = ?
                        WHERE attempt_id = ?
                          AND state = 'unknown'
                          AND lease_owner = ?
                          AND lease_token = ?
                        """,
                        (
                            now + getattr(self, "_reconcile_interval", 30),
                            now,
                            attempt_id,
                            owner,
                            lease_token,
                        ),
                    )
                    return "unknown", lease_token

                update_cursor = conn.execute(
                    """
                    UPDATE execution_attempts
                    SET state = ?,
                        resolution = ?,
                        lease_owner = NULL,
                        lease_expires_at = NULL,
                        next_reconcile_at = NULL,
                        updated_at = ?
                    WHERE attempt_id = ?
                      AND state = 'unknown'
                      AND lease_owner = ?
                      AND lease_token = ?
                      AND lease_expires_at > ?
                    """,
                    (
                        target_state,
                        resolution,
                        now,
                        attempt_id,
                        owner,
                        lease_token,
                        now,
                    ),
                )
                if update_cursor.rowcount != 1:
                    latest = conn.execute(
                        """
                        SELECT state, lease_token
                        FROM execution_attempts
                        WHERE attempt_id = ?
                        """,
                        (attempt_id,),
                    ).fetchone()
                    if latest is None:
                        raise KeyError(
                            f"unknown execution attempt: {attempt_id}"
                        )
                    return latest[0], latest[1]

                conn.execute(
                    """
                    INSERT INTO execution_reconcile_audit (
                        attempt_id, from_state, to_state, owner,
                        resolution, recorded_at
                    ) VALUES (?, 'unknown', ?, ?, ?, ?)
                    """,
                    (attempt_id, target_state, owner, resolution, now),
                )
                return target_state, lease_token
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
                "merge_commit_sha": gate.merge_commit_sha,
                "expires_at": gate.expires_at,
            }
            if gate is not None
            else None
        ),
        "issue_state": evidence.issue_state,
        "observed_at": evidence.observed_at,
        "abandon_command": (
            {
                "actor": abandon.actor,
                "abandoned_at": abandon.abandoned_at,
                "reason": abandon.reason,
                "authority": abandon.authority,
            }
            if abandon is not None
            else None
        ),
        "escalation_command": (
            {
                "reason_code": escalation.reason_code,
                "authority": escalation.authority,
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


class ExecutionReconcileSweeper:
    """Reconcile due unknown attempts and sweep deadline-expired attempts."""

    def __init__(
        self,
        reconciler,
        *,
        poll_seconds: int = 30,
        batch_size: int = 100,
        clock: Callable[[], float] | None = None,
        observer: Callable[[str], str | None] | None = None,
        owner: str = "execution-reconcile-sweeper",
    ) -> None:
        if isinstance(poll_seconds, bool) or not isinstance(poll_seconds, int) or poll_seconds <= 0:
            raise ValueError("poll_seconds must be a positive integer")
        if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size <= 0:
            raise ValueError("batch_size must be a positive integer")
        if not isinstance(owner, str) or not owner:
            raise ValueError("owner must be a non-empty string")

        import logging
        import threading
        import time

        self._reconciler = reconciler
        self._poll_seconds = poll_seconds
        self._batch_size = batch_size
        self._clock = clock if clock is not None else time.time
        self._observer = observer
        self._owner = owner
        self._logging = logging
        self._threading = threading
        self._lock = threading.Lock()
        self._stop_event = None
        self._thread = None
        self._last_loop_at = None
        self._consecutive_errors = 0
        self._swept_total = 0
        self._reconciled_total = 0
        self._observation_errors = 0
        self._reconcile_errors = 0
        self._last_error_category = None

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            stop_event = self._threading.Event()
            thread = self._threading.Thread(
                target=self._run,
                args=(stop_event,),
                name="execution-reconcile",
                daemon=False,
            )
            self._stop_event = stop_event
            self._thread = thread
            thread.start()

    def _run(self, stop_event) -> None:
        while not stop_event.is_set():
            try:
                now = int(self._clock())
                with self._lock:
                    self._last_loop_at = now

                due = self._reconciler.claim_due(now, self._batch_size)
                for attempt_id in due:
                    observed = None
                    if self._observer is not None:
                        try:
                            observed = self._observer(attempt_id)
                        except Exception:
                            with self._lock:
                                self._observation_errors += 1

                    try:
                        self._reconciler.reconcile(
                            attempt_id,
                            observed=observed,
                            owner=self._owner,
                            now=now,
                        )
                    except KeyError:
                        continue
                    except Exception:
                        with self._lock:
                            self._reconcile_errors += 1
                        continue

                    with self._lock:
                        self._reconciled_total += 1

                swept = self._reconciler.sweep(now, self._batch_size)
                with self._lock:
                    self._swept_total += swept
                    self._consecutive_errors = 0
                    self._last_error_category = None
            except Exception as exc:
                category = type(exc).__name__
                with self._lock:
                    self._consecutive_errors += 1
                    self._last_error_category = category
                self._logging.error(
                    "Execution reconcile sweep failed (%s)",
                    category,
                )

            if stop_event.wait(self._poll_seconds):
                break

    def stop(self) -> None:
        with self._lock:
            stop_event = self._stop_event
            thread = self._thread
            if stop_event is None or thread is None:
                return
            stop_event.set()

        thread.join(timeout=30)
        if thread.is_alive():
            raise RuntimeError("execution reconcile sweeper did not stop")

        with self._lock:
            if self._thread is thread:
                self._thread = None
                self._stop_event = None

    def health_snapshot(self) -> dict:
        with self._lock:
            thread = self._thread
            return {
                "running": bool(thread is not None and thread.is_alive()),
                "last_loop_at": self._last_loop_at,
                "consecutive_errors": self._consecutive_errors,
                "swept_total": self._swept_total,
                "reconciled_total": self._reconciled_total,
                "observation_errors": self._observation_errors,
                "reconcile_errors": self._reconcile_errors,
                "last_error_category": self._last_error_category,
            }
