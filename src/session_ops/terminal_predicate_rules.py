"""Terminal action rules, authorization, and outcome evaluation."""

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

__all__ = [
    'ACTIONS',
    'ACTION_ENUM_PROOF',
    'ALLOWED_GATE_TRANSITIONS',
    'AbandonCommand',
    'AmbiguousTerminalCommand',
    'COMMAND_AUTHORITIES',
    'EscalationCommand',
    'InvalidMergeGateTransition',
    'MERGE_REQUEST_ACTION',
    'MergeAuthorization',
    'MergeGateRecord',
    'TerminalEvidence',
    'TerminalOutcome',
    '_merged_evidence_reason',
    '_normalize_repository_full_name',
    '_require_epoch',
    '_require_issue_number',
    'assert_no_merge_action',
    'authorize_merge',
    'evaluate',
    'reject_merge',
]
