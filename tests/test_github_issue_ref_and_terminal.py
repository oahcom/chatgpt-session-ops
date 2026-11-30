from __future__ import annotations

import sqlite3
import tempfile
import unittest
import uuid
from pathlib import Path

from src.session_ops.github_issue_ref import (
    GitHubIssueRef,
    InvalidGitHubIssueRef,
)
from src.session_ops.work_items import (
    DuplicateGitHubIssueRef,
    WorkItemStore,
)
from src.session_ops.authority import (
    AuthorityError,
    Principal,
    SecureWorkItemStore,
)
from src.session_ops.terminal_predicate import (
    ACTIONS,
    MERGE_REQUEST_ACTION,
    AbandonCommand,
    AmbiguousTerminalCommand,
    EscalationCommand,
    ExecutionUnknownReconciler,
    InvalidMergeGateTransition,
    MergeGateRecord,
    TerminalEvidence,
    assert_no_merge_action,
    authorize_merge,
    evaluate,
    initialize_terminal_schema,
)


class GitHubIssueRefTests(unittest.TestCase):
    def make_ref(
        self,
        repository_full_name: str = "oahcom/X",
        issue_number: int = 7,
        issue_url: str = "https://github.com/oahcom/X/issues/7",
    ) -> GitHubIssueRef:
        return GitHubIssueRef.parse(
            repository_full_name,
            issue_number,
            issue_url,
        )

    def test_parse_normalizes_repository_case_and_is_hashable(self) -> None:
        upper = self.make_ref(
            "Oahcom/X",
            7,
            "https://github.com/Oahcom/X/issues/7",
        )
        lower = self.make_ref(
            "oahcom/x",
            7,
            "https://github.com/oahcom/x/issues/7",
        )

        self.assertEqual(upper, lower)
        self.assertEqual(hash(upper), hash(lower))
        self.assertEqual(upper.repository_full_name, "oahcom/x")
        self.assertEqual(upper.issue_number, 7)
        self.assertEqual(
            upper.issue_url,
            "https://github.com/oahcom/x/issues/7",
        )
        self.assertEqual(upper.as_url(), upper.issue_url)

    def test_parse_rejects_invalid_repository_and_issue_values(self) -> None:
        invalid_repositories = (
            "",
            "a/b/c",
            "owner/repo with spaces",
            "owner/repo?",
            "owner/",
            "/repo",
        )
        for repository in invalid_repositories:
            with self.subTest(repository=repository):
                with self.assertRaises(InvalidGitHubIssueRef):
                    self.make_ref(
                        repository,
                        7,
                        f"https://github.com/{repository}/issues/7",
                    )

        for issue_number in (0, -1, 2**31, True, "7"):
            with self.subTest(issue_number=issue_number):
                with self.assertRaises(InvalidGitHubIssueRef):
                    self.make_ref(
                        "oahcom/x",
                        issue_number,  # type: ignore[arg-type]
                        "https://github.com/oahcom/x/issues/7",
                    )

    def test_parse_rejects_invalid_urls(self) -> None:
        invalid_urls = (
            "https://evil.example/oahcom/x/issues/7",
            "http://github.com/oahcom/x/issues/7",
            "https://github.com/oahcom/x/issues/8",
            "https://github.com/oahcom/x/issues/7/",
            "https://github.com.evil.example/oahcom/x/issues/7",
            "https://github.com/oahcom/x/pull/7",
        )
        for issue_url in invalid_urls:
            with self.subTest(issue_url=issue_url):
                with self.assertRaises(InvalidGitHubIssueRef):
                    self.make_ref(
                        "oahcom/x",
                        7,
                        issue_url,
                    )

    def test_raw_store_persists_linked_and_legacy_unlinked_records(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            database_path = Path(tmp) / "work-items.sqlite3"
            store = WorkItemStore(database_path)
            store.initialize()

            ref = self.make_ref()
            linked = store.create_work_item(ref)
            legacy = store.create_work_item()

            self.assertEqual(linked.github_ref_state, "linked")
            self.assertEqual(linked.github_issue_ref, ref)
            self.assertEqual(legacy.github_ref_state, "legacy_unlinked")
            self.assertIsNone(legacy.github_issue_ref)

            reopened_store = WorkItemStore(database_path)
            reopened_store.initialize()
            reopened_linked = reopened_store.get_work_item(
                linked.work_item_id
            )
            self.assertEqual(reopened_linked.github_ref_state, "linked")
            self.assertEqual(reopened_linked.github_issue_ref, ref)

    def test_raw_store_rejects_duplicate_issue_even_with_case_variant(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkItemStore(Path(tmp) / "work-items.sqlite3")
            store.initialize()

            store.create_work_item(
                self.make_ref(
                    "Oahcom/X",
                    7,
                    "https://github.com/Oahcom/X/issues/7",
                )
            )
            with self.assertRaises(DuplicateGitHubIssueRef):
                store.create_work_item(
                    self.make_ref(
                        "oahcom/x",
                        7,
                        "https://github.com/oahcom/x/issues/7",
                    )
                )


class SecureWorkItemIssueRefTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.database_path = Path(self.tmp.name) / "authority.sqlite3"
        self.store = SecureWorkItemStore(self.database_path)
        self.store.initialize()
        self.principal = Principal("tenant-a", "operator-a")

    @staticmethod
    def make_ref(
        repository_full_name: str = "oahcom/x",
        issue_number: int = 7,
    ) -> GitHubIssueRef:
        return GitHubIssueRef.parse(
            repository_full_name,
            issue_number,
            f"https://github.com/{repository_full_name}/issues/{issue_number}",
        )

    def create(self, *, key: str, ref: GitHubIssueRef):
        return self.store.create_work_item(
            self.principal,
            issue_ref=ref,
            request_id=str(uuid.uuid4()),
            idempotency_key=key,
        )

    def test_secure_store_duplicate_issue_is_domain_conflict(self) -> None:
        self.create(key=str(uuid.uuid4()), ref=self.make_ref())
        with self.assertRaises(DuplicateGitHubIssueRef):
            self.create(
                key=str(uuid.uuid4()),
                ref=self.make_ref("Oahcom/X", 7),
            )

    def test_secure_store_idempotent_replay_preserves_issue_reference(self) -> None:
        key = str(uuid.uuid4())
        ref = self.make_ref()
        first = self.create(key=key, ref=ref)
        replay = self.create(key=key, ref=ref)

        self.assertEqual(first.work_item_id, replay.work_item_id)
        self.assertEqual(first.github_issue_ref, ref)
        self.assertEqual(replay.github_issue_ref, ref)
        self.assertEqual(replay.github_ref_state, "linked")

    def test_secure_store_rejects_same_idempotency_key_with_different_ref(self) -> None:
        key = str(uuid.uuid4())
        self.create(key=key, ref=self.make_ref("oahcom/x", 7))

        with self.assertRaises(AuthorityError):
            self.create(
                key=key,
                ref=self.make_ref("oahcom/y", 8),
            )


class TerminalPredicateTests(unittest.TestCase):
    def evidence(self, **overrides) -> TerminalEvidence:
        values = {
            "work_item_id": "wi-test",
            "github_issue_ref": None,
            "pr_number": 12,
            "pr_state": "open",
            "pr_merged": False,
            "pr_merge_commit_sha": None,
            "pr_head_sha": "head-1",
            "ci_conclusion": "none",
            "review_decision": "none",
            "gate": None,
            "issue_state": "open",
            "abandon_command": None,
            "escalation_command": None,
            "observed_at": 150,
        }
        values.update(overrides)
        return TerminalEvidence(**values)

    def authorized_gate(
        self,
        *,
        head_sha: str = "head-1",
        merge_commit_sha: str = "merge-sha",
        expires_at: int = 200,
    ) -> MergeGateRecord:
        requested = MergeGateRecord(
            pr_key="oahcom/x#12",
            state="requested",
            head_sha=head_sha,
            requested_at=100,
        )
        authorized, _authorization = authorize_merge(
            requested,
            repository_full_name="oahcom/x",
            issue_number=7,
            pr_number=12,
            head_sha=head_sha,
            authorized_at=101,
            merge_commit_sha=merge_commit_sha,
            expires_at=expires_at,
        )
        return authorized

    def test_action_enum_excludes_direct_merge_action(self) -> None:
        assert_no_merge_action()
        self.assertNotIn("merge", ACTIONS)
        self.assertEqual(MERGE_REQUEST_ACTION, "merge.requested")

    def test_closed_unmerged_pr_is_not_merged(self) -> None:
        result = evaluate(
            self.evidence(
                pr_state="closed",
                pr_merged=False,
            )
        )
        self.assertIsNone(result.terminal)

    def test_ci_success_alone_is_not_authorization(self) -> None:
        result = evaluate(self.evidence(ci_conclusion="success"))
        self.assertIsNone(result.terminal)
        self.assertEqual(result.reason, "ci_pass_is_not_authorization")

    def test_approval_alone_is_not_authorization(self) -> None:
        result = evaluate(self.evidence(review_decision="APPROVED"))
        self.assertIsNone(result.terminal)
        self.assertEqual(result.reason, "approval_is_not_authorization")

    def test_merge_without_complete_authorized_evidence_is_not_terminal(self) -> None:
        common = {
            "pr_merged": True,
            "pr_merge_commit_sha": "merge-sha",
            "pr_head_sha": "head-1",
            "issue_state": "closed",
        }
        cases = (
            {"gate": None},
            {
                "gate": MergeGateRecord(
                    pr_key="oahcom/x#12",
                    state="rejected",
                    head_sha="head-1",
                    requested_at=100,
                    decided_at=101,
                    authority="merge-gate",
                    reason_code="policy_rejected",
                )
            },
            {"gate": self.authorized_gate(head_sha="different-head")},
            {"gate": self.authorized_gate(), "issue_state": "open"},
        )
        for overrides in cases:
            with self.subTest(overrides=overrides):
                result = evaluate(self.evidence(**{**common, **overrides}))
                self.assertIsNone(result.terminal)

    def test_complete_authorized_merge_chain_is_terminal(self) -> None:
        result = evaluate(
            self.evidence(
                pr_state="closed",
                pr_merged=True,
                pr_merge_commit_sha="merge-sha",
                pr_head_sha="head-1",
                gate=self.authorized_gate(),
                issue_state="closed",
            )
        )
        self.assertEqual(result.terminal, "MERGED")
        self.assertEqual(
            result.writer,
            "merge-gate.record_terminal_merged",
        )

    def test_merge_gate_transitions_are_terminal_and_one_way(self) -> None:
        requested = MergeGateRecord(
            pr_key="oahcom/x#12",
            state="requested",
            head_sha="head-1",
            requested_at=100,
        )
        authorized = requested.transition(
            "authorized",
            decided_at=101,
            authority="merge-gate",
            merge_commit_sha="merge-sha",
            expires_at=200,
        )
        rejected = requested.transition(
            "rejected",
            decided_at=101,
            authority="merge-gate",
            reason_code="policy_rejected",
        )

        for record, target in (
            (authorized, "rejected"),
            (rejected, "authorized"),
            (requested, "requested"),
        ):
            with self.subTest(record=record.state, target=target):
                with self.assertRaises(InvalidMergeGateTransition):
                    record.transition(
                        target,
                        decided_at=102,
                        authority="merge-gate",
                        merge_commit_sha="merge-sha",
                        expires_at=200,
                    )

    def test_escalation_and_abandonment_commands_are_ambiguous_together(self) -> None:
        result = self.evidence(
            abandon_command=AbandonCommand(
                actor="owner",
                abandoned_at=200,
                reason="explicitly abandoned",
                authority="owner",
            ),
            escalation_command=EscalationCommand(
                reason_code="owner_escalation",
                authority="deterministic-escalator",
            ),
        )
        with self.assertRaises(AmbiguousTerminalCommand):
            evaluate(result)

    def test_explicit_abandonment_and_escalation_have_single_writers(self) -> None:
        abandoned = evaluate(
            self.evidence(
                abandon_command=AbandonCommand(
                    actor="owner",
                    abandoned_at=200,
                    reason="no longer required",
                    authority="owner",
                )
            )
        )
        self.assertEqual(abandoned.terminal, "ABANDONED")
        self.assertEqual(
            abandoned.writer,
            "abandonment-service.record_abandoned",
        )

        escalated = evaluate(
            self.evidence(
                escalation_command=EscalationCommand(
                    reason_code="policy_exception",
                    authority="deterministic-escalator",
                )
            )
        )
        self.assertEqual(escalated.terminal, "ESCALATED")
        self.assertEqual(
            escalated.writer,
            "deterministic-escalator.record_escalated",
        )

    def test_terminal_command_authority_is_required_and_closed(self) -> None:
        with self.assertRaises(ValueError):
            AbandonCommand(
                actor="owner",
                abandoned_at=200,
                reason="stop",
                authority="deterministic-escalator",
            )
        with self.assertRaises(ValueError):
            EscalationCommand(
                reason_code="deadline",
                authority="owner",
            )

    def test_command_conflicts_with_complete_merge_evidence(self) -> None:
        command = AbandonCommand(
            actor="owner",
            abandoned_at=120,
            reason="stop",
            authority="owner",
        )
        with self.assertRaises(AmbiguousTerminalCommand):
            evaluate(
                self.evidence(
                    pr_merged=True,
                    pr_merge_commit_sha="merge-sha",
                    pr_head_sha="head-1",
                    issue_state="closed",
                    gate=self.authorized_gate(),
                    abandon_command=command,
                )
            )


class MergeAuthorizationValidationTests(unittest.TestCase):
    def make_authorization(self, **overrides):
        values = {
            "repository_full_name": "oahcom/x",
            "issue_number": 7,
            "pr_number": 12,
            "head_sha": "head-1",
            "authorized_at": 100,
            "merge_commit_sha": "merge-sha",
            "expires_at": 200,
        }
        values.update(overrides)
        gate = MergeGateRecord(
            pr_key="oahcom/x#12",
            state="requested",
            head_sha=values["head_sha"],
            requested_at=90,
        )
        return authorize_merge(gate, **values)[1]

    def test_issue_and_pr_numbers_reject_bool_float_and_out_of_range(self) -> None:
        for field in ("issue_number", "pr_number"):
            for invalid in (True, 1.5, 0, -1, 2_147_483_648):
                with self.subTest(field=field, value=invalid):
                    with self.assertRaises(ValueError):
                        self.make_authorization(**{field: invalid})

    def test_repository_name_is_normalized_case_insensitively(self) -> None:
        lower = self.make_authorization(
            repository_full_name="oahcom/x"
        )
        upper = self.make_authorization(
            repository_full_name="OAHCOM/X"
        )
        self.assertEqual(lower.repository_full_name, "oahcom/x")
        self.assertEqual(
            lower.repository_full_name,
            upper.repository_full_name,
        )

    def test_invalid_repository_name_is_rejected(self) -> None:
        for repository in ("", "owner/repo/extra", "owner/repo?"):
            with self.subTest(repository=repository):
                with self.assertRaises(ValueError):
                    self.make_authorization(
                        repository_full_name=repository
                    )


class ExecutionUnknownReconcilerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.database_path = Path(self.tmp.name) / "execution.sqlite3"

        conn = sqlite3.connect(self.database_path)
        try:
            initialize_terminal_schema(conn)
            conn.execute(
                """
                INSERT INTO execution_attempts (
                    attempt_id, work_item_id, operation, state,
                    lease_owner, lease_expires_at, attempt_count,
                    unknown_since, next_reconcile_at, deadline_at,
                    created_at, updated_at, resolution
                ) VALUES (
                    'attempt-1', 'wi-1', 'send', 'in_flight',
                    NULL, NULL, 0, NULL, NULL, NULL, 1, 1, NULL
                )
                """
            )
            conn.execute(
                """
                INSERT INTO execution_attempts (
                    attempt_id, work_item_id, operation, state,
                    lease_owner, lease_expires_at, attempt_count,
                    unknown_since, next_reconcile_at, deadline_at,
                    created_at, updated_at, resolution
                ) VALUES (
                    'attempt-not-in-flight', 'wi-1', 'send', 'pending',
                    NULL, NULL, 0, NULL, NULL, NULL, 1, 1, NULL
                )
                """
            )
            conn.commit()
        finally:
            conn.close()

        self.reconciler = ExecutionUnknownReconciler(
            lambda: sqlite3.connect(self.database_path),
        )

    def connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.database_path)

    def mark_unknown(self, attempt_id: str = "attempt-1", now: int = 10) -> bool:
        return self.reconciler.mark_unknown(attempt_id, now=now)

    def read_attempt(self, attempt_id: str = "attempt-1"):
        conn = self.connect()
        try:
            return conn.execute(
                """
                SELECT state, lease_owner, lease_expires_at,
                       attempt_count, unknown_since, deadline_at,
                       resolution, lease_token, next_reconcile_at
                FROM execution_attempts
                WHERE attempt_id = ?
                """,
                (attempt_id,),
            ).fetchone()
        finally:
            conn.close()

    def audit_count(self, attempt_id: str = "attempt-1") -> int:
        conn = self.connect()
        try:
            return conn.execute(
                """
                SELECT COUNT(*)
                FROM execution_reconcile_audit
                WHERE attempt_id = ?
                """,
                (attempt_id,),
            ).fetchone()[0]
        finally:
            conn.close()

    def test_mark_unknown_only_transitions_in_flight(self) -> None:
        self.assertFalse(
            self.reconciler.mark_unknown(
                "attempt-not-in-flight",
                now=10,
            )
        )
        self.assertEqual(
            self.read_attempt("attempt-not-in-flight")[0],
            "pending",
        )

        self.assertTrue(self.mark_unknown())
        row = self.read_attempt()
        self.assertEqual(row[0], "unknown")
        self.assertEqual(row[4], 10)
        self.assertEqual(row[5], 250)
        self.assertEqual(row[8], 40)

    def test_observed_completed_is_idempotent_without_extra_audit_or_attempt(self) -> None:
        self.assertTrue(self.mark_unknown(now=10))

        first_state, first_token = self.reconciler.reconcile(
            "attempt-1",
            observed="completed",
            owner="worker-a",
            now=11,
        )
        self.assertEqual(first_state, "completed")
        self.assertEqual(first_token, 1)

        attempt_after_first = self.read_attempt()
        audit_after_first = self.audit_count()

        second_state, second_token = self.reconciler.reconcile(
            "attempt-1",
            observed="completed",
            owner="worker-b",
            now=12,
        )
        self.assertEqual(second_state, "completed")
        self.assertEqual(second_token, first_token)
        self.assertEqual(self.read_attempt()[3], attempt_after_first[3])
        self.assertEqual(self.audit_count(), audit_after_first)

    def test_lease_blocks_competing_owner_until_expiry_then_can_be_taken_over(self) -> None:
        self.assertTrue(self.mark_unknown(now=10))

        first_state, first_token = self.reconciler.reconcile(
            "attempt-1",
            observed=None,
            owner="worker-a",
            now=20,
        )
        self.assertEqual(first_state, "unknown")
        self.assertEqual(first_token, 1)
        self.assertEqual(self.read_attempt()[1], "worker-a")
        self.assertEqual(self.read_attempt()[2], 80)
        self.assertEqual(self.read_attempt()[3], 1)

        blocked_state, blocked_token = self.reconciler.reconcile(
            "attempt-1",
            observed=None,
            owner="worker-b",
            now=30,
        )
        self.assertEqual(blocked_state, "unknown")
        self.assertEqual(blocked_token, first_token)
        self.assertEqual(self.read_attempt()[3], 1)

        takeover_state, takeover_token = self.reconciler.reconcile(
            "attempt-1",
            observed=None,
            owner="worker-b",
            now=81,
        )
        self.assertEqual(takeover_state, "unknown")
        self.assertEqual(takeover_token, 2)
        self.assertGreater(takeover_token, first_token)
        self.assertEqual(self.read_attempt()[1], "worker-b")
        self.assertEqual(self.read_attempt()[2], 141)
        self.assertEqual(self.read_attempt()[3], 2)

    def test_unknown_past_fixed_deadline_is_forced_to_failed(self) -> None:
        self.assertTrue(self.mark_unknown(now=10))
        state, _token = self.reconciler.reconcile(
            "attempt-1",
            observed=None,
            owner="worker-a",
            now=250,
        )
        self.assertEqual(state, "failed")
        row = self.read_attempt()
        self.assertEqual(row[0], "failed")
        self.assertEqual(row[6], "unobservable_deadline_exceeded")

    def test_terminal_outcomes_are_immutable(self) -> None:
        conn = self.connect()
        try:
            conn.execute(
                """
                INSERT INTO terminal_outcomes (
                    work_item_id, terminal, writer, evidence_digest, recorded_at
                ) VALUES (
                    'wi-terminal', 'MERGED',
                    'merge-gate.record_terminal_merged', 'digest', 100
                )
                """
            )
            conn.commit()

            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    """
                    UPDATE terminal_outcomes
                    SET terminal = 'ABANDONED'
                    WHERE work_item_id = 'wi-terminal'
                    """
                )
            conn.rollback()

            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    """
                    DELETE FROM terminal_outcomes
                    WHERE work_item_id = 'wi-terminal'
                    """
                )
            conn.rollback()
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
