"""Domain mixin: job_execution."""

from __future__ import annotations

from .common import *  # noqa: F401,F403
from .gemini_dispatch import sync_chatgpt_fallback_receipt


class JobExecutionMixin:
    def _set_claim_deferred_reason(self, job_id: str, reason: str | None) -> None:
        lock = getattr(self, "_claim_deferred_lock", None)
        if lock is None:
            lock = threading.RLock()
            self._claim_deferred_lock = lock
        with lock:
            reasons = getattr(self, "_claim_deferred_reasons", None)
            if reasons is None:
                reasons = {}
                self._claim_deferred_reasons = reasons
            if reason is None:
                reasons.pop(job_id, None)
            else:
                reasons[job_id] = reason

    def _pop_claim_deferred_reason(self, job_id: str) -> str | None:
        lock = getattr(self, "_claim_deferred_lock", None)
        if lock is None:
            return None
        with lock:
            reasons = getattr(self, "_claim_deferred_reasons", None)
            if not isinstance(reasons, dict):
                return None
            return reasons.pop(job_id, None)

    def _claim_job(self, job_id):
        """Claim a job; WorkItem authority validation shares the claim transaction."""
        self._set_claim_deferred_reason(job_id, None)
        prompt_to_cleanup = None
        with self._db_lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            queued = conn.execute(
                "SELECT * FROM chatgpt_jobs WHERE job_id=? AND status='queued'",
                (job_id,),
            ).fetchone()
            if queued is None:
                conn.execute("COMMIT")
                return None

            if queued["operation"] == "session.send":
                send_attempt = conn.execute(
                    "SELECT state FROM chatgpt_session_send_attempts WHERE job_id=?",
                    (job_id,),
                ).fetchone()
                if send_attempt and send_attempt["state"] != "PREPARED":
                    # A previous worker crossed the durable dispatch boundary.
                    # Never let queued-job recovery issue another POST.
                    conn.execute(
                        "UPDATE chatgpt_session_send_attempts SET state='OUTCOME_UNKNOWN',updated_at=? "
                        "WHERE job_id=? AND state IN ('DISPATCH_ARMED','SUBMITTED')",
                        (_now(), job_id),
                    )
                    conn.execute(
                        "UPDATE chatgpt_session_send_attempts SET state='RECONCILIATION_BLOCKED',updated_at=? "
                        "WHERE job_id=? AND state='OUTCOME_UNKNOWN'",
                        (_now(), job_id),
                    )
                    conn.execute(
                        "UPDATE chatgpt_jobs SET status='failed',outcome_unknown=1,completed_at=?,error_json=? "
                        "WHERE job_id=? AND status='queued'",
                        (_now(), json.dumps({"code":"RECONCILIATION_BLOCKED","retryable":False}), job_id),
                    )
                    conn.execute("COMMIT")
                    return None
                if queued["conversation_id"]:
                    blocking = conn.execute(
                        "SELECT job_id FROM chatgpt_jobs "
                        "WHERE conversation_id=? AND operation IN ('session.send','work_item.submit.v1') "
                        "AND status='running' AND job_id!=? "
                        "ORDER BY started_at ASC, created_at ASC, job_id ASC LIMIT 1",
                        (queued["conversation_id"], job_id),
                    ).fetchone()
                    if blocking is not None:
                        conn.execute("COMMIT")
                        self._set_claim_deferred_reason(job_id, "conv_busy")
                        logger.info(
                            "chatgpt_session_send_deferred_conv_busy job_id=%s conv_id=%s blocking_job_id=%s",
                            job_id, queued["conversation_id"], blocking["job_id"],
                        )
                        return None
                if send_attempt is None:
                    conn.execute(
                        "INSERT INTO chatgpt_session_send_attempts(job_id,attempt_id,idempotency_key,state,created_at,updated_at) "
                        "VALUES(?,?,?,'PREPARED',?,?)",
                        (job_id, "ssa_" + uuid.uuid4().hex, queued["idempotency_key"], _now(), _now()),
                    )

            attempt_context = None
            if queued["operation"] == "work_item.submit.v1":
                receipt_state = conn.execute(
                    "SELECT state,submitted_at,http_status,user_message_id "
                    "FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
                    (job_id,),
                ).fetchone()
                if receipt_state and receipt_state["state"] == "EVIDENCE_DURABLE":
                    # Evidence is already durable. This is a finalize-only
                    # recovery state; never send the prompt again.
                    conn.execute(
                        "UPDATE chatgpt_jobs SET status='failed',error_json=?,"
                        "outcome_unknown=0,completed_at=? WHERE job_id=? AND status='queued'",
                        (json.dumps({"code": "FINALIZATION_PENDING", "retryable": True}), _now(), job_id),
                    )
                    conn.execute("COMMIT")
                    self._notify_events_dispatcher()
                    self._executor.submit(self._finalize_work_item_job, job_id)
                    return None
                if queued["conversation_id"]:
                    blocking = conn.execute(
                        "SELECT job_id FROM chatgpt_jobs "
                        "WHERE conversation_id=? AND operation IN ('session.send','work_item.submit.v1') "
                        "AND status='running' AND job_id!=? "
                        "ORDER BY started_at ASC, created_at ASC, job_id ASC LIMIT 1",
                        (queued["conversation_id"], job_id),
                    ).fetchone()
                    if blocking is not None:
                        conn.execute("COMMIT")
                        self._set_claim_deferred_reason(job_id, "conv_busy")
                        logger.info(
                            "chatgpt_work_item_submit_deferred_conv_busy job_id=%s conv_id=%s blocking_job_id=%s",
                            job_id, queued["conversation_id"], blocking["job_id"],
                        )
                        return None
                try:
                    # This checks Attempt ↔ Job ↔ WorkItem ↔ owner ↔ session,
                    # plus the exact prompt bytes and digest, while the same
                    # IMMEDIATE transaction excludes finish/pause/admission.
                    allow_accepted_reconcile = bool(
                        receipt_state
                        and receipt_state["state"] in ("POST_STARTED", "OUTCOME_UNKNOWN")
                        and receipt_state["submitted_at"]
                        and receipt_state["http_status"] == 200
                        and receipt_state["user_message_id"]
                    )
                    attempt_context = self._work_item_attempt_context(
                        conn, job_id, allow_post_started=allow_accepted_reconcile
                    )
                except SessionOpsError as exc:
                    # Receipt state distinguishes pre-POST validation failure
                    # from an already-started remote side effect. Preserve the
                    # prompt and block WorkItem finish when the outcome is unknown.
                    unknown = exc.code == "OUTCOME_UNKNOWN"
                    prompt_to_cleanup = None if unknown else queued["prompt_path"]
                    conn.execute(
                        "UPDATE chatgpt_jobs SET status='failed',error_json=?,"
                        "outcome_unknown=?,completed_at=? "
                        "WHERE job_id=? AND status='queued'",
                        (json.dumps({"code": exc.code, "retryable": False}),
                         int(unknown), _now(), job_id),
                    )
                    conn.execute("COMMIT")
                    self._notify_events_dispatcher()
                    row = None
                else:
                    row = None
            else:
                row = None

            if queued["operation"] != "work_item.submit.v1" or attempt_context is not None:
                claimed = conn.execute(
                    "UPDATE chatgpt_jobs SET status='running',phase='submitting',started_at=? WHERE job_id=? AND status='queued'",
                    (_now(), job_id),
                )
                if claimed.rowcount != 1:
                    conn.execute("COMMIT")
                    return None
                row = conn.execute(
                    "SELECT * FROM chatgpt_jobs WHERE job_id=? AND status='running'",
                    (job_id,),
                ).fetchone()
                conn.execute("COMMIT")
                if attempt_context is not None:
                    claimed_row = dict(row)
                    claimed_row["_work_item_attempt"] = attempt_context
                    return claimed_row
                return row
        if prompt_to_cleanup:
            if self._cleanup_prompt_file(prompt_to_cleanup):
                with self._db_lock, self._connect() as conn:
                    conn.execute(
                        "UPDATE chatgpt_jobs SET prompt_path=NULL WHERE job_id=? AND prompt_path=?",
                        (job_id, prompt_to_cleanup),
                    )
        return None

    def _cleanup_prompt_file(self, prompt_path):
        """Remove only canonical prompt files owned by this client's private directory."""
        if not isinstance(prompt_path, str) or not prompt_path:
            return False
        candidate = Path(prompt_path)
        if candidate.parent != self.prompt_dir or not re.fullmatch(r"[0-9a-f]{32}\.txt", candidate.name):
            # A path outside the private namespace is untrusted metadata, not
            # a file this client owns. Clear that stale/tampered reference
            # without ever attempting to unlink its target.
            return True
        directory_fd = None
        try:
            directory_fd = os.open(
                str(self.prompt_dir),
                os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
            )
            directory_stat = os.fstat(directory_fd)
            if (
                not stat.S_ISDIR(directory_stat.st_mode)
                or directory_stat.st_uid != os.geteuid()
                or stat.S_IMODE(directory_stat.st_mode) != 0o700
            ):
                return
            os.unlink(candidate.name, dir_fd=directory_fd)
        except FileNotFoundError:
            return True
        except OSError:
            # Never fall back to path-based unlink when directory validation fails.
            return False
        finally:
            if directory_fd is not None:
                os.close(directory_fd)
        return True

    def _execute_job(self, job_id, claim_retry=0):
        active_lock = getattr(self, "_active_job_workers_lock", None)
        if active_lock is None:
            active_lock = threading.RLock()
            self._active_job_workers_lock = active_lock
        with active_lock:
            active_workers = getattr(self, "_active_job_workers", None)
            if active_workers is None:
                active_workers = set()
                self._active_job_workers = active_workers
            active_workers.add(job_id)
        try:
            try:
                self._set_claim_deferred_reason(job_id, None)
                row = self._claim_job(job_id)
            except sqlite3.OperationalError as exc:
                message = str(exc).lower()
                if "locked" not in message and "busy" not in message:
                    raise
                retry_delays = (0.05, 0.1, 0.2)
                if claim_retry < len(retry_delays):
                    with active_lock:
                        active_workers.discard(job_id)
                    time.sleep(retry_delays[claim_retry])
                    self._executor.submit(
                        self._execute_job, job_id, claim_retry + 1
                    )
                else:
                    with active_lock:
                        active_workers.discard(job_id)
                return
            except Exception:
                with active_lock:
                    active_workers.discard(job_id)
                raise

            if row is None:
                deferred_reason = self._pop_claim_deferred_reason(job_id)
                with active_lock:
                    active_workers.discard(job_id)
                if deferred_reason == "conv_busy":
                    self._maybe_redispatch_deferred_session_send(job_id)
                return
        except BaseException:
            with active_lock:
                active_workers.discard(job_id)
            raise
        t_start = time.monotonic()
        operation = row["operation"]
        requested_account = row["requested_account"] or "auto"
        conv_id = row["conversation_id"]
        logger.info(
            "chatgpt_job_started job_id=%s op=%s requested_account=%s conv_id=%s",
            job_id, operation, requested_account, conv_id or "-",
        )
        try:
            if row["operation"] == "work_item.submit.v1":
                # The authenticated private v1 work_item.submit MCP admission
                # tool is registered in mcp_server and reaches this worker only
                # after durable Attempt admission. Production activation remains gated.
                result = self._run_work_item_submit(row)
            elif row["operation"] == "session.create":
                with self._connect() as conn:
                    has_health = (
                        conn.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chatgpt_account_health'"
                        ).fetchone()
                        is not None
                    )
                    if has_health:
                        create_receipt = conn.execute(
                            "SELECT r.account,r.state,r.submitted_at,r.http_status,r.user_message_id,h.state AS health_state "
                            "FROM chatgpt_session_create_receipts r "
                            "LEFT JOIN chatgpt_account_health h ON h.account=r.account "
                            "WHERE r.job_id=? AND r.attempt_id=?",
                            (job_id, row["active_attempt_id"]),
                        ).fetchone()
                    else:
                        create_receipt = conn.execute(
                            "SELECT account,state,submitted_at,http_status,user_message_id,NULL AS health_state "
                            "FROM chatgpt_session_create_receipts WHERE job_id=? AND attempt_id=?",
                            (job_id, row["active_attempt_id"]),
                        ).fetchone()
                if (
                    create_receipt
                    and create_receipt["state"] in ("SUBMITTED", "OUTCOME_UNKNOWN")
                    and create_receipt["submitted_at"]
                    and create_receipt["http_status"] == 200
                    and create_receipt["user_message_id"]
                ):
                    if create_receipt["health_state"] in ("auth_unavailable", "operator_disabled"):
                        logger.warning(
                            "chatgpt_create_reconcile_skipped_auth_blocked job_id=%s account=%s health_state=%s",
                            job_id,
                            create_receipt["account"],
                            create_receipt["health_state"],
                        )
                        raise SessionOpsError(
                            "OUTCOME_UNKNOWN",
                            f"session.create reconciliation skipped: account {create_receipt['account']} is {create_receipt['health_state']}",
                            retryable=False,
                            status=401,
                        )
                    result = self._reconcile_session_create(row)
                else:
                    result = self._run_operation(row)
            else:
                result = self._run_operation(row)
            if row["operation"] in ("work_item.submit.v1", "session.create") and isinstance(result, dict) and result.get("_reconcile_pending"):
                # The HTTP-200 checkpoint and pending reconciliation row were
                # committed in the response-header callback. Release this
                # submit worker now; a separate GET-only worker owns the rest.
                self._harvest_wakeup.set()
                return
            if row["operation"] == "session.send":
                with self._connect() as conn:
                    attempt = conn.execute(
                        "SELECT state FROM chatgpt_session_send_attempts WHERE job_id=?", (job_id,)
                    ).fetchone()
                if attempt and attempt["state"] == "DISPATCH_ARMED":
                    self._set_session_send_attempt_state(
                        job_id, "SUBMITTED" if isinstance(result, dict) and result.get("_harvest_pending") else "FINALIZED"
                    )
            if row["operation"] == "work_item.submit.v1":
                # The WorkItem finalizer owns the only success commit. The
                # generic worker must never publish a second, non-atomic one.
                with self._connect() as conn:
                    state = conn.execute(
                        "SELECT status, conversation_id FROM chatgpt_jobs WHERE job_id=?",
                        (job_id,),
                    ).fetchone()
                if state is None or state["status"] not in ("succeeded", "failed"):
                    raise SessionOpsError("FINALIZATION_PENDING", "WorkItem finalizer did not commit a terminal Job")
                wake_conv_id = state["conversation_id"] or row["conversation_id"]
                if wake_conv_id:
                    self._dispatch_next_queued_session_send(wake_conv_id)
            elif isinstance(result, dict) and result.get("_harvest_pending"):
                ack_conv_id = result["conversation_id"]
                ack_account = result["account"]
                ack_user_message_id = result.get("user_message_id")
                now_ts = _now()
                now_epoch = time.time()
                harvest_override = result.get("_harvest_after")
                cooldown_until = 0.0 if harvest_override else self._get_harvest_cooldown_until(ack_account)
                if harvest_override:
                    harvest_after = harvest_override
                elif cooldown_until > now_epoch:
                    harvest_after = self._format_harvest_after(
                        cooldown_until + self._jitter_fn(0.5, 3.0)
                    )
                else:
                    initial_delay = self._get_harvest_initial_delay_seconds()
                    pacing_until = self._get_harvest_pacing_until(ack_account)
                    target_epoch = max(now_epoch + initial_delay, pacing_until)
                    if target_epoch > now_epoch:
                        if pacing_until > now_epoch + initial_delay:
                            target_epoch += self._jitter_fn(0.2, 1.0)
                        harvest_after = self._format_harvest_after(target_epoch)
                    else:
                        harvest_after = now_ts
                if result.get("_transient_retry"):
                    with self._db_lock, self._connect() as conn:
                        cur = conn.execute(
                            """UPDATE chatgpt_jobs
                               SET phase='harvesting',
                                   conversation_id=COALESCE(?, conversation_id),
                                   resolved_account=?,
                                   user_message_id=COALESCE(?, user_message_id),
                                   submitted_at=?,
                                   harvest_after=?,
                                   harvest_attempts=COALESCE(harvest_attempts, 0) + 1
                               WHERE job_id=?
                                 AND status='running'
                                 AND COALESCE(harvest_attempts, 0) < ?""",
                            (
                                ack_conv_id,
                                ack_account,
                                ack_user_message_id,
                                now_ts,
                                harvest_after,
                                job_id,
                                CHATGPT_CREATE_RECONCILE_TRANSIENT_MAX_ATTEMPTS,
                            ),
                        )
                    if cur.rowcount == 0:
                        self._record_job_failure_with_busy_retry(
                            job_id,
                            "OUTCOME_UNKNOWN",
                            unknown=True,
                            retryable=False,
                            attempt_id=(
                                row["active_attempt_id"]
                                if row["operation"] == "session.create"
                                else None
                            ),
                        )
                        for notify in (
                            self._notify_events_dispatcher,
                            self._notify_job_waiters,
                        ):
                            try:
                                notify()
                            except Exception:
                                logger.exception(
                                    "chatgpt_harvest_notify_error job_id=%s",
                                    job_id,
                                )
                        return
                else:
                    with self._db_lock, self._connect() as conn:
                        conn.execute(
                            """UPDATE chatgpt_jobs
                               SET phase='harvesting',
                                   conversation_id=COALESCE(?, conversation_id),
                                   resolved_account=?,
                                   user_message_id=COALESCE(?, user_message_id),
                                   submitted_at=?,
                                   harvest_after=?
                               WHERE job_id=? AND status='running'""",
                            (ack_conv_id, ack_account, ack_user_message_id, now_ts, harvest_after, job_id),
                        )
                self._harvest_wakeup.set()
                logger.info(
                    "chatgpt_job_submitted_for_harvest job_id=%s op=%s account=%s conv_id=%s",
                    job_id, row["operation"], ack_account, ack_conv_id,
                )
            else:
                harvest_reply = result.pop("_harvest_reply", None) if isinstance(result, dict) else None
                fallback_archive_size = result.get("archive_size") if isinstance(result, dict) else None
                if isinstance(result, dict) and isinstance(harvest_reply, str) and harvest_reply:
                    archive_path, reply_sha = self._write_reply_archive(job_id, harvest_reply)
                    result.setdefault("response_chars", len(harvest_reply))
                    result.setdefault("reply_sha256", reply_sha)
                    result.setdefault("reply_state", "captured")
                    result.setdefault(
                        "reply_source",
                        "gemini_bridge" if result.get("provider") == "gemini" else "upstream_cli",
                    )
                    result.setdefault("receipt_durable", True)
                    result.setdefault("archive_durable", bool(archive_path))
                    if archive_path and not result.get("archive_path"):
                        result["archive_path"] = archive_path
                        result["archive_sha256"] = reply_sha
                        if fallback_archive_size is None:
                            fallback_archive_size = len(harvest_reply.encode("utf-8"))
                with self._db_lock, self._connect() as conn:
                    term_at = _now()
                    cur = conn.execute("UPDATE chatgpt_jobs SET status='succeeded',phase='completed',conversation_id=COALESCE(?,conversation_id),resolved_account=?,result_json=?,completed_at=? WHERE job_id=? AND status='running' AND (operation!='session.create' OR active_attempt_id=?)", (result.get("conversation_id"), result.get("account"), json.dumps(result), term_at, job_id, row["active_attempt_id"]))
                    if cur.rowcount == 1:
                        sync_chatgpt_fallback_receipt(conn, job_id, status="succeeded", conversation_id=result.get("conversation_id") or row["conversation_id"], result=result, archive_size=fallback_archive_size, updated_at=term_at)
                if cur.rowcount == 1 and isinstance(harvest_reply, str):
                    try:
                        self._persist_harvest_memory(row, harvest_reply, captured_at=term_at)
                    except Exception:
                        logger.exception("chatgpt_sync_harvest_memory_persist_error job_id=%s", job_id)
                if cur.rowcount == 1 and row["operation"] == "session.send":
                    self._dispatch_next_queued_session_send(
                        result.get("conversation_id") or row["conversation_id"]
                    )
                logger.info(
                    "chatgpt_job_succeeded job_id=%s op=%s account=%s conv_id=%s",
                    job_id, row["operation"], result.get("account") or "-", result.get("conversation_id") or row["conversation_id"] or "-",
                )
        except SessionOpsError as exc:
            if row["operation"] == "session.send":
                with self._connect() as conn:
                    attempt = conn.execute(
                        "SELECT state FROM chatgpt_session_send_attempts WHERE job_id=?", (job_id,)
                    ).fetchone()
                if attempt and attempt["state"] in ("PREPARED", "DISPATCH_ARMED"):
                    next_state = "NOT_SUBMITTED" if attempt["state"] == "PREPARED" else "OUTCOME_UNKNOWN"
                    try:
                        self._set_session_send_attempt_state(job_id, next_state)
                    except Exception:
                        logger.error("session_send_attempt_checkpoint_failure job_id=%s", job_id)
            logger.warning("chatgpt_job_failed job_id=%s op=%s code=%s retryable=%s", job_id, row["operation"], exc.code, exc.retryable)
            self._record_job_failure_with_busy_retry(
                job_id,
                exc.code,
                unknown=(exc.code == "OUTCOME_UNKNOWN"),
                retryable=exc.retryable,
                attempt_id=row["active_attempt_id"] if row["operation"] == "session.create" else None,
            )
        except Exception as exc:
            if row["operation"] == "session.send":
                try:
                    with self._connect() as conn:
                        attempt = conn.execute(
                            "SELECT state FROM chatgpt_session_send_attempts WHERE job_id=?", (job_id,)
                        ).fetchone()
                    if attempt and attempt["state"] in ("PREPARED", "DISPATCH_ARMED"):
                        self._set_session_send_attempt_state(job_id, "NOT_SUBMITTED" if attempt["state"] == "PREPARED" else "OUTCOME_UNKNOWN")
                except Exception:
                    logger.error("session_send_attempt_checkpoint_failure job_id=%s", job_id)
            logger.exception("chatgpt_job_crashed job_id=%s op=%s exc_type=%s", job_id, row["operation"], type(exc).__name__)
            self._record_job_failure_with_busy_retry(job_id, "OUTCOME_UNKNOWN", unknown=True, attempt_id=row["active_attempt_id"] if row["operation"] == "session.create" else None)
        finally:
            try:
                # Job terminal triggers insert into event_outbox inside the Job
                # transaction. This hint is emitted only after the terminal
                # operation/failure helper has returned and committed; the
                # periodic scan remains the durable recovery mechanism.
                try:
                    self._notify_events_dispatcher()
                except Exception:
                    logger.warning("job_finally_notify_events_dispatcher_failed job_id=%s", job_id, exc_info=True)
                row, gemini_probe_pending = None, False
                try:
                    with self._connect() as conn:
                        r_row = conn.execute(
                            "SELECT j.prompt_path,j.operation,r.state AS receipt_state,"
                            "r.submitted_at,r.http_status,r.user_message_id,"
                            "c.state AS create_receipt_state,c.submitted_at AS create_submitted_at,"
                            "c.http_status AS create_http_status,c.user_message_id AS create_user_message_id "
                            "FROM chatgpt_jobs j LEFT JOIN chatgpt_work_item_submit_receipts r "
                            "ON r.job_id=j.job_id LEFT JOIN chatgpt_session_create_receipts c "
                            "ON c.job_id=j.job_id AND c.attempt_id=j.active_attempt_id WHERE j.job_id=?",
                            (job_id,),
                        ).fetchone()
                        if r_row and r_row["prompt_path"] and conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='channel_dispatch_receipts'").fetchone():
                            gemini_probe_pending = bool(conn.execute("SELECT 1 FROM channel_dispatch_receipts WHERE job_id=? AND resolved_provider='gemini' AND state='SUBMITTED' LIMIT 1", (job_id,)).fetchone())
                        row = r_row
                except Exception:
                    # Fail-closed: if receipt state cannot be read, never delete
                    # the private prompt file so GET-only recovery proof stays intact.
                    logger.warning("job_finally_prompt_lookup_failed job_id=%s", job_id, exc_info=True)
                accepted_recovery_pending = bool(
                    row and (
                        (
                            row["operation"] == "work_item.submit.v1"
                            and row["receipt_state"] in ("POST_STARTED", "OUTCOME_UNKNOWN")
                            and row["submitted_at"] and row["http_status"] == 200
                            and row["user_message_id"]
                        ) or (
                            row["operation"] == "session.create"
                            and row["create_receipt_state"] in ("SUBMITTED", "OUTCOME_UNKNOWN")
                            and row["create_submitted_at"] and row["create_http_status"] == 200
                            and row["create_user_message_id"]
                        ) or gemini_probe_pending
                    )
                )
                # The exact prompt is part of the recovery proof. Keep its private
                # file while an accepted remote POST is awaiting GET-only recovery;
                # deleting it here would make the next startup unable to verify the
                # original Attempt and would strand the receipt as OUTCOME_UNKNOWN.
                if (
                    row
                    and row["prompt_path"]
                    and not accepted_recovery_pending
                    and self._cleanup_prompt_file(row["prompt_path"])
                ):
                    try:
                        with self._connect() as conn:
                            conn.execute(
                                "UPDATE chatgpt_jobs SET prompt_path=NULL WHERE job_id=? AND prompt_path=?",
                                (job_id, row["prompt_path"]),
                            )
                    except Exception:
                        logger.warning("job_finally_prompt_path_clear_failed job_id=%s", job_id, exc_info=True)
            finally:
                active_lock = getattr(self, "_active_job_workers_lock", None)
                if active_lock is not None:
                    with active_lock:
                        getattr(self, "_active_job_workers", set()).discard(job_id)
                self._notify_job_waiters()

    def _record_job_failure(self, job_id, code, *, unknown, retryable=False, attempt_id=None, pre_commit_guard=None, reconciliation_lease=None, reconciliation_attempts=None, reconciliation_error=None):
        """Commit Job failure and WorkItem receipt outcome in one transaction."""
        dispatch_conv_id = None
        with self._db_lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if reconciliation_lease is not None:
                lease = reconciliation_lease
                lease_row = conn.execute("SELECT 1 FROM chatgpt_reconcile_leases WHERE account_id=? AND lease_holder=? AND fencing_token=? AND expires_at>?",
                                         (lease.account_id, lease.holder, lease.fencing_token, _now())).fetchone()
                claim_row = conn.execute("SELECT 1 FROM chatgpt_job_reconciliations WHERE job_id=? AND account_id=? AND state='leased' AND lease_holder=? AND lease_fencing_token=?",
                                         (job_id, lease.account_id, lease.holder, lease.fencing_token)).fetchone()
                if not lease_row or not claim_row:
                    raise SessionOpsError("OUTCOME_UNKNOWN", "stale reconciliation fencing token before failure finalization")
            if pre_commit_guard is not None and not pre_commit_guard():
                raise SessionOpsError("OUTCOME_UNKNOWN", "stale reconciliation fencing token before failure finalization")
            job = conn.execute(
                "SELECT tenant_id,principal_id,operation,status,outcome_unknown,active_attempt_id,conversation_id,resolved_account FROM chatgpt_jobs WHERE job_id=?",
                (job_id,),
            ).fetchone()
            if job is None or job["status"] != "running" or (job["operation"] == "session.create" and attempt_id is not None and job["active_attempt_id"] != attempt_id):
                # Idempotent crash repair for a legacy split commit: if the Job
                # was already failed/unknown, finish its matching reconciliation
                # row under the same current fence instead of leaving it leased.
                if reconciliation_lease is not None and job is not None and job["status"] == "failed" and bool(job["outcome_unknown"]) and job["operation"] in ("session.create", "work_item.submit.v1"):
                    changed_reconcile = conn.execute(
                        "UPDATE chatgpt_job_reconciliations SET state='outcome_unknown',probe_attempts=COALESCE(?,probe_attempts),last_error=?,lease_holder=NULL,lease_fencing_token=NULL,updated_at=? "
                        "WHERE job_id=? AND account_id=? AND state='leased' AND lease_holder=? AND lease_fencing_token=?",
                        (reconciliation_attempts, (reconciliation_error or code)[:240], _now(), job_id, reconciliation_lease.account_id, reconciliation_lease.holder, reconciliation_lease.fencing_token),
                    )
                    if changed_reconcile.rowcount == 1:
                        conn.execute("COMMIT")
                        return
                conn.execute("COMMIT")
                return
            expected_attempt = attempt_id or job["active_attempt_id"]
            outcome_unknown = bool(unknown)
            final_code = code
            final_retryable = bool(retryable)
            if job["operation"] == "session.create":
                receipt = conn.execute(
                    "SELECT state FROM chatgpt_session_create_receipts WHERE job_id=? AND attempt_id=?",
                    (job_id, expected_attempt),
                ).fetchone()
                state = receipt["state"] if receipt else None
                if state == "PREPARED":
                    conn.execute(
                        "UPDATE chatgpt_session_create_receipts SET state='NOT_SUBMITTED' WHERE job_id=? AND attempt_id=? AND state='PREPARED'",
                        (job_id, expected_attempt),
                    )
                    final_code = "NOT_SUBMITTED" if final_code == "OUTCOME_UNKNOWN" else final_code
                    outcome_unknown = False
                    # PREPARED proves that the durable before_post boundary was
                    # never crossed. Preserve the caller's authoritative
                    # pre-submit retry classification (e.g. requirements 5xx/429).
                elif state in ("POST_STARTED", "SUBMITTED", "OUTCOME_UNKNOWN"):
                    conn.execute(
                        "UPDATE chatgpt_session_create_receipts SET state='OUTCOME_UNKNOWN' "
                        "WHERE job_id=? AND attempt_id=? AND state IN ('POST_STARTED','SUBMITTED')",
                        (job_id, expected_attempt),
                    )
                    final_code = "OUTCOME_UNKNOWN"
                    outcome_unknown = True
                    final_retryable = False
            if job["operation"] == "work_item.submit.v1":
                receipt = conn.execute(
                    "SELECT state FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
                    (job_id,),
                ).fetchone()
                state = receipt["state"] if receipt else None
                if state == "EVIDENCE_DURABLE":
                    final_code = "FINALIZATION_PENDING"
                    outcome_unknown = False
                    # The remote side effect and its evidence are durable; only
                    # local finalization remains and is safe to retry.
                    final_retryable = True
                elif state in ("PREPARED", "POST_STARTED"):
                    # The durable checkpoint is the side-effect boundary.
                    # Never trust a caller-provided `unknown=False` to downgrade
                    # a post-started Attempt; only PREPARED is intrinsically safe
                    # to classify as NOT_SUBMITTED here.
                    next_state = "OUTCOME_UNKNOWN" if state == "POST_STARTED" else "NOT_SUBMITTED"
                    conn.execute(
                        "UPDATE chatgpt_work_item_submit_receipts SET state=? "
                        "WHERE job_id=? AND state=?",
                        (next_state, job_id, state),
                    )
                    if next_state == "OUTCOME_UNKNOWN":
                        if code != "COOLDOWN_PERSISTENCE_FAILED":
                            final_code = "OUTCOME_UNKNOWN"
                        outcome_unknown = True
                        final_retryable = False
                    else:
                        if final_code == "OUTCOME_UNKNOWN":
                            final_code = "NOT_SUBMITTED"
                        outcome_unknown = False
                elif state == "OUTCOME_UNKNOWN":
                    if code != "COOLDOWN_PERSISTENCE_FAILED":
                        final_code = "OUTCOME_UNKNOWN"
                    outcome_unknown = True
                    final_retryable = False
                elif state == "NOT_SUBMITTED":
                    if final_code == "OUTCOME_UNKNOWN":
                        final_code = "NOT_SUBMITTED"
                    outcome_unknown = False
                elif state in ("FINALIZED", "REJECTED"):
                    conn.execute("COMMIT")
                    return
                else:
                    final_code = "OUTCOME_UNKNOWN"
                    outcome_unknown = True
                    final_retryable = False
            final_retryable = bool(final_retryable and not outcome_unknown)
            fail_at = _now()
            cur = conn.execute(
                "UPDATE chatgpt_jobs SET status='failed',phase='completed',error_json=?,outcome_unknown=?,completed_at=? "
                "WHERE job_id=? AND status='running'",
                (json.dumps({"code": final_code, "retryable": final_retryable}), int(outcome_unknown), fail_at, job_id),
            )
            if cur.rowcount == 1:
                sync_chatgpt_fallback_receipt(conn, job_id, status="failed", outcome_unknown=bool(outcome_unknown), updated_at=fail_at)
            if reconciliation_lease is not None and outcome_unknown:
                lease = reconciliation_lease
                changed_reconcile = conn.execute(
                    "UPDATE chatgpt_job_reconciliations SET state='outcome_unknown',probe_attempts=COALESCE(?,probe_attempts),last_error=?,lease_holder=NULL,lease_fencing_token=NULL,updated_at=? "
                    "WHERE job_id=? AND account_id=? AND state='leased' AND lease_holder=? AND lease_fencing_token=?",
                    (reconciliation_attempts, (reconciliation_error or code)[:240], fail_at, job_id, lease.account_id, lease.holder, lease.fencing_token),
                )
                if changed_reconcile.rowcount != 1:
                    raise SessionOpsError("OUTCOME_UNKNOWN", "reconciliation claim changed during failure finalization")
            if pre_commit_guard is not None and not pre_commit_guard():
                raise SessionOpsError("OUTCOME_UNKNOWN", "stale reconciliation fencing token before failure commit")
            conn.execute("COMMIT")
            if cur.rowcount == 1:
                self._notify_job_waiters()
                if job["operation"] in ("session.send", "work_item.submit.v1") and job["conversation_id"]:
                    dispatch_conv_id = job["conversation_id"]
        if dispatch_conv_id:
            self._dispatch_next_queued_session_send(dispatch_conv_id)

    def _record_job_failure_with_busy_retry(
        self, job_id, code, *, unknown, retryable=False, attempt_id=None, pre_commit_guard=None,
        reconciliation_lease=None, reconciliation_attempts=None, reconciliation_error=None
    ):
        """Retry a terminal failure transaction on transient SQLite contention."""
        delays = (0.025, 0.05, 0.1, 0.2, 0.4)
        for attempt in range(len(delays) + 1):
            try:
                return self._record_job_failure(
                    job_id,
                    code,
                    unknown=unknown,
                    retryable=retryable,
                    attempt_id=attempt_id,
                    pre_commit_guard=pre_commit_guard,
                    reconciliation_lease=reconciliation_lease,
                    reconciliation_attempts=reconciliation_attempts,
                    reconciliation_error=reconciliation_error,
                )
            except sqlite3.OperationalError as exc:
                message = str(exc).lower()
                if "locked" not in message and "busy" not in message:
                    raise
                if attempt == len(delays):
                    raise
                time.sleep(delays[attempt])

    def _sweep_stuck_submitting_jobs(self, now_epoch=None):
        """Recover stale submitting jobs, preserving receipt uncertainty."""
        active_lock = getattr(self, "_active_job_workers_lock", None)
        if active_lock is None:
            active_lock = threading.RLock()
            self._active_job_workers_lock = active_lock

        if not hasattr(self, "_active_job_workers"):
            self._active_job_workers = set()

        timeout = max(
            1.0,
            float(getattr(self, "submitting_timeout_seconds", 180.0)),
        )
        cutoff_epoch = (
            float(now_epoch) if now_epoch is not None else time.time()
        ) - timeout
        cutoff = datetime.fromtimestamp(
            cutoff_epoch, tz=timezone.utc
        ).strftime("%Y-%m-%dT%H:%M:%SZ")

        delays = (0.025, 0.05, 0.1, 0.2, 0.4)
        rows = None

        for attempt in range(len(delays) + 1):
            try:
                with self._db_lock, self._connect() as conn:
                    rows = conn.execute(
                        """SELECT job_id, operation, active_attempt_id
                           FROM chatgpt_jobs
                           WHERE status='running' AND phase='submitting'
                             AND started_at IS NOT NULL AND started_at <= ?
                           ORDER BY started_at ASC""",
                        (cutoff,),
                    ).fetchall()
                break
            except sqlite3.OperationalError as exc:
                message = str(exc).lower()
                if "locked" not in message and "busy" not in message:
                    raise
                if attempt >= len(delays):
                    logger.warning("chatgpt_stuck_job_sweep_busy")
                    return 0
                time.sleep(delays[attempt])

        recovered = 0
        for row in rows or []:
            job_id = row["job_id"]
            with active_lock:
                if job_id in getattr(self, "_active_job_workers", set()):
                    continue
                is_session_create = row["operation"] == "session.create"
                try:
                    self._record_job_failure_with_busy_retry(
                        job_id,
                        (
                            "DEPENDENCY_UNAVAILABLE"
                            if is_session_create
                            else "OUTCOME_UNKNOWN"
                        ),
                        unknown=not is_session_create,
                        retryable=is_session_create,
                        attempt_id=(
                            row["active_attempt_id"]
                            if is_session_create
                            else None
                        ),
                    )
                    recovered += 1
                except sqlite3.OperationalError:
                    logger.warning(
                        "chatgpt_stuck_job_recovery_busy job_id=%s",
                        job_id,
                    )
        return recovered
