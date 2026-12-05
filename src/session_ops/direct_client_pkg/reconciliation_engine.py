"""Domain mixin: reconciliation_engine."""

from __future__ import annotations

from .common import *  # noqa: F401,F403


class ReconciliationEngineMixin:
    def _reconciliation_metrics_snapshot(self) -> dict:
        """Durable scheduler metrics; pending-only counts are not outstanding totals."""
        now_ts = _now()
        with self._connect() as conn:
            counts = conn.execute(
                "SELECT "
                "SUM(CASE WHEN r.state='pending' AND r.next_probe_at<=? "
                "AND j.status='running' AND j.phase='RECONCILE_PENDING' THEN 1 ELSE 0 END) AS pending_due, "
                "SUM(CASE WHEN r.state='pending' AND r.next_probe_at>? "
                "AND j.status='running' AND j.phase='RECONCILE_PENDING' THEN 1 ELSE 0 END) AS pending_not_due, "
                "SUM(CASE WHEN r.state='leased' "
                "AND j.status='running' AND j.phase='RECONCILE_PENDING' THEN 1 ELSE 0 END) AS leased, "
                "SUM(CASE WHEN r.state='outcome_unknown' THEN 1 ELSE 0 END) AS outcome_unknown, "
                "SUM(CASE WHEN r.state IN ('pending','leased') AND "
                "(j.job_id IS NULL OR j.status!='running' OR j.phase!='RECONCILE_PENDING') "
                "THEN 1 ELSE 0 END) AS orphaned, "
                "SUM(CASE WHEN r.state IN ('pending','leased') "
                "AND j.status='running' AND j.phase='RECONCILE_PENDING' THEN 1 ELSE 0 END) AS outstanding, "
                "SUM(CASE WHEN r.state IN ('pending','leased') "
                "AND j.status='running' AND j.phase='RECONCILE_PENDING' "
                "THEN r.probe_attempts ELSE 0 END) AS probe_attempts_total, "
                "MIN(CASE WHEN r.state IN ('pending','leased') "
                "AND j.status='running' AND j.phase='RECONCILE_PENDING' "
                "THEN r.submitted_at END) AS oldest_active_submitted_at "
                "FROM chatgpt_job_reconciliations r "
                "LEFT JOIN chatgpt_jobs j ON j.job_id=r.job_id",
                (now_ts, now_ts),
            ).fetchone()
            expired = conn.execute(
                "SELECT COUNT(*) AS n FROM chatgpt_reconcile_leases WHERE expires_at<=?",
                (now_ts,),
            ).fetchone()["n"]
        oldest_age = 0.0
        if counts["oldest_active_submitted_at"]:
            try:
                oldest = datetime.fromisoformat(counts["oldest_active_submitted_at"].replace("Z", "+00:00"))
                oldest_age = max(0.0, (datetime.now(timezone.utc) - oldest).total_seconds())
            except (TypeError, ValueError, OverflowError):
                oldest_age = 0.0
        return {
            "pending_due": int(counts["pending_due"] or 0),
            "pending_not_due": int(counts["pending_not_due"] or 0),
            "leased": int(counts["leased"] or 0),
            "outcome_unknown": int(counts["outcome_unknown"] or 0),
            "orphaned": int(counts["orphaned"] or 0),
            "outstanding": int(counts["outstanding"] or 0),
            "probe_attempts_total": int(counts["probe_attempts_total"] or 0),
            "oldest_active_age_seconds": round(oldest_age, 3),
            "expired_account_leases": int(expired or 0),
        }

    def _cleanup_orphaned_reconciliations(self) -> int:
        now_ts = _now()
        updated_count = 0

        with self._db_lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                """
                SELECT
                    r.job_id,
                    r.state,
                    r.lease_holder,
                    r.lease_fencing_token,
                    j.status AS job_status
                FROM chatgpt_job_reconciliations r
                JOIN chatgpt_jobs j ON j.job_id = r.job_id
                LEFT JOIN chatgpt_reconcile_leases l
                    ON l.account_id = r.account_id
                WHERE j.status IN ('succeeded', 'failed')
                  AND (
                      r.state = 'pending'
                      OR (
                          r.state = 'leased'
                          AND (
                              l.expires_at IS NULL
                              OR l.expires_at <= ?
                          )
                      )
                  )
                LIMIT 100
                """,
                (now_ts,),
            ).fetchall()

            for row in rows:
                target_state = (
                    "completed"
                    if row["job_status"] == "succeeded"
                    else "outcome_unknown"
                )
                if row["state"] == "pending":
                    cur = conn.execute(
                        """
                        UPDATE chatgpt_job_reconciliations
                        SET state = ?,
                            lease_holder = NULL,
                            lease_fencing_token = NULL,
                            scan_state_json = NULL,
                            updated_at = ?
                        WHERE job_id = ?
                          AND state = 'pending'
                          AND EXISTS (
                              SELECT 1
                              FROM chatgpt_jobs j
                              WHERE j.job_id =
                                  chatgpt_job_reconciliations.job_id
                                AND j.status = ?
                          )
                        """,
                        (target_state, now_ts, row["job_id"], row["job_status"]),
                    )
                elif row["state"] == "leased":
                    cur = conn.execute(
                        """
                        UPDATE chatgpt_job_reconciliations
                        SET state = ?,
                            lease_holder = NULL,
                            lease_fencing_token = NULL,
                            scan_state_json = NULL,
                            updated_at = ?
                        WHERE job_id = ?
                          AND state = 'leased'
                          AND lease_holder IS ?
                          AND lease_fencing_token IS ?
                          AND EXISTS (
                              SELECT 1
                              FROM chatgpt_jobs j
                              WHERE j.job_id =
                                  chatgpt_job_reconciliations.job_id
                                AND j.status = ?
                          )
                          AND NOT EXISTS (
                              SELECT 1
                              FROM chatgpt_reconcile_leases l
                              WHERE l.account_id =
                                  chatgpt_job_reconciliations.account_id
                                AND l.expires_at > ?
                          )
                        """,
                        (
                            target_state,
                            now_ts,
                            row["job_id"],
                            row["lease_holder"],
                            row["lease_fencing_token"],
                            row["job_status"],
                            now_ts,
                        ),
                    )
                else:
                    continue

                if cur.rowcount == 1:
                    updated_count += 1

            conn.commit()

        return updated_count

    def _maybe_log_reconciliation_metrics(self, metrics: dict) -> bool:
        lock = getattr(self, "_reconcile_metrics_log_lock", None)
        if lock is None:
            lock = threading.Lock()
            try:
                self._reconcile_metrics_log_lock = lock
            except Exception:
                pass

        key = (
            metrics["pending_due"],
            metrics["pending_not_due"],
            metrics["leased"],
            metrics["outstanding"],
            metrics["outcome_unknown"],
            metrics["orphaned"],
        )
        now_mono = time.monotonic()
        with lock:
            last_at = getattr(self, "_reconcile_metrics_last_at", None)
            last_key = getattr(self, "_reconcile_metrics_last_key", None)
            if (
                last_at is not None
                and key == last_key
                and now_mono - last_at < 60.0
            ):
                return False

            logger.info(
                "chatgpt_reconciliation_metrics pending_due=%d pending_not_due=%d leased=%d "
                "outstanding=%d outcome_unknown=%d orphaned=%d probe_attempts_total=%d "
                "oldest_active_age_seconds=%.3f expired_account_leases=%d",
                metrics["pending_due"],
                metrics["pending_not_due"],
                metrics["leased"],
                metrics["outstanding"],
                metrics["outcome_unknown"],
                metrics["orphaned"],
                metrics["probe_attempts_total"],
                metrics["oldest_active_age_seconds"],
                metrics["expired_account_leases"],
            )
            self._reconcile_metrics_last_at = now_mono
            self._reconcile_metrics_last_key = key
            return True

    def _release_cooldown_deferred_reconciliation(
        self, lease, row: dict, job: dict | None = None
    ) -> None:
        job_id = row["job_id"]
        try:
            submitted = datetime.fromisoformat(
                str(row["submitted_at"]).replace("Z", "+00:00")
            )
            age = max(
                0.0,
                (datetime.now(timezone.utc) - submitted).total_seconds(),
            )
        except (TypeError, ValueError, OverflowError, AttributeError):
            age = _facade_attr("reconcile_max_age_seconds", reconcile_max_age_seconds)()

        if age >= _facade_attr("reconcile_max_age_seconds", reconcile_max_age_seconds)():
            if job is None:
                with self._db_lock, self._connect() as conn:
                    fetched = conn.execute(
                        "SELECT * FROM chatgpt_jobs WHERE job_id = ?",
                        (job_id,),
                    ).fetchone()
                    job = dict(fetched) if fetched is not None else None

            if job is None or job["status"] != "running":
                return
            if not self._reconciliation_claim_valid(lease, job_id):
                return

            self._record_job_failure_with_busy_retry(
                job_id,
                "OUTCOME_UNKNOWN",
                unknown=True,
                attempt_id=(
                    job.get("active_attempt_id")
                    if row["operation"] == "session.create"
                    else None
                ),
                pre_commit_guard=lambda: self._reconciliation_claim_valid(
                    lease, job_id
                ),
                reconciliation_lease=lease,
                reconciliation_attempts=int(row["probe_attempts"] or 0),
                reconciliation_error=(
                    "reconciliation age exhausted during upstream cooldown"
                ),
            )
            self._notify_events_dispatcher()
            self._notify_job_waiters()
            return

        cooldown_until = self._get_harvest_cooldown_until(row["account_id"])
        target_epoch = max(time.time(), cooldown_until) + max(
            0.0, float(self._jitter_fn(0.5, 3.0))
        )
        candidate_next_probe = self._format_harvest_after(target_epoch)
        next_probe_at = candidate_next_probe

        existing_next_probe_at = row.get("next_probe_at")
        if existing_next_probe_at:
            try:
                existing = datetime.fromisoformat(
                    str(existing_next_probe_at).replace("Z", "+00:00")
                )
                existing_epoch = existing.timestamp()
                if existing_epoch > target_epoch:
                    next_probe_at = existing_next_probe_at
            except (TypeError, ValueError, OverflowError):
                pass

        now_ts = _now()
        with self._db_lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not self._reconciliation_claim_valid(lease, job_id):
                conn.rollback()
                return

            cur = conn.execute(
                """
                UPDATE chatgpt_job_reconciliations
                SET state = 'pending',
                    next_probe_at = ?,
                    lease_holder = NULL,
                    lease_fencing_token = NULL,
                    updated_at = ?
                WHERE job_id = ?
                  AND state = 'leased'
                  AND lease_holder = ?
                  AND lease_fencing_token = ?
                  AND EXISTS (
                      SELECT 1
                      FROM chatgpt_reconcile_leases l
                      WHERE l.account_id =
                            chatgpt_job_reconciliations.account_id
                        AND l.lease_holder = ?
                        AND l.fencing_token = ?
                        AND l.expires_at > ?
                  )
                """,
                (
                    next_probe_at,
                    now_ts,
                    job_id,
                    lease.holder,
                    lease.fencing_token,
                    lease.holder,
                    lease.fencing_token,
                    now_ts,
                ),
            )
            if cur.rowcount != 1:
                conn.rollback()
                return
            conn.commit()

    def _dispatch_due_reconciliations(self) -> int:
        """Dispatch bounded, account-isolated workers for durable due rows."""
        if self._closed:
            return 0
        self._cleanup_orphaned_reconciliations()
        metrics = self._reconciliation_metrics_snapshot()
        self._maybe_log_reconciliation_metrics(metrics)
        now_ts = _now()
        with self._db_lock, self._connect() as conn:
            accounts = conn.execute(
                "SELECT DISTINCT r.account_id FROM chatgpt_job_reconciliations r "
                "JOIN chatgpt_jobs j ON j.job_id=r.job_id AND j.status='running' AND j.phase='RECONCILE_PENDING' "
                "LEFT JOIN chatgpt_reconcile_leases l ON l.account_id=r.account_id "
                "WHERE (r.state='pending' AND r.next_probe_at<=?) OR "
                "(r.state='leased' AND (l.expires_at IS NULL OR l.expires_at<=?)) "
                "ORDER BY r.account_id LIMIT 64",
                (now_ts, now_ts),
            ).fetchall()
        executor = self._get_harvest_executor()
        if executor is None:
            return 0
        submitted = 0
        for item in accounts:
            account = item["account_id"]
            with self._harvest_in_flight_lock:
                if account in self._harvest_in_flight_accounts:
                    continue
                self._harvest_in_flight_accounts.add(account)
            try:
                executor.submit(self._run_reconciliation_account, account)
                submitted += 1
            except RuntimeError:
                with self._harvest_in_flight_lock:
                    self._harvest_in_flight_accounts.discard(account)
                break
        return submitted

    def _reconciliation_claim_valid(self, lease, job_id: str) -> bool:
        if not lease.valid():
            account_hash = hashlib.sha256(lease.account_id.encode()).hexdigest()[:12]
            logger.warning("chatgpt_reconciliation_stale_fence account_hash=%s", account_hash)
            return False
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM chatgpt_job_reconciliations WHERE job_id=? AND account_id=? "
                "AND state='leased' AND lease_holder=? AND lease_fencing_token=?",
                (job_id, lease.account_id, lease.holder, lease.fencing_token),
            ).fetchone()
        if row is None:
            account_hash = hashlib.sha256(lease.account_id.encode()).hexdigest()[:12]
            logger.warning("chatgpt_reconciliation_stale_claim account_hash=%s", account_hash)
            return False
        return True

    def _run_reconciliation_account(self, account: str) -> None:
        lease = AccountReconcileLease(
            self._connect, self.runtime_dir, account,
            lock_path=self._cli.account_submit_lock_path(account) + ".lock.flock",
        )
        try:
            if not lease.acquire():
                account_hash = hashlib.sha256(account.encode()).hexdigest()[:12]
                logger.info("chatgpt_reconciliation_lease_contended account_hash=%s", account_hash)
                return
            lease.start_renewal()
            now_ts = _now()
            claimed = []
            with self._db_lock, self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                # A newer fenced lease may recover rows left leased by a dead
                # process. Its token makes every old claim permanently stale.
                conn.execute(
                    "UPDATE chatgpt_job_reconciliations SET state='pending',lease_holder=NULL,"
                    "lease_fencing_token=NULL,updated_at=? WHERE account_id=? AND state='leased' "
                    "AND (lease_holder!=? OR lease_fencing_token!=?)",
                    (now_ts, account, lease.holder, lease.fencing_token),
                )
                rows = select_fair_reconciliation_rows(
                    conn,
                    account,
                    now_ts,
                    limit=8,
                    unknown_reserved=1,
                )
                for row in rows:
                    changed = conn.execute(
                        "UPDATE chatgpt_job_reconciliations SET state='leased',lease_holder=?,"
                        "lease_fencing_token=?,updated_at=? WHERE job_id=? AND state='pending' AND next_probe_at<=?",
                        (lease.holder, lease.fencing_token, now_ts, row["job_id"], now_ts),
                    )
                    if changed.rowcount == 1:
                        claimed.append(dict(row))
                conn.commit()
            # Release only the cross-process flock. The SQLite fencing lease
            # remains alive and is renewed until lease.release() in finally.
            lease.release_flock()
            account_cooling_down = (
                self._get_harvest_cooldown_until(account) > time.time()
            )
            pacing_seconds = reconciliation_candidate_pacing_seconds(
                self._get_harvest_account_min_interval_seconds()
            )

            for index, row in enumerate(claimed):
                if self._closed or lease._stop.is_set():
                    break

                if not lease.valid():
                    break

                if (
                    account_cooling_down
                    or self._get_harvest_cooldown_until(account) > time.time()
                ):
                    self._release_cooldown_deferred_reconciliation(
                        lease, row
                    )
                    account_cooling_down = True
                    continue

                self._process_reconciliation_claim(lease, row)

                account_cooling_down = (
                    self._get_harvest_cooldown_until(account) > time.time()
                )

                # An unknown-ID probe is limited to one candidate per job.
                # Therefore, pacing must happen between jobs rather than
                # inside the candidate loop.
                #
                # Do not sleep after the final claimed row. In particular,
                # a batch of 7 known IDs followed by 1 unknown ID must not
                # pay an unnecessary trailing delay.
                is_unknown_id = not row.get("conversation_id")

                if (
                    is_unknown_id
                    and index + 1 < len(claimed)
                    and not account_cooling_down
                ):
                    deadline = time.monotonic() + pacing_seconds

                    while True:
                        if self._closed or lease._stop.is_set():
                            break

                        if not lease.valid():
                            break

                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            break

                        # Short sleep slices make shutdown and fencing
                        # loss observable without holding _db_lock.
                        self._sleep_fn(min(0.1, remaining))

                    if (
                        self._closed
                        or lease._stop.is_set()
                        or not lease.valid()
                    ):
                        break
        except Exception:
            logger.exception("chatgpt_reconcile_account_worker_error")
        finally:
            try:
                lease.release()
            except Exception:
                logger.exception("chatgpt_reconcile_lease_release_failed")
            with self._harvest_in_flight_lock:
                self._harvest_in_flight_accounts.discard(account)
            self._harvest_wakeup.set()

    def _finalize_or_reschedule_reconciliation(
        self, lease, row, job, *, probe_started, error, status, error_type,
        permanent=False,
    ) -> None:
        job_id = row["job_id"]
        attempts = int(row["probe_attempts"] or 0) + 1
        try:
            submitted = datetime.fromisoformat(
                row["submitted_at"].replace("Z", "+00:00")
            )
            age = max(
                0.0,
                (datetime.now(timezone.utc) - submitted).total_seconds(),
            )
        except (TypeError, ValueError, OverflowError, AttributeError):
            age = _facade_attr("reconcile_max_age_seconds", reconcile_max_age_seconds)()

        exhausted = (
            attempts >= _facade_attr("reconcile_max_attempts", reconcile_max_attempts)()
            or age >= _facade_attr("reconcile_max_age_seconds", reconcile_max_age_seconds)()
        )
        logger.info(
            "chatgpt_reconciliation_probe outcome=%s status=%s attempt=%d latency_seconds=%.3f error_type=%s",
            "permanent" if permanent else ("exhausted" if exhausted else "transient"),
            status if isinstance(status, int) else "none",
            attempts,
            time.monotonic() - probe_started,
            error_type,
        )

        if permanent or exhausted:
            if not self._reconciliation_claim_valid(lease, job_id):
                return
            self._record_job_failure_with_busy_retry(
                job_id,
                "OUTCOME_UNKNOWN",
                unknown=True,
                attempt_id=(
                    job.get("active_attempt_id")
                    if row["operation"] == "session.create"
                    else None
                ),
                pre_commit_guard=lambda: self._reconciliation_claim_valid(
                    lease, job_id
                ),
                reconciliation_lease=lease,
                reconciliation_attempts=attempts,
                reconciliation_error=error,
            )
            self._notify_events_dispatcher()
            self._notify_job_waiters()
        else:
            self._reschedule_reconciliation(
                lease, row, error, attempts=attempts, error_status=status
            )

    def _process_reconciliation_claim(self, lease, row: dict) -> None:
        job_id = row["job_id"]
        probe_started = time.monotonic()
        if not self._reconciliation_claim_valid(lease, job_id):
            return
        with self._connect() as conn:
            job = conn.execute("SELECT * FROM chatgpt_jobs WHERE job_id=?", (job_id,)).fetchone()
            if job is None or job["status"] != "running":
                return
            job = dict(job)
        api = None
        try:
            if row["operation"] == "session.create":
                try:
                    scan_state = (
                        json.loads(row["scan_state_json"])
                        if row.get("scan_state_json")
                        else None
                    )
                except (TypeError, ValueError):
                    scan_state = None
                result = self._reconcile_session_create(
                    job,
                    conversation_id=job.get("conversation_id"),
                    lease_guard=lambda: self._reconciliation_claim_valid(
                        lease, job_id
                    ),
                    reconcile_lease=lease,
                    account_lock_held=True,
                    scan_state=scan_state,
                )
                if isinstance(result, dict) and result.get("_cooldown_deferred"):
                    self._release_cooldown_deferred_reconciliation(lease, row, job)
                    return
                if isinstance(result, dict) and result.get("_harvest_pending"):
                    self._finalize_or_reschedule_reconciliation(
                        lease, row, job,
                        probe_started=probe_started,
                        error="upstream cooldown",
                        status=429,
                        error_type="UpstreamRateLimited",
                    )
                    return
                if isinstance(result, dict) and result.get("_scan_pending"):
                    max_age = _facade_attr(
                        "reconcile_max_age_seconds",
                        reconcile_max_age_seconds,
                    )()
                    max_attempts = _facade_attr(
                        "reconcile_max_attempts",
                        reconcile_max_attempts,
                    )()
                    next_attempts = int(row["probe_attempts"] or 0) + 1
                    try:
                        submitted = datetime.fromisoformat(
                            row["submitted_at"].replace("Z", "+00:00")
                        )
                        age = max(
                            0.0,
                            (datetime.now(timezone.utc) - submitted).total_seconds(),
                        )
                    except (TypeError, ValueError, OverflowError, AttributeError):
                        age = max_age
                    if next_attempts >= max_attempts or age >= max_age:
                        self._finalize_or_reschedule_reconciliation(
                            lease, row, job,
                            probe_started=probe_started,
                            error=(
                                "session.create candidate scan exceeded "
                                "maximum attempts"
                                if next_attempts >= max_attempts
                                else "session.create candidate scan exceeded maximum age"
                            ),
                            status=200,
                            error_type=(
                                "CandidateScanAttemptsExceeded"
                                if next_attempts >= max_attempts
                                else "CandidateScanExpired"
                            ),
                        )
                        return
                    if not self._reconciliation_claim_valid(lease, job_id):
                        return
                    next_probe_at = self._format_harvest_after(
                        time.time()
                        + reconciliation_candidate_pacing_seconds(
                            self._get_harvest_account_min_interval_seconds()
                        )
                    )
                    scan_state_json = json.dumps(
                        result["scan_state"],
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                    with self._db_lock, self._connect() as conn:
                        conn.execute("BEGIN IMMEDIATE")
                        if not self._reconciliation_claim_valid(
                            lease, job_id
                        ):
                            conn.rollback()
                            return
                        now_ts = _now()
                        updated = conn.execute(
                            """UPDATE chatgpt_job_reconciliations
                               SET state='pending',
                                   scan_state_json=?,
                                   probe_attempts=?,
                                   lease_holder=NULL,
                                   lease_fencing_token=NULL,
                                   next_probe_at=?,
                                   updated_at=?
                               WHERE job_id=?
                                 AND state='leased'
                                 AND lease_holder=?
                                 AND lease_fencing_token=?
                                 AND EXISTS (
                                     SELECT 1
                                     FROM chatgpt_reconcile_leases l
                                     WHERE l.account_id=?
                                       AND l.lease_holder=?
                                       AND l.fencing_token=?
                                       AND l.expires_at>?
                                 )""",
                            (
                                scan_state_json,
                                next_attempts,
                                next_probe_at,
                                now_ts,
                                job_id,
                                lease.holder,
                                lease.fencing_token,
                                lease.account_id,
                                lease.holder,
                                lease.fencing_token,
                                now_ts,
                            ),
                        )
                        if updated.rowcount != 1:
                            conn.rollback()
                            return
                        conn.commit()
                    self._notify_job_waiters()
                    return
                if result.get("_terminalized"):
                    logger.info("chatgpt_reconciliation_probe outcome=terminal_success latency_seconds=%.3f", time.monotonic() - probe_started)
                    return
                if not self._reconciliation_claim_valid(lease, job_id):
                    return
                with self._db_lock, self._connect() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    if not self._reconciliation_claim_valid(lease, job_id):
                        conn.rollback()
                        return
                    term_at = _now()
                    changed = conn.execute(
                        "UPDATE chatgpt_jobs SET status='succeeded',phase='completed',conversation_id=?,"
                        "resolved_account=?,result_json=?,completed_at=?,outcome_unknown=0,error_json=NULL "
                        "WHERE job_id=? AND status='running' AND active_attempt_id=?",
                        (result["conversation_id"], row["account_id"], json.dumps(result), term_at, job_id, job["active_attempt_id"]),
                    )
                    if not self._reconciliation_claim_valid(lease, job_id):
                        conn.rollback()
                        return
                    if changed.rowcount == 1:
                        conn.execute("UPDATE chatgpt_job_reconciliations SET state='completed',lease_holder=NULL,"
                                     "lease_fencing_token=NULL,scan_state_json=NULL,updated_at=? WHERE job_id=? AND state='leased' "
                                     "AND lease_holder=? AND lease_fencing_token=?",
                                     (term_at, job_id, lease.holder, lease.fencing_token))
                    conn.commit()
                if changed.rowcount == 1:
                    self._notify_events_dispatcher()
                    self._notify_job_waiters()
                    logger.info("chatgpt_reconciliation_probe outcome=terminal_success latency_seconds=%.3f", time.monotonic() - probe_started)
                return

            if row["operation"] != "work_item.submit.v1":
                self._reschedule_reconciliation(lease, row, "unsupported reconciliation operation")
                return
            with self._connect() as conn:
                context = self._work_item_attempt_context(conn, job_id, allow_post_started=True)
            if not context.get("submitted_at") or context.get("http_status") != 200:
                raise SessionOpsError("OUTCOME_UNKNOWN", "accepted WorkItem checkpoint is incomplete")
            api = self._cli.ChatGPTAPI(account=context["account"])
            evidence = self._reconcile_work_item_submit_get(
                api, context, job, account_lock_held=True,
                lease_guard=lambda: self._reconciliation_claim_valid(lease, job_id),
            )
            if not self._reconciliation_claim_valid(lease, job_id):
                return
            self.persist_work_item_submit_evidence(
                job_id, context["attempt_id"], api, evidence,
                lease_guard=lambda: self._reconciliation_claim_valid(lease, job_id),
            )
            if not self._reconciliation_claim_valid(lease, job_id):
                return
            finalized = self._finalize_work_item_job(
                job_id, lease_guard=lambda: self._reconciliation_claim_valid(lease, job_id)
            )
            if finalized is None:
                self._reschedule_reconciliation(lease, row, "WorkItem finalization pending")
                return
            self._complete_reconciliation_claim(lease, job_id)
            logger.info("chatgpt_reconciliation_probe outcome=terminal_success latency_seconds=%.3f", time.monotonic() - probe_started)
        except Exception as exc:
            status = getattr(exc, "status", None)
            permanent = status in (404, 401, 403)
            if status in (401, 403):
                self._mark_account_auth_unavailable(row["account_id"], "reconciliation GET rejected pinned account")
            if status == 429:
                retry_after = getattr(api, "last_failure_retry_after", None) if api is not None else None
                self._cooldown_bound_account_after_429(
                    row["account_id"], cooldown_seconds=retry_after
                )
            self._finalize_or_reschedule_reconciliation(
                lease, row, job,
                probe_started=probe_started,
                error=type(exc).__name__,
                status=status,
                error_type=type(exc).__name__,
                permanent=permanent,
            )
        finally:
            session = getattr(api, "session", None) if api is not None else None
            close = getattr(session, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass

    def _complete_reconciliation_claim(self, lease, job_id: str) -> None:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not self._reconciliation_claim_valid(lease, job_id):
                conn.rollback()
                return
            conn.execute("UPDATE chatgpt_job_reconciliations SET state='completed',lease_holder=NULL,"
                         "lease_fencing_token=NULL,scan_state_json=NULL,updated_at=? WHERE job_id=? AND state='leased' "
                         "AND lease_holder=? AND lease_fencing_token=?",
                         (_now(), job_id, lease.holder, lease.fencing_token))
            conn.commit()

    def _mark_reconciliation_unknown(self, lease, job_id: str, attempts: int, error: str) -> None:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not self._reconciliation_claim_valid(lease, job_id):
                conn.rollback()
                return
            conn.execute("UPDATE chatgpt_job_reconciliations SET state='outcome_unknown',probe_attempts=?,"
                         "last_error=?,lease_holder=NULL,lease_fencing_token=NULL,scan_state_json=NULL,updated_at=? "
                         "WHERE job_id=? AND state='leased' AND lease_holder=? AND lease_fencing_token=?",
                         (attempts, error, _now(), job_id, lease.holder, lease.fencing_token))
            conn.commit()
        self._notify_events_dispatcher()
        self._notify_job_waiters()

    def _reschedule_reconciliation(self, lease, row: dict, error: str, *, attempts=None, error_status=None) -> None:
        attempts = int(row["probe_attempts"] or 0) + 1 if attempts is None else attempts
        delay = reconciliation_retry_delay(
            attempts,
            error_status=error_status,
            jitter_fn=self._jitter_fn,
        )
        if error_status == 429:
            cooldown = self._get_harvest_cooldown_until(row["account_id"])
            cooldown_remaining = max(0.0, cooldown - time.time())
            delay = max(delay, cooldown_remaining)
        next_probe = self._format_harvest_after(time.time() + delay)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not self._reconciliation_claim_valid(lease, row["job_id"]):
                conn.rollback()
                return
            conn.execute("UPDATE chatgpt_job_reconciliations SET state='pending',probe_attempts=?,"
                         "next_probe_at=?,last_error=?,lease_holder=NULL,lease_fencing_token=NULL,"
                         "scan_state_json=CASE WHEN ? IN (0,429) THEN scan_state_json ELSE NULL END,updated_at=? "
                         "WHERE job_id=? AND state='leased' AND lease_holder=? AND lease_fencing_token=?",
                         (attempts, next_probe, error[:240], error_status, _now(), row["job_id"], lease.holder, lease.fencing_token))
            conn.commit()
