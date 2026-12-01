"""Periodic, GET-only recovery scheduling for accepted uncertain submissions.

This module never talks to ChatGPT. It only moves eligible durable Jobs from
failed back to queued. The existing worker then performs the established
GET-only reconciliation path after revalidating the durable receipt.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import math
import os
import sqlite3
from typing import Any


logger = logging.getLogger("so-mcp.event-reconciler")

DEFAULT_RECONCILE_MAX_AGE_SECONDS = 7200.0


def _resolve_reconcile_max_age_seconds(override: float | None = None) -> float:
    """Return max age in seconds for reconciling OUTCOME_UNKNOWN jobs (<=0 disables)."""
    if override is not None:
        try:
            value = float(override)
        except (TypeError, ValueError, OverflowError):
            return DEFAULT_RECONCILE_MAX_AGE_SECONDS
        if not math.isfinite(value):
            return DEFAULT_RECONCILE_MAX_AGE_SECONDS
        return max(0.0, value)
    raw = os.environ.get("SO_MCP_RECONCILE_MAX_AGE_SECONDS", "").strip()
    if not raw:
        return DEFAULT_RECONCILE_MAX_AGE_SECONDS
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError):
        return DEFAULT_RECONCILE_MAX_AGE_SECONDS
    if not math.isfinite(value):
        return DEFAULT_RECONCILE_MAX_AGE_SECONDS
    return max(0.0, value)


class EventReconciler:
    """Requeue only fully checkpointed OUTCOME_UNKNOWN submissions."""

    def __init__(
        self,
        client: Any,
        *,
        batch_size: int = 32,
        max_age_seconds: float | None = None,
    ) -> None:
        if isinstance(batch_size, bool) or not isinstance(batch_size, int):
            raise ValueError("batch_size must be an integer")
        if not 1 <= batch_size <= 256:
            raise ValueError("batch_size must be in 1..256")
        if max_age_seconds is not None:
            if isinstance(max_age_seconds, bool) or not isinstance(
                max_age_seconds, (int, float)
            ):
                raise ValueError("max_age_seconds must be a number")
            if not math.isfinite(float(max_age_seconds)) or float(max_age_seconds) < 0:
                raise ValueError("max_age_seconds must be >= 0")
        self.client = client
        self.batch_size = batch_size
        self.max_age_seconds = max_age_seconds

    @staticmethod
    def _eligible_job_ids(
        conn: sqlite3.Connection,
        limit: int,
        *,
        max_age_seconds: float | None = None,
    ) -> list[str]:
        effective_max_age = _resolve_reconcile_max_age_seconds(max_age_seconds)
        cutoff_ts: str | None = None
        if effective_max_age > 0.0:
            cutoff_ts = (
                datetime.now(timezone.utc) - timedelta(seconds=effective_max_age)
            ).isoformat(timespec="seconds").replace("+00:00", "Z")
        rows = conn.execute(
            """
            SELECT candidates.job_id
            FROM (
                SELECT j.job_id AS job_id, j.created_at AS created_at
                FROM chatgpt_jobs AS j
                JOIN chatgpt_session_create_receipts AS r
                  ON r.job_id = j.job_id
                 AND r.attempt_id = j.active_attempt_id
                WHERE j.operation = 'session.create'
                  AND j.status = 'failed'
                  AND j.outcome_unknown = 1
                  AND j.prompt_path IS NOT NULL
                  AND (? IS NULL OR j.created_at >= ?)
                  AND r.state = 'OUTCOME_UNKNOWN'
                  AND r.account IS NOT NULL
                  AND r.account != ''
                  AND r.user_message_id IS NOT NULL
                  AND r.user_message_id != ''
                  AND r.submitted_at IS NOT NULL
                  AND r.submitted_at != ''
                  AND r.http_status = 200

                UNION ALL

                SELECT j.job_id AS job_id, j.created_at AS created_at
                FROM chatgpt_jobs AS j
                JOIN chatgpt_work_item_attempts AS a
                  ON a.job_id = j.job_id
                JOIN chatgpt_work_item_submit_receipts AS r
                  ON r.job_id = j.job_id
                 AND r.attempt_id = a.attempt_id
                WHERE j.operation = 'work_item.submit.v1'
                  AND j.status = 'failed'
                  AND j.outcome_unknown = 1
                  AND j.prompt_path IS NOT NULL
                  AND (? IS NULL OR j.created_at >= ?)
                  AND r.state = 'OUTCOME_UNKNOWN'
                  AND r.account IS NOT NULL
                  AND r.account != ''
                  AND r.user_message_id IS NOT NULL
                  AND r.user_message_id != ''
                  AND r.submitted_at IS NOT NULL
                  AND r.submitted_at != ''
                  AND r.http_status = 200
                  AND r.post_started_at IS NOT NULL
            ) AS candidates
            ORDER BY candidates.created_at, candidates.job_id
            LIMIT ?
            """,
            (cutoff_ts, cutoff_ts, cutoff_ts, cutoff_ts, limit),
        ).fetchall()
        return [row["job_id"] for row in rows]

    @staticmethod
    def _requeue_if_still_eligible(
        conn: sqlite3.Connection, job_id: str
    ) -> bool:
        changed = conn.execute(
            """
            UPDATE chatgpt_jobs
               SET status = 'queued',
                   phase = 'submitting',
                   started_at = NULL,
                   completed_at = NULL,
                   error_json = NULL,
                   outcome_unknown = 0
             WHERE job_id = ?
               AND status = 'failed'
               AND outcome_unknown = 1
               AND (
                    (
                        operation = 'session.create'
                        AND EXISTS (
                            SELECT 1
                            FROM chatgpt_session_create_receipts AS r
                            WHERE r.job_id = chatgpt_jobs.job_id
                              AND r.attempt_id = chatgpt_jobs.active_attempt_id
                              AND r.state = 'OUTCOME_UNKNOWN'
                              AND r.account IS NOT NULL AND r.account != ''
                              AND r.user_message_id IS NOT NULL
                              AND r.user_message_id != ''
                              AND r.submitted_at IS NOT NULL
                              AND r.submitted_at != ''
                              AND r.http_status = 200
                        )
                    )
                    OR
                    (
                        operation = 'work_item.submit.v1'
                        AND EXISTS (
                            SELECT 1
                            FROM chatgpt_work_item_submit_receipts AS r
                            JOIN chatgpt_work_item_attempts AS a
                              ON a.attempt_id = r.attempt_id
                             AND a.job_id = r.job_id
                            WHERE r.job_id = chatgpt_jobs.job_id
                              AND r.state = 'OUTCOME_UNKNOWN'
                              AND r.account IS NOT NULL AND r.account != ''
                              AND r.user_message_id IS NOT NULL
                              AND r.user_message_id != ''
                              AND r.submitted_at IS NOT NULL
                              AND r.submitted_at != ''
                              AND r.http_status = 200
                              AND r.post_started_at IS NOT NULL
                        )
                    )
               )
            """,
            (job_id,),
        )
        return changed.rowcount == 1

    def reconcile_pending(self) -> int:
        """Requeue a bounded batch, then submit workers only after commit.

        A failed executor submission leaves the durable Job queued. Existing
        startup recovery is responsible for submitting it after a restart.
        """
        client = self.client
        job_ids: list[str] = []
        conn = None
        try:
            with client._db_lock:
                conn = client._connect()
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    candidates = self._eligible_job_ids(
                        conn,
                        self.batch_size,
                        max_age_seconds=self.max_age_seconds,
                    )
                    for job_id in candidates:
                        if self._requeue_if_still_eligible(conn, job_id):
                            job_ids.append(job_id)
                    conn.commit()
                except BaseException:
                    conn.rollback()
                    raise
                finally:
                    conn.close()
                    conn = None
        except sqlite3.OperationalError as exc:
            message = str(exc).lower()
            if "locked" in message or "busy" in message:
                logger.info("B3 reconciliation deferred because SQLite is busy")
                return 0
            raise

        # The durable state transition is complete before any executor call.
        for job_id in job_ids:
            try:
                client._executor.submit(client._execute_job, job_id)
            except Exception:
                logger.exception(
                    "B3 queued Job remains durable after executor submission failure: %s",
                    job_id,
                )
        if job_ids:
            notify = getattr(client, "_notify_job_waiters", None)
            if callable(notify):
                try:
                    notify()
                except Exception:
                    logger.exception("B3 waiter notification failed after commit")
        return len(job_ids)
