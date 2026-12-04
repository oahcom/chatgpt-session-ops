"""Terminal execution reconciliation and evidence sweeping."""

from __future__ import annotations
import hashlib
import json
import sqlite3
from dataclasses import dataclass, replace
from typing import Callable
from src.session_ops.github_issue_ref import GitHubIssueRef

from src.session_ops.terminal_predicate_rules import (
    ACTIONS,
    ACTION_ENUM_PROOF,
    ALLOWED_GATE_TRANSITIONS,
    AbandonCommand,
    AmbiguousTerminalCommand,
    COMMAND_AUTHORITIES,
    EscalationCommand,
    InvalidMergeGateTransition,
    MERGE_REQUEST_ACTION,
    MergeAuthorization,
    MergeGateRecord,
    TerminalEvidence,
    TerminalOutcome,
    _merged_evidence_reason,
    _normalize_repository_full_name,
    _require_epoch,
    _require_issue_number,
    assert_no_merge_action,
    authorize_merge,
    evaluate,
    reject_merge,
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

__all__ = [
    'ExecutionReconcileSweeper',
    'ExecutionUnknownReconciler',
    'ReconcileResult',
    'TERMINAL_DDL',
    'initialize_terminal_schema',
    'terminal_evidence_digest',
]
