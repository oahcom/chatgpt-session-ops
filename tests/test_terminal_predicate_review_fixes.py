from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from src.session_ops.terminal_predicate import (
    ACTIONS,
    AbandonCommand,
    AmbiguousTerminalCommand,
    EscalationCommand,
    ExecutionUnknownReconciler,
    MergeGateRecord,
    TerminalEvidence,
    authorize_merge,
    evaluate,
    initialize_terminal_schema,
)


class TerminalPredicateReviewFixTests(unittest.TestCase):
    def evidence(
        self,
        *,
        gate: MergeGateRecord | None = None,
        abandon_command: AbandonCommand | None = None,
        escalation_command: EscalationCommand | None = None,
        observed_at: int = 150,
        pr_head_sha: str = "head-1",
        pr_merge_commit_sha: str = "merge-1",
        pr_merged: bool = True,
        issue_state: str = "closed",
    ) -> TerminalEvidence:
        return TerminalEvidence(
            work_item_id="work-item-1",
            github_issue_ref=None,
            pr_number=12,
            pr_state="closed",
            pr_merged=pr_merged,
            pr_merge_commit_sha=pr_merge_commit_sha,
            pr_head_sha=pr_head_sha,
            ci_conclusion="success",
            review_decision="APPROVED",
            gate=gate,
            issue_state=issue_state,
            abandon_command=abandon_command,
            escalation_command=escalation_command,
            observed_at=observed_at,
        )

    def authorized_gate(
        self,
        *,
        head_sha: str = "head-1",
        merge_commit_sha: str = "merge-1",
        expires_at: int = 200,
    ) -> MergeGateRecord:
        requested = MergeGateRecord(
            pr_key="oahcom/x#12",
            state="requested",
            head_sha=head_sha,
            requested_at=100,
        )
        updated, _ = authorize_merge(
            requested,
            repository_full_name="oahcom/x",
            issue_number=11,
            pr_number=12,
            head_sha=head_sha,
            authorized_at=110,
            merge_commit_sha=merge_commit_sha,
            expires_at=expires_at,
        )
        return updated

    def test_command_authority_is_closed_and_bound_to_command_type(self) -> None:
        with self.assertRaises(ValueError):
            AbandonCommand(
                actor="owner-1",
                abandoned_at=120,
                reason="stop",
                authority="deterministic-escalator",
            )
        with self.assertRaises(ValueError):
            AbandonCommand(
                actor="owner-1",
                abandoned_at=120,
                reason="stop",
                authority="unknown",
            )
        with self.assertRaises(ValueError):
            EscalationCommand(
                reason_code="deadline",
                authority="owner",
            )
        with self.assertRaises(ValueError):
            EscalationCommand(
                reason_code="deadline",
                authority="unknown",
            )

        self.assertEqual(
            AbandonCommand(
                actor="owner-1",
                abandoned_at=120,
                reason="stop",
                authority="owner",
            ).authority,
            "owner",
        )
        self.assertEqual(
            EscalationCommand(
                reason_code="deadline",
                authority="deterministic-escalator",
            ).authority,
            "deterministic-escalator",
        )

    def test_commands_conflict_with_complete_merge_and_each_other(self) -> None:
        gate = self.authorized_gate()
        abandon = AbandonCommand(
            actor="owner-1",
            abandoned_at=120,
            reason="stop",
            authority="owner",
        )
        escalation = EscalationCommand(
            reason_code="deadline",
            authority="deterministic-escalator",
        )
        with self.assertRaises(AmbiguousTerminalCommand):
            evaluate(self.evidence(gate=gate, abandon_command=abandon))
        with self.assertRaises(AmbiguousTerminalCommand):
            evaluate(
                self.evidence(
                    abandon_command=abandon,
                    escalation_command=escalation,
                )
            )

    def test_command_does_not_override_authorized_merged_terminal(self) -> None:
        gate = self.authorized_gate()
        command = AbandonCommand(
            actor="owner-1",
            abandoned_at=120,
            reason="stop",
            authority="owner",
        )
        with self.assertRaises(AmbiguousTerminalCommand):
            evaluate(self.evidence(gate=gate, abandon_command=command))

    def test_stale_head_authorization_is_not_terminal(self) -> None:
        result = evaluate(
            self.evidence(
                gate=self.authorized_gate(head_sha="old-head"),
                pr_head_sha="new-head",
            )
        )
        self.assertIsNone(result.terminal)
        self.assertEqual(result.reason, "stale_merge_authorization")

    def test_merge_commit_mismatch_is_not_terminal(self) -> None:
        result = evaluate(
            self.evidence(
                gate=self.authorized_gate(merge_commit_sha="authorized-merge"),
                pr_merge_commit_sha="observed-merge",
            )
        )
        self.assertIsNone(result.terminal)
        self.assertEqual(result.reason, "merge_commit_mismatch")

    def test_expired_authorization_is_not_terminal(self) -> None:
        result = evaluate(
            self.evidence(
                gate=self.authorized_gate(expires_at=149),
                observed_at=150,
            )
        )
        self.assertIsNone(result.terminal)
        self.assertEqual(result.reason, "stale_merge_authorization")

    def test_merge_requires_closed_issue_and_actual_merge(self) -> None:
        for overrides in (
            {"issue_state": "open"},
            {"pr_merged": False},
        ):
            with self.subTest(overrides=overrides):
                result = evaluate(
                    self.evidence(gate=self.authorized_gate(), **overrides)
                )
                self.assertIsNone(result.terminal)

    def test_merge_authorization_rejects_bool_float_and_out_of_range_numbers(
        self,
    ) -> None:
        common = {
            "repository_full_name": "oahcom/x",
            "head_sha": "head-1",
            "authorized_at": 110,
            "merge_commit_sha": "merge-1",
            "expires_at": 200,
        }
        for bad_value in (True, 1.5, 0, 2_147_483_648):
            with self.subTest(issue_number=bad_value):
                with self.assertRaises(ValueError):
                    authorize_merge(
                        MergeGateRecord(
                            pr_key="oahcom/x#12",
                            state="requested",
                            head_sha="head-1",
                            requested_at=100,
                        ),
                        issue_number=bad_value,
                        pr_number=12,
                        **common,
                    )
            with self.subTest(pr_number=bad_value):
                with self.assertRaises(ValueError):
                    authorize_merge(
                        MergeGateRecord(
                            pr_key="oahcom/x#12",
                            state="requested",
                            head_sha="head-1",
                            requested_at=100,
                        ),
                        issue_number=11,
                        pr_number=bad_value,
                        **common,
                    )

    def test_repository_name_is_normalized_case_insensitively(self) -> None:
        gate = MergeGateRecord(
            pr_key="oahcom/x#12",
            state="requested",
            head_sha="head-1",
            requested_at=100,
        )
        _, lower = authorize_merge(
            gate,
            repository_full_name="oahcom/x",
            issue_number=11,
            pr_number=12,
            head_sha="head-1",
            authorized_at=110,
            merge_commit_sha="merge-1",
            expires_at=200,
        )
        gate2 = MergeGateRecord(
            pr_key="OAHCOM/X#12",
            state="requested",
            head_sha="head-1",
            requested_at=100,
        )
        _, upper = authorize_merge(
            gate2,
            repository_full_name="OAHCOM/X",
            issue_number=11,
            pr_number=12,
            head_sha="head-1",
            authorized_at=110,
            merge_commit_sha="merge-1",
            expires_at=200,
        )
        self.assertEqual(lower.repository_full_name, upper.repository_full_name)
        self.assertEqual(lower.repository_full_name, "oahcom/x")

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "terminal.sqlite3"

        def connect() -> sqlite3.Connection:
            return sqlite3.connect(self.db_path)

        self.connect = connect
        conn = self.connect()
        try:
            initialize_terminal_schema(conn)
            conn.execute(
                """
                INSERT INTO execution_attempts (
                    attempt_id, work_item_id, operation, state,
                    created_at, updated_at
                ) VALUES ('attempt-1', 'work-item-1', 'run', 'in_flight', 1, 1)
                """
            )
            conn.commit()
        finally:
            conn.close()

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_fencing_token_increments_and_old_token_cannot_write(self) -> None:
        reconciler = ExecutionUnknownReconciler(
            self.connect,
            lease_seconds=10,
            reconcile_interval=30,
        )
        self.assertTrue(reconciler.mark_unknown("attempt-1", now=100))

        first_state, first_token = reconciler.reconcile(
            "attempt-1",
            observed=None,
            owner="worker-a",
            now=130,
        )
        self.assertEqual(first_state, "unknown")
        self.assertEqual(first_token, 1)

        second_state, second_token = reconciler.reconcile(
            "attempt-1",
            observed=None,
            owner="worker-b",
            now=141,
        )
        self.assertEqual(second_state, "unknown")
        self.assertEqual(second_token, 2)
        self.assertGreater(second_token, first_token)

        conn = self.connect()
        try:
            stale_write = conn.execute(
                """
                UPDATE execution_attempts
                SET state = 'completed', resolution = 'stale-worker'
                WHERE attempt_id = ?
                  AND state = 'unknown'
                  AND lease_owner = ?
                  AND lease_token = ?
                  AND lease_expires_at > ?
                """,
                ("attempt-1", "worker-a", first_token, 142),
            )
            self.assertEqual(stale_write.rowcount, 0)
            current = conn.execute(
                """
                SELECT state, lease_owner, lease_token
                FROM execution_attempts
                WHERE attempt_id = 'attempt-1'
                """
            ).fetchone()
            self.assertEqual(current, ("unknown", "worker-b", second_token))
        finally:
            conn.close()

    def test_claim_due_returns_only_due_unleased_attempts(self) -> None:
        reconciler = ExecutionUnknownReconciler(
            self.connect,
            reconcile_interval=30,
        )
        self.assertTrue(reconciler.mark_unknown("attempt-1", now=100))
        self.assertEqual(reconciler.claim_due(now=129, limit=10), [])
        self.assertEqual(
            reconciler.claim_due(now=130, limit=10),
            ["attempt-1"],
        )

    def test_sweep_forces_deadline_expired_attempt_failed_without_observed(
        self,
    ) -> None:
        reconciler = ExecutionUnknownReconciler(
            self.connect,
            max_unknown_seconds=240,
        )
        self.assertTrue(reconciler.mark_unknown("attempt-1", now=100))
        self.assertEqual(reconciler.sweep(now=339, limit=10), 0)
        self.assertEqual(reconciler.sweep(now=340, limit=10), 1)

        conn = self.connect()
        try:
            row = conn.execute(
                """
                SELECT state, resolution, lease_owner, lease_expires_at,
                       next_reconcile_at
                FROM execution_attempts
                WHERE attempt_id = 'attempt-1'
                """
            ).fetchone()
            self.assertEqual(
                row,
                (
                    "failed",
                    "unobservable_deadline_exceeded",
                    None,
                    None,
                    None,
                ),
            )
        finally:
            conn.close()

    def test_schema_self_check_requires_fencing_and_schedule_columns(self) -> None:
        conn = sqlite3.connect(":memory:")
        try:
            initialize_terminal_schema(conn)
            columns = {
                row[1]
                for row in conn.execute(
                    "PRAGMA table_info(execution_attempts)"
                ).fetchall()
            }
            self.assertIn("lease_token", columns)
            self.assertIn("next_reconcile_at", columns)

            tables = {
                row[0]
                for row in conn.execute(
                    """
                    SELECT name FROM sqlite_master
                    WHERE type = 'table'
                    """
                ).fetchall()
            }
            self.assertTrue(
                {
                    "execution_attempts",
                    "merge_gate_records",
                    "terminal_outcomes",
                    "execution_reconcile_audit",
                }.issubset(tables)
            )
        finally:
            conn.close()

    def test_sweeper_start_is_idempotent_and_stop_joins_thread(self) -> None:
        from src.session_ops.terminal_predicate import ExecutionReconcileSweeper

        class FakeReconciler:
            def sweep(self, now: int, limit: int) -> int:
                return 0

        sweeper = ExecutionReconcileSweeper(
            FakeReconciler(),
            poll_seconds=1,
        )
        try:
            sweeper.start()
            first_thread = sweeper._thread
            sweeper.start()
            self.assertIs(sweeper._thread, first_thread)
        finally:
            sweeper.stop()

        self.assertFalse(sweeper.health_snapshot()["running"])
        sweeper.stop()

    def test_sweeper_forces_deadline_expired_attempt_failed_without_observer(self) -> None:
        import threading
        import time

        from src.session_ops.terminal_predicate import (
            ExecutionReconcileSweeper,
            ExecutionUnknownReconciler,
        )

        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "terminal.db"

            def connection_factory() -> sqlite3.Connection:
                return sqlite3.connect(
                    str(database_path),
                    isolation_level=None,
                    timeout=3,
                )

            conn = connection_factory()
            try:
                initialize_terminal_schema(conn)
                now = int(time.time())
                conn.execute(
                    """
                    INSERT INTO execution_attempts (
                        attempt_id, work_item_id, operation, state,
                        lease_token, attempt_count, unknown_since,
                        next_reconcile_at, deadline_at, created_at,
                        updated_at, resolution
                    ) VALUES (?, ?, ?, 'unknown', 0, 0, ?, ?, ?, ?, ?, NULL)
                    """,
                    (
                        "sweeper-expired-attempt",
                        "work-item-sweeper",
                        "execution.start",
                        now - 300,
                        now - 1,
                        now - 1,
                        now - 300,
                        now - 300,
                    ),
                )
            finally:
                conn.close()

            reconciler = ExecutionUnknownReconciler(connection_factory)
            sweeper = ExecutionReconcileSweeper(
                reconciler,
                poll_seconds=1,
                batch_size=10,
            )
            try:
                sweeper.start()
                deadline = time.monotonic() + 2
                while (
                    sweeper.health_snapshot()["reconciled_total"]
                    + sweeper.health_snapshot()["swept_total"] < 1
                    and time.monotonic() < deadline
                ):
                    threading.Event().wait(0.01)

                health = sweeper.health_snapshot()
                self.assertGreaterEqual(
                    health["reconciled_total"] + health["swept_total"],
                    1,
                )
                check = connection_factory()
                try:
                    row = check.execute(
                        """
                        SELECT state, resolution
                        FROM execution_attempts
                        WHERE attempt_id = ?
                        """,
                        ("sweeper-expired-attempt",),
                    ).fetchone()
                finally:
                    check.close()

                self.assertEqual(
                    row,
                    ("failed", "unobservable_deadline_exceeded"),
                )
            finally:
                sweeper.stop()

    def test_sweeper_survives_sweep_exception(self) -> None:
        import threading
        import time

        from src.session_ops.terminal_predicate import ExecutionReconcileSweeper

        class FailingReconciler:
            def claim_due(self, now, limit):
                return []
            def sweep(self, now: int, limit: int) -> int:
                raise RuntimeError("failure details must not be logged")

        sweeper = ExecutionReconcileSweeper(
            FailingReconciler(),
            poll_seconds=1,
        )
        try:
            sweeper.start()
            deadline = time.monotonic() + 2
            while (
                sweeper.health_snapshot()["consecutive_errors"] < 1
                and time.monotonic() < deadline
            ):
                threading.Event().wait(0.01)

            snapshot = sweeper.health_snapshot()
            self.assertTrue(snapshot["running"])
            self.assertGreaterEqual(snapshot["consecutive_errors"], 1)
            self.assertEqual(snapshot["last_error_category"], "RuntimeError")
        finally:
            sweeper.stop()


    def test_sweeper_reconciles_due_attempt_using_observer(self) -> None:
        import threading
        import time

        from src.session_ops.terminal_predicate import (
            ExecutionReconcileSweeper,
            ExecutionUnknownReconciler,
        )

        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "terminal.db"
            connection_factory = lambda: sqlite3.connect(
                database_path, isolation_level=None, timeout=3
            )
            now = int(time.time())
            conn = connection_factory()
            try:
                initialize_terminal_schema(conn)
                conn.execute(
                    """
                    INSERT INTO execution_attempts (
                        attempt_id, work_item_id, operation, state,
                        lease_token, attempt_count, unknown_since,
                        next_reconcile_at, deadline_at, created_at,
                        updated_at, resolution
                    ) VALUES (?, ?, ?, 'unknown', 0, 1, ?, ?, ?, ?, ?, NULL)
                    """,
                    ("due-completed", "work-item-1", "execution.start",
                     now - 10, now - 1, now + 3600, now - 10, now - 10),
                )
            finally:
                conn.close()

            sweeper = ExecutionReconcileSweeper(
                ExecutionUnknownReconciler(connection_factory),
                observer=lambda attempt_id: "completed",
                poll_seconds=1,
            )
            sweeper.start()
            try:
                deadline = time.monotonic() + 3
                while sweeper.health_snapshot()["reconciled_total"] < 1 and time.monotonic() < deadline:
                    threading.Event().wait(0.01)
                self.assertGreaterEqual(sweeper.health_snapshot()["reconciled_total"], 1)
                conn = connection_factory()
                try:
                    row = conn.execute(
                        "SELECT state FROM execution_attempts WHERE attempt_id = ?",
                        ("due-completed",),
                    ).fetchone()
                finally:
                    conn.close()
                self.assertEqual(row, ("completed",))
            finally:
                sweeper.stop()

    def test_sweeper_without_observer_leaves_due_attempt_unknown_but_advances_schedule(self) -> None:
        import threading
        import time

        from src.session_ops.terminal_predicate import (
            ExecutionReconcileSweeper,
            ExecutionUnknownReconciler,
        )

        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "terminal.db"
            connection_factory = lambda: sqlite3.connect(
                database_path, isolation_level=None, timeout=3
            )
            now = int(time.time())
            conn = connection_factory()
            try:
                initialize_terminal_schema(conn)
                conn.execute(
                    """
                    INSERT INTO execution_attempts (
                        attempt_id, work_item_id, operation, state,
                        lease_token, attempt_count, unknown_since,
                        next_reconcile_at, deadline_at, created_at,
                        updated_at, resolution
                    ) VALUES (?, ?, ?, 'unknown', 0, 1, ?, ?, ?, ?, ?, NULL)
                    """,
                    ("due-unobserved", "work-item-2", "execution.start",
                     now - 10, now - 1, now + 3600, now - 10, now - 10),
                )
            finally:
                conn.close()

            sweeper = ExecutionReconcileSweeper(
                ExecutionUnknownReconciler(connection_factory),
                poll_seconds=1,
            )
            sweeper.start()
            try:
                deadline = time.monotonic() + 3
                while sweeper.health_snapshot()["reconciled_total"] < 1 and time.monotonic() < deadline:
                    threading.Event().wait(0.01)
                self.assertGreaterEqual(sweeper.health_snapshot()["reconciled_total"], 1)
                conn = connection_factory()
                try:
                    row = conn.execute(
                        """
                        SELECT state, next_reconcile_at
                        FROM execution_attempts WHERE attempt_id = ?
                        """,
                        ("due-unobserved",),
                    ).fetchone()
                finally:
                    conn.close()
                self.assertEqual(row[0], "unknown")
                self.assertGreater(row[1], now)
            finally:
                sweeper.stop()

    def test_sweeper_observer_failure_does_not_kill_thread(self) -> None:
        import threading
        import time

        from src.session_ops.terminal_predicate import (
            ExecutionReconcileSweeper,
            ExecutionUnknownReconciler,
        )

        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "terminal.db"
            connection_factory = lambda: sqlite3.connect(
                database_path, isolation_level=None, timeout=3
            )
            now = int(time.time())
            conn = connection_factory()
            try:
                initialize_terminal_schema(conn)
                conn.execute(
                    """
                    INSERT INTO execution_attempts (
                        attempt_id, work_item_id, operation, state,
                        lease_token, attempt_count, unknown_since,
                        next_reconcile_at, deadline_at, created_at,
                        updated_at, resolution
                    ) VALUES (?, ?, ?, 'unknown', 0, 1, ?, ?, ?, ?, ?, NULL)
                    """,
                    ("due-observer-error", "work-item-3", "execution.start",
                     now - 10, now - 1, now + 3600, now - 10, now - 10),
                )
            finally:
                conn.close()

            def fail_observation(attempt_id: str) -> str | None:
                raise RuntimeError("observer unavailable")

            sweeper = ExecutionReconcileSweeper(
                ExecutionUnknownReconciler(connection_factory),
                observer=fail_observation,
                poll_seconds=1,
            )
            sweeper.start()
            try:
                deadline = time.monotonic() + 3
                while sweeper.health_snapshot()["observation_errors"] < 1 and time.monotonic() < deadline:
                    threading.Event().wait(0.01)
                health = sweeper.health_snapshot()
                self.assertTrue(health["running"])
                self.assertGreaterEqual(health["observation_errors"], 1)
                self.assertEqual(health["consecutive_errors"], 0)
            finally:
                sweeper.stop()

    def test_sweeper_handles_keyerror_and_reconcile_exception_per_attempt(self) -> None:
        from src.session_ops.terminal_predicate import ExecutionReconcileSweeper

        class MixedReconciler:
            def __init__(self) -> None:
                self.seen: list[str] = []

            def claim_due(self, now: int, limit: int) -> list[str]:
                return ["missing-id", "broken-id", "ok-id"]

            def reconcile(self, attempt_id: str, *, observed, owner: str, now: int):
                self.seen.append(attempt_id)
                if attempt_id == "missing-id":
                    raise KeyError(attempt_id)
                if attempt_id == "broken-id":
                    raise ValueError("transient reconcile failure")
                return ("completed", 1)

            def sweep(self, now: int, limit: int) -> int:
                return 2

        reconciler = MixedReconciler()
        sweeper = ExecutionReconcileSweeper(reconciler, clock=lambda: 1000.0)
        sweeper._run_sweep_cycle()

        self.assertEqual(reconciler.seen, ["missing-id", "broken-id", "ok-id"])
        snap = sweeper.health_snapshot()
        self.assertEqual(snap["reconciled_total"], 1)
        self.assertEqual(snap["reconcile_errors"], 1)
        self.assertEqual(snap["swept_total"], 2)
        self.assertEqual(snap["consecutive_errors"], 0)
        self.assertEqual(snap["last_loop_at"], 1000)

    def test_reconcile_observed_failed_and_missing_attempt_boundary(self) -> None:
        from src.session_ops.terminal_predicate import ExecutionUnknownReconciler

        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "terminal.db"
            connection_factory = lambda: sqlite3.connect(
                database_path, isolation_level=None, timeout=3
            )
            conn = connection_factory()
            try:
                initialize_terminal_schema(conn)
                conn.execute(
                    """
                    INSERT INTO execution_attempts (
                        attempt_id, work_item_id, operation, state,
                        lease_token, attempt_count, unknown_since,
                        next_reconcile_at, deadline_at, created_at,
                        updated_at, resolution
                    ) VALUES (?, ?, ?, 'unknown', 0, 0, ?, ?, ?, ?, ?, NULL)
                    """,
                    ("att-fail", "wi-fail", "execution.start", 100, 100, 500, 100, 100),
                )
            finally:
                conn.close()

            reconciler = ExecutionUnknownReconciler(connection_factory)
            with self.assertRaises(KeyError):
                reconciler.reconcile("nonexistent", observed="failed", owner="w1", now=120)

            state, token = reconciler.reconcile(
                "att-fail", observed="failed", owner="w1", now=120
            )
            self.assertEqual((state, token), ("failed", 1))


if __name__ == "__main__":
    unittest.main()
