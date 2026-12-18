"""Domain mixin: job_queue_recovery."""

from __future__ import annotations

from .common import *  # noqa: F401,F403


class JobQueueRecoveryMixin:
    def _notify_job_waiters(self) -> None:
        waiters = getattr(self, "_job_waiters", None)
        if waiters is not None:
            with waiters:
                waiters.notify_all()

    def _recover_queued_jobs(self):
        """Resubmit durable jobs accepted before the previous process stopped."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT job_id FROM chatgpt_jobs WHERE status='queued' ORDER BY created_at, job_id"
            ).fetchall()
            runnable = [r["job_id"] for r in rows if not self._gemini_is_recovery_blocked(conn, r["job_id"])]
        for job_id in runnable:
            self._executor.submit(self._execute_job, job_id)

    def _recover_finalization_jobs(self):
        """Replay only local finalization for already durable WorkItem evidence."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT r.job_id FROM chatgpt_work_item_submit_receipts r "
                "JOIN chatgpt_jobs j ON j.job_id=r.job_id "
                "WHERE r.state='EVIDENCE_DURABLE' AND j.status='failed' "
                "ORDER BY r.evidence_durable_at, r.job_id"
            ).fetchall()
        for row in rows:
            with self._connect() as conn:
                job = conn.execute(
                    "SELECT error_json FROM chatgpt_jobs WHERE job_id=?",
                    (row["job_id"],),
                ).fetchone()
            try:
                code = json.loads(job["error_json"] or "{}").get("code") if job else None
            except (TypeError, ValueError):
                code = None
            if code == "FINALIZATION_PENDING":
                self._executor.submit(self._finalize_work_item_job, row["job_id"])

    def _verify_work_item_submit_receipt_archive(self, job_id):
        with self._connect() as conn:
            row = conn.execute(
                "SELECT archive_path,archive_sha256,archive_size,state,account "
                "FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
                (job_id,),
            ).fetchone()
        if not row or row["state"] != "EVIDENCE_DURABLE":
            raise SessionOpsError("CONFLICT", "durable WorkItem evidence receipt is unavailable")
        archive_path = row["archive_path"]
        base_dir = os.path.abspath(os.fspath(
            self._cli._account_credentials_dir(row["account"], str(self.runtime_dir))
        ))
        replies_dir = os.path.join(base_dir, "replies")
        if (
            not isinstance(archive_path, str)
            or os.path.dirname(os.path.abspath(archive_path)) != replies_dir
            or not re.fullmatch(r"reply-[0-9a-f]{8}-[0-9]{6}(?:-[0-9]+)?\.md", os.path.basename(archive_path))
        ):
            raise SessionOpsError("CONFLICT", "durable WorkItem archive path is invalid")
        directory_fd = archive_fd = None
        try:
            directory_fd = os.open(
                replies_dir,
                os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
            )
            directory_stat = os.fstat(directory_fd)
            if (
                not stat.S_ISDIR(directory_stat.st_mode)
                or directory_stat.st_uid != os.geteuid()
                or stat.S_IMODE(directory_stat.st_mode) != 0o700
            ):
                raise SessionOpsError("CONFLICT", "durable WorkItem archive directory is unsafe")
            archive_fd = os.open(
                os.path.basename(archive_path),
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=directory_fd,
            )
            self._verify_archive_fd_and_digest(
                archive_fd, row["archive_size"], row["archive_sha256"]
            )
        except OSError as exc:
            raise SessionOpsError("CONFLICT", "durable WorkItem archive cannot be securely reopened") from exc
        finally:
            if archive_fd is not None:
                os.close(archive_fd)
            if directory_fd is not None:
                os.close(directory_fd)
        return True

    @staticmethod
    def _verify_archive_fd_and_digest(archive_fd: int, expected_size: int, expected_sha256: str) -> None:
        info = os.fstat(archive_fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_size != expected_size
            or info.st_size <= 0
            or info.st_size > 32 * 1024 * 1024
        ):
            raise SessionOpsError("CONFLICT", "durable WorkItem archive metadata changed")
        digest = hashlib.sha256()
        total = 0
        while True:
            chunk = os.read(archive_fd, 1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > 32 * 1024 * 1024:
                raise SessionOpsError("CONFLICT", "durable WorkItem archive exceeds the size limit")
            digest.update(chunk)
        if total != expected_size or digest.hexdigest() != expected_sha256:
            raise SessionOpsError("CONFLICT", "durable WorkItem archive digest changed")

    def _finalize_work_item_job(self, job_id, *, lease_guard=None):
        """Finalize an already durable receipt without any remote request."""
        from src.session_ops.authority import Principal, SecureWorkItemStore

        with self._connect() as conn:
            row = conn.execute(
                "SELECT a.attempt_id,a.tenant_id,a.principal_id,r.state AS receipt_state "
                "FROM chatgpt_work_item_attempts a "
                "JOIN chatgpt_work_item_submit_receipts r ON r.attempt_id=a.attempt_id "
                "WHERE r.job_id=? AND r.state IN ('EVIDENCE_DURABLE','FINALIZED','REJECTED')",
                (job_id,),
            ).fetchone()
        if row is None:
            return None
        try:
            if row["receipt_state"] == "EVIDENCE_DURABLE":
                self._verify_work_item_submit_receipt_archive(job_id)
            authority = SecureWorkItemStore(self.database_path)
            authority.initialize()
            principal = Principal(tenant_id=row["tenant_id"], principal_id=row["principal_id"])
            if lease_guard is None:
                return authority.finalize_work_item_submit(principal, job_id, row["attempt_id"])
            return authority.finalize_work_item_submit(
                principal, job_id, row["attempt_id"], pre_commit_guard=lease_guard
            )
        except Exception as exc:
            if lease_guard is not None and not lease_guard():
                raise
            if row["receipt_state"] != "EVIDENCE_DURABLE":
                raise
            with self._db_lock, self._connect() as conn:
                conn.execute(
                    "UPDATE chatgpt_jobs SET status='failed',error_json=?,outcome_unknown=0,completed_at=? "
                    "WHERE job_id=? AND status IN ('running','failed') "
                    "AND EXISTS (SELECT 1 FROM chatgpt_work_item_submit_receipts r "
                    "WHERE r.job_id=chatgpt_jobs.job_id AND r.state='EVIDENCE_DURABLE')",
                    (json.dumps({"code": "FINALIZATION_PENDING", "retryable": True,
                                 "detail": type(exc).__name__}), _now(), job_id),
                )
            return None
        finally:
            # The authority finalizer may transition the linked Job through
            # the terminal-event trigger in its own committed transaction.
            self._notify_events_dispatcher()
            with self._connect() as conn:
                term_job = conn.execute(
                    "SELECT status, conversation_id FROM chatgpt_jobs WHERE job_id=?",
                    (job_id,),
                ).fetchone()
            if term_job and term_job["status"] in ("succeeded", "failed") and term_job["conversation_id"]:
                self._dispatch_next_queued_session_send(term_job["conversation_id"])

    def _retry_not_submitted_create(
        self, conn, existing, prompt, prompt_path=None, *,
        created_prompt_paths=None,
        repository=None,
    ):
        """Append a fresh Attempt inside the caller-owned admission transaction."""
        if not conn.in_transaction:
            raise SessionOpsError(
                "CONFLICT", "session.create retry requires an active admission transaction"
            )
        if existing["operation"] != "session.create" or existing["status"] != "failed":
            return False
        try:
            failure = json.loads(existing["error_json"] or "{}")
        except (TypeError, ValueError):
            return False
        if not failure.get("retryable") or existing["outcome_unknown"]:
            return False
        prior = conn.execute(
            "SELECT state FROM chatgpt_session_create_receipts WHERE job_id=? "
            "AND attempt_id=(SELECT active_attempt_id FROM chatgpt_jobs WHERE job_id=?)",
            (existing["job_id"], existing["job_id"]),
        ).fetchone()
        if not prior or prior["state"] != "NOT_SUBMITTED":
            return False
        if repository is None:
            try:
                stored_args = json.loads(existing["arguments_json"] or "{}")
                if isinstance(stored_args, dict):
                    repository = stored_args.get("repository")
            except (KeyError, IndexError, TypeError, ValueError):
                repository = None
        created = _now()
        if prompt_path is None:
            prompt_path = self._write_prompt(
                _prepend_turn1_baseline(prompt, repository=repository)
            )
            if created_prompt_paths is not None:
                created_prompt_paths.append(prompt_path)
        attempt_id = "sca_" + uuid.uuid4().hex
        conn.execute(
            "INSERT INTO chatgpt_session_create_attempts(attempt_id,job_id,created_at) VALUES(?,?,?)",
            (attempt_id, existing["job_id"], created),
        )
        conn.execute(
            "INSERT INTO chatgpt_session_create_receipts(attempt_id,job_id,tenant_id,principal_id,requested_account,state,created_at) "
            "VALUES(?,?,?,?,?,'PREPARED',?)",
            (attempt_id, existing["job_id"], existing["tenant_id"], existing["principal_id"], existing["requested_account"], created),
        )
        pointer_update = conn.execute(
            "UPDATE chatgpt_jobs SET active_attempt_id=?,prompt_path=?,status='queued',started_at=NULL,completed_at=NULL,"
            "outcome_unknown=0,error_json=NULL WHERE job_id=? AND status='failed' AND outcome_unknown=0",
            (attempt_id, prompt_path, existing["job_id"]),
        )
        if pointer_update.rowcount != 1:
            raise SessionOpsError(
                "CONFLICT", "session.create retry could not atomically activate the new Attempt"
            )
        return True

    @staticmethod
    def _maybe_requeue_failed_send_locked(conn, existing):
        if existing["status"] != "failed" or existing["outcome_unknown"]:
            return existing
        has_receipts_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='so_event_consumer_receipts'"
        ).fetchone()
        correlated_event = bool(
            has_receipts_table
            and conn.execute(
                "SELECT 1 FROM so_event_consumer_receipts WHERE job_id=? LIMIT 1",
                (existing["job_id"],),
            ).fetchone()
        )
        send_attempt = conn.execute(
            "SELECT state FROM chatgpt_session_send_attempts WHERE job_id=?",
            (existing["job_id"],),
        ).fetchone()
        if correlated_event and send_attempt and send_attempt["state"] == "NOT_SUBMITTED":
            conn.execute(
                "UPDATE chatgpt_session_send_attempts SET state='PREPARED',updated_at=? WHERE job_id=? AND state='NOT_SUBMITTED'",
                (_now(), existing["job_id"]),
            )
            conn.execute(
                "UPDATE chatgpt_jobs SET status='queued',started_at=NULL,completed_at=NULL,error_json=NULL,outcome_unknown=0 WHERE job_id=? AND status='failed' AND outcome_unknown=0",
                (existing["job_id"],),
            )
            return conn.execute(
                "SELECT * FROM chatgpt_jobs WHERE job_id=?", (existing["job_id"],)
            ).fetchone()
        return existing

    def _reconcile_existing_job_locked(
        self, conn, existing, *, operation, payload_hash, args, created_prompt_paths
    ):
        if existing["operation"] != operation or existing["payload_hash"] != payload_hash:
            raise SessionOpsError("CONFLICT", "idempotency key was already used for a different or unverifiable request")
        if operation == "session.send":
            existing = self._maybe_requeue_failed_send_locked(conn, existing)
        elif existing["status"] == "failed" and existing["outcome_unknown"]:
            receipt = conn.execute(
                "SELECT state,submitted_at,http_status,user_message_id "
                "FROM chatgpt_session_create_receipts WHERE job_id=? "
                "AND attempt_id=(SELECT active_attempt_id FROM chatgpt_jobs "
                "WHERE job_id=chatgpt_session_create_receipts.job_id)",
                (existing["job_id"],),
            ).fetchone()
            if (
                receipt
                and receipt["state"] in ("SUBMITTED", "OUTCOME_UNKNOWN")
                and receipt["submitted_at"]
                and receipt["http_status"] == 200
                and receipt["user_message_id"]
            ):
                conn.execute(
                    "UPDATE chatgpt_jobs SET status='queued',started_at=NULL,completed_at=NULL,"
                    "outcome_unknown=0,error_json=NULL WHERE job_id=? AND status='failed' AND outcome_unknown=1",
                    (existing["job_id"],),
                )
                existing = conn.execute(
                    "SELECT * FROM chatgpt_jobs WHERE job_id=?", (existing["job_id"],)
                ).fetchone()
        if self._retry_not_submitted_create(
            conn, existing, args.get("prompt", "ping"),
            created_prompt_paths=created_prompt_paths,
            repository=args.get("repository"),
        ):
            existing = conn.execute(
                "SELECT * FROM chatgpt_jobs WHERE job_id=?", (existing["job_id"],)
            ).fetchone()
        return self._job_payload(existing)

    def _validate_enqueue_target(
        self, operation, args, *, tenant_id, principal_id, requested_account, existing_checked
    ):
        if self._gemini_allow_enqueue_without_chatgpt_account(operation, args, tenant_id=tenant_id, principal_id=principal_id, requested_account=requested_account):
            return
        if operation == "session.create":
            if not existing_checked:
                self._validate_create_account(requested_account)
            return
        conversation_id = args.get("conversation_id")
        if not conversation_id:
            raise SessionOpsError("INVALID_ARGUMENT", "conversation_id is required")
        owner = self._owner(conversation_id, tenant_id, principal_id)
        if requested_account != "auto" and requested_account != owner["account"]:
            raise SessionOpsError("CONFLICT", "requested account does not match the recorded session owner")
        if owner["account"] not in self._active_accounts():
            raise SessionOpsError("RESOURCE_EXHAUSTED", "recorded session account is currently unavailable")
        if self._get_submit_cooldown_until(owner["account"]) > time.time():
            raise SessionOpsError("RESOURCE_EXHAUSTED", f"account {owner['account']} is in submit cooldown", retryable=True)

    def _enqueue_locked(
        self, conn, *, principal_id, tenant_id, operation, arguments,
        idempotency_key, created_prompt_paths, existing_checked=False,
    ):
        """Admit one job inside the caller-owned SQLite transaction."""
        if not conn.in_transaction:
            raise SessionOpsError("CONFLICT", "locked enqueue requires an active transaction")
        if getattr(self, "_closed", False):
            raise SessionOpsError("SERVICE_UNAVAILABLE", "ChatGPT executor is shutting down")
        if operation not in ("session.create", "session.send"):
            raise SessionOpsError("INVALID_ARGUMENT", "unsupported ChatGPT operation")
        args = dict(arguments or {})
        requested_account = args.get("account", "auto")
        effective_args = dict(args)
        effective_args.setdefault("account", "auto")
        if operation == "session.create":
            effective_args.setdefault("prompt", "ping")
            if effective_args.get("repository") is None:
                effective_args.pop("repository", None)
        payload_hash = hashlib.sha256(json.dumps(
            {"operation": operation, "arguments": effective_args},
            ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        ).encode("utf-8")).hexdigest()
        # Idempotent retries return the original job even if account health has
        # changed since it was accepted. New creates are preflighted before a
        # prompt file or queued job is created.
        existing = conn.execute(
            "SELECT * FROM chatgpt_jobs WHERE tenant_id=? AND principal_id=? AND idempotency_key=?",
            (tenant_id, principal_id, idempotency_key),
        ).fetchone()
        if existing:
            return self._reconcile_existing_job_locked(
                conn,
                existing,
                operation=operation,
                payload_hash=payload_hash,
                args=args,
                created_prompt_paths=created_prompt_paths,
            )
        self._validate_enqueue_target(
            operation,
            args,
            tenant_id=tenant_id,
            principal_id=principal_id,
            requested_account=requested_account,
            existing_checked=existing_checked,
        )
        prompt = args.get("prompt", "ping" if operation == "session.create" else None)
        outstanding = conn.execute(
            "SELECT count(*) FROM chatgpt_jobs WHERE status IN ('queued','running')"
        ).fetchone()[0]
        if outstanding >= self.max_queue_size:
            raise SessionOpsError(
                "RESOURCE_EXHAUSTED",
                f"ChatGPT job queue is full ({outstanding}/{self.max_queue_size}); retry after capacity is available",
            )
        if operation == "session.create" and prompt is not None:
            prompt = _prepend_turn1_baseline(prompt, repository=args.get("repository"))
        prompt_path = self._write_prompt(prompt) if prompt is not None else None
        if prompt_path:
            created_prompt_paths.append(prompt_path)
        created = _now()
        job_id = "cgj_" + str(uuid.uuid4())
        target_channel = self._gemini_resolve_target_channel(operation, args, tenant_id=tenant_id, principal_id=principal_id)
        conn.execute(
            """INSERT INTO chatgpt_jobs(job_id,tenant_id,principal_id,operation,idempotency_key,status,
               conversation_id,requested_account,prompt_path,created_at,payload_hash,arguments_json,target_channel)
               VALUES(?,?,?,?,?,'queued',?,?,?,?,?,?,?)""",
            (job_id, tenant_id, principal_id, operation, idempotency_key,
             args.get("conversation_id"), requested_account, prompt_path, created, payload_hash,
             json.dumps(args, ensure_ascii=False, sort_keys=True), target_channel),
        )
        if operation == "session.create":
            aid = "sca_" + uuid.uuid4().hex
            conn.execute(
                "INSERT INTO chatgpt_session_create_attempts(attempt_id,job_id,created_at) VALUES(?,?,?)",
                (aid, job_id, created),
            )
            conn.execute(
                "INSERT INTO chatgpt_session_create_receipts(attempt_id,job_id,tenant_id,principal_id,requested_account,state,created_at) "
                "VALUES(?,?,?,?,?,'PREPARED',?)",
                (aid, job_id, tenant_id, principal_id, requested_account, created),
            )
            conn.execute("UPDATE chatgpt_jobs SET active_attempt_id=? WHERE job_id=?", (aid, job_id))
        return {
            "job_id": job_id, "operation": operation, "status": "queued",
            "created_at": created, "conversation_id": args.get("conversation_id"),
        }

    def _run_enqueue_transaction(self, fn, **kwargs):
        with self._db_lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                result = fn(conn, **kwargs)
                conn.commit()
                return result
            except BaseException:
                if conn.in_transaction:
                    conn.rollback()
                raise
            finally:
                conn.close()

    def _enqueue_phase1_in_tx(
        self, conn, *, principal_id, tenant_id, operation, arguments,
        idempotency_key, created_prompt_paths,
    ):
        # Additive migration for legacy databases. This must
        # happen before _enqueue_locked() inserts arguments_json.
        job_columns = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(chatgpt_jobs)")
        }
        if "arguments_json" not in job_columns:
            conn.execute(
                "ALTER TABLE chatgpt_jobs "
                "ADD COLUMN arguments_json TEXT NOT NULL DEFAULT '{}'"
            )
        existing = conn.execute(
            "SELECT 1 FROM chatgpt_jobs "
            "WHERE tenant_id=? AND principal_id=? AND idempotency_key=?",
            (tenant_id, principal_id, idempotency_key),
        ).fetchone()
        if not existing:
            return None
        return self._enqueue_locked(
            conn, principal_id=principal_id, tenant_id=tenant_id,
            operation=operation, arguments=arguments,
            idempotency_key=idempotency_key,
            created_prompt_paths=created_prompt_paths,
            existing_checked=True,
        )

    def enqueue(self, *, principal_id, tenant_id, operation, arguments, idempotency_key):
        created_prompt_paths = []
        try:
            # Phase 1: idempotency lookup under the lock. A hit must not re-run
            # account preflight, and it returns the original job unchanged.
            result = self._run_enqueue_transaction(
                self._enqueue_phase1_in_tx,
                principal_id=principal_id,
                tenant_id=tenant_id,
                operation=operation,
                arguments=arguments,
                idempotency_key=idempotency_key,
                created_prompt_paths=created_prompt_paths,
            )

            if result is None:
                # Phase 2: preflight outside _db_lock so concurrent creates can
                # reach the account check together instead of serializing on it.
                if operation == "session.create":
                    args_dict = dict(arguments or {})
                    req_acct = args_dict.get("account", "auto")
                    if not self._gemini_allow_enqueue_without_chatgpt_account(operation, args_dict, tenant_id=tenant_id, principal_id=principal_id, requested_account=req_acct):
                        self._validate_create_account(req_acct)

                # Phase 3: recheck idempotency and insert atomically. A job
                # inserted by a racing caller is returned through the normal
                # idempotent path instead of being duplicated.
                result = self._run_enqueue_transaction(
                    self._enqueue_locked,
                    principal_id=principal_id,
                    tenant_id=tenant_id,
                    operation=operation,
                    arguments=arguments,
                    idempotency_key=idempotency_key,
                    created_prompt_paths=created_prompt_paths,
                    existing_checked=True,
                )
        except BaseException:
            for path in created_prompt_paths:
                Path(path).unlink(missing_ok=True)
            raise
        if result.get("status") == "queued":
            if self._executor is not None:
                try:
                    self._executor.submit(self._execute_job, result["job_id"])
                except RuntimeError:
                    pass
            self._notify_job_waiters()
        return result

    @staticmethod
    def _canonical_uuid4(value: str, field: str) -> str:
        try:
            parsed = uuid.UUID(value)
        except (ValueError, TypeError, AttributeError) as exc:
            raise SessionOpsError("INVALID_ARGUMENT", f"{field} must be a canonical UUIDv4") from exc
        if parsed.version != 4 or str(parsed) != value:
            raise SessionOpsError("INVALID_ARGUMENT", f"{field} must be a canonical lowercase UUIDv4")
        return value

    def _dispatch_queued_work_item_job(self, job_id):
        """Best-effort in-process dispatch after the durable Job commit.

        A crash between COMMIT and submit is recovered by _recover_queued_jobs.
        Executor shutdown races leave the Job queued for the next process start;
        they must never roll back or misreport the already durable Attempt.
        """
        if self._executor is None:
            return False
        try:
            self._executor.submit(self._execute_job, job_id)
        except RuntimeError:
            return False
        return True

    def _dispatch_finalization_job(self, job_id):
        """Best-effort local-only retry for an already durable receipt."""
        if self._executor is None:
            return False
        try:
            self._executor.submit(self._finalize_work_item_job, job_id)
        except RuntimeError:
            return False
        return True

    def _dispatch_next_queued_session_send(self, conversation_id: str | None) -> int:
        """Wake up the oldest queued session.send for a newly free conversation."""
        if not conversation_id or self._closed:
            return 0
        wakeup = getattr(self, "_harvest_wakeup", None)
        if wakeup is not None:
            wakeup.set()
        if self._executor is None:
            return 0
        with self._connect() as conn:
            next_row = conn.execute(
                "SELECT j.job_id, j.requested_account, o.account AS owner_account "
                "FROM chatgpt_jobs j "
                "LEFT JOIN chatgpt_session_owners o ON o.conversation_id = j.conversation_id "
                "WHERE j.status='queued' AND j.operation IN ('session.send','work_item.submit.v1') "
                "AND j.conversation_id=? "
                "ORDER BY j.created_at ASC, j.job_id ASC LIMIT 1",
                (conversation_id,),
            ).fetchone()
            if next_row is None:
                return 0
            acct = next_row["owner_account"] or (
                next_row["requested_account"]
                if next_row["requested_account"] not in (None, "", "auto")
                else None
            )
            if acct:
                submitting_rows = conn.execute(
                    """
                    SELECT DISTINCT COALESCE(NULLIF(j.resolved_account, ''), NULLIF(o.account, ''), NULLIF(j.requested_account, '')) AS acct
                    FROM chatgpt_jobs j
                    LEFT JOIN chatgpt_session_owners o ON o.conversation_id = j.conversation_id
                    WHERE j.status = 'running' AND j.phase = 'submitting'
                    """
                ).fetchall()
                submitting_accounts = {
                    r["acct"] for r in submitting_rows
                    if r["acct"] and r["acct"] != "auto"
                }
                if acct in submitting_accounts:
                    return 0
        next_job_id = next_row["job_id"]
        active_lock = getattr(self, "_active_job_workers_lock", None)
        if active_lock is not None:
            with active_lock:
                if next_job_id in getattr(self, "_active_job_workers", set()):
                    return 0
        return 1 if self._dispatch_queued_work_item_job(next_job_id) else 0

    def _maybe_redispatch_deferred_session_send(self, job_id: str) -> None:
        """Close the claim-deferral vs. peer-completion handoff window."""
        if not job_id or self._executor is None or self._closed:
            return
        with self._connect() as conn:
            row = conn.execute(
                "SELECT conversation_id FROM chatgpt_jobs "
                "WHERE job_id=? AND status='queued' AND operation IN ('session.send','work_item.submit.v1') "
                "AND conversation_id IS NOT NULL",
                (job_id,),
            ).fetchone()
            if row is None:
                return
            blocking = conn.execute(
                "SELECT 1 FROM chatgpt_jobs "
                "WHERE conversation_id=? AND operation IN ('session.send','work_item.submit.v1') "
                "AND status='running' AND job_id!=? LIMIT 1",
                (row["conversation_id"], job_id),
            ).fetchone()
        if blocking is None:
            self._dispatch_next_queued_session_send(row["conversation_id"])

    def _dispatch_queued_jobs(self) -> int:
        if self.execution_mode != "worker" or self._executor is None or self._closed:
            return 0

        dispatched = 0
        with self._connect() as conn:
            submitting_rows = conn.execute(
                """
                SELECT DISTINCT COALESCE(NULLIF(j.resolved_account, ''), NULLIF(o.account, ''), NULLIF(j.requested_account, '')) AS acct
                FROM chatgpt_jobs j
                LEFT JOIN chatgpt_session_owners o ON o.conversation_id = j.conversation_id
                WHERE j.status = 'running' AND j.phase = 'submitting'
                """
            ).fetchall()
            submitting_accounts = {
                r["acct"] for r in submitting_rows
                if r["acct"] and r["acct"] != "auto"
            }
            busy_send_conv_rows = conn.execute(
                """
                SELECT DISTINCT conversation_id
                FROM chatgpt_jobs
                WHERE status = 'running'
                  AND operation IN ('session.send', 'work_item.submit.v1')
                  AND conversation_id IS NOT NULL
                  AND conversation_id != ''
                """
            ).fetchall()
            busy_send_convs = {r["conversation_id"] for r in busy_send_conv_rows}
            rows = conn.execute(
                """
                SELECT j.job_id, j.operation, j.conversation_id, j.requested_account, o.account AS owner_account
                FROM chatgpt_jobs j
                LEFT JOIN chatgpt_session_owners o ON o.conversation_id = j.conversation_id
                WHERE j.status = 'queued'
                  AND COALESCE(
                        NULLIF(o.account, ''),
                        CASE
                            WHEN j.requested_account IS NOT NULL
                             AND j.requested_account NOT IN ('', 'auto')
                            THEN j.requested_account
                            ELSE NULL
                        END,
                        ''
                      ) NOT IN (
                        SELECT DISTINCT COALESCE(NULLIF(s.resolved_account, ''), NULLIF(so.account, ''), NULLIF(s.requested_account, ''))
                        FROM chatgpt_jobs s
                        LEFT JOIN chatgpt_session_owners so ON so.conversation_id = s.conversation_id
                        WHERE s.status = 'running'
                          AND s.phase = 'submitting'
                          AND COALESCE(NULLIF(s.resolved_account, ''), NULLIF(so.account, ''), NULLIF(s.requested_account, '')) IS NOT NULL
                          AND COALESCE(NULLIF(s.resolved_account, ''), NULLIF(so.account, ''), NULLIF(s.requested_account, '')) NOT IN ('', 'auto')
                      )
                  AND (
                        j.operation NOT IN ('session.send', 'work_item.submit.v1')
                        OR j.conversation_id IS NULL
                        OR j.conversation_id NOT IN (
                            SELECT DISTINCT b.conversation_id FROM chatgpt_jobs b
                            WHERE b.status = 'running' AND b.operation IN ('session.send', 'work_item.submit.v1') AND b.conversation_id IS NOT NULL
                        )
                      )
                ORDER BY j.created_at, j.job_id
                LIMIT 50
                """
            ).fetchall()

        for row in rows:
            if self._closed:
                break

            job_id = row["job_id"]
            conv_id = row["conversation_id"]
            if row["operation"] in ("session.send", "work_item.submit.v1") and conv_id and conv_id in busy_send_convs:
                continue
            acct = row["owner_account"] or (
                row["requested_account"]
                if row["requested_account"] not in (None, "", "auto")
                else None
            )
            if acct and acct in submitting_accounts:
                continue
            with self._active_job_workers_lock:
                if job_id in self._active_job_workers:
                    continue

            if self._dispatch_queued_work_item_job(job_id):
                dispatched += 1
                if acct:
                    submitting_accounts.add(acct)
                if row["operation"] in ("session.send", "work_item.submit.v1") and conv_id:
                    busy_send_convs.add(conv_id)

        return dispatched
