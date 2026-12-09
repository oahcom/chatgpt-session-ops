"""Domain mixin: session_create_reconciliation."""

from __future__ import annotations

from .common import *  # noqa: F401,F403


class SessionCreateReconciliationMixin:
    @staticmethod
    def _persist_session_create_receipt_conversation_id(
        conn,
        *,
        job_id: str,
        attempt_id: str,
        conversation_id: str,
    ) -> int:
        """Persist a discovered conversation ID without overwriting evidence."""
        conversation_id = canonical_conversation_id(conversation_id)
        if conversation_id is None:
            return 0
        cursor = conn.execute(
            "UPDATE chatgpt_session_create_receipts "
            "SET conversation_id=COALESCE(conversation_id,?) "
            "WHERE job_id=? AND attempt_id=? AND state='SUBMITTED' "
            "AND conversation_id IS NULL",
            (conversation_id, job_id, attempt_id),
        )
        conn.execute(
            "UPDATE chatgpt_jobs SET conversation_id="
            "COALESCE(NULLIF(conversation_id,''),?) "
            "WHERE job_id=? AND status='running' AND active_attempt_id=?",
            (conversation_id, job_id, attempt_id),
        )
        return cursor.rowcount

    def _defer_session_create_reconciliation(
        self, row, receipt, *, next_probe_at, conversation_id=None,
    ):
        """Keep non-lease create recovery inside the bounded reconciliation queue."""
        job_id = row["job_id"]
        conversation_id = canonical_conversation_id(conversation_id)
        now_ts = _now()
        next_probe_at = self._format_harvest_after(
            max(float(next_probe_at), time.time() + 5.0)
        )
        with self._db_lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            job = conn.execute(
                "SELECT status FROM chatgpt_jobs WHERE job_id=?", (job_id,)
            ).fetchone()
            existing = conn.execute(
                "SELECT state FROM chatgpt_job_reconciliations WHERE job_id=?",
                (job_id,),
            ).fetchone()
            invalid_state = (
                job is None
                or job["status"] != "running"
                or (
                    existing
                    and existing["state"] in ("completed", "outcome_unknown")
                )
            )
            if invalid_state:
                conn.execute("ROLLBACK")
            else:
                conn.execute(
                    "UPDATE chatgpt_jobs SET phase='RECONCILE_PENDING',"
                    "conversation_id=COALESCE(?,conversation_id),resolved_account=? "
                    "WHERE job_id=? AND status='running'",
                    (conversation_id, receipt["account"], job_id),
                )
                self._persist_session_create_receipt_conversation_id(
                    conn,
                    job_id=job_id,
                    attempt_id=row["active_attempt_id"],
                    conversation_id=conversation_id,
                )
                conn.execute(
                    "INSERT OR IGNORE INTO chatgpt_job_reconciliations "
                    "(job_id,account_id,user_message_id,submitted_at,http_status,"
                    "state,next_probe_at,updated_at) "
                    "VALUES(?,?,?,?,200,'pending',?,?)",
                    (job_id, receipt["account"], receipt["user_message_id"],
                     receipt["submitted_at"], next_probe_at, now_ts),
                )
                conn.execute(
                    "UPDATE chatgpt_job_reconciliations SET next_probe_at=?,updated_at=? "
                    "WHERE job_id=? AND state='pending'",
                    (next_probe_at, now_ts, job_id),
                )
                conn.execute("COMMIT")
        if invalid_state:
            raise SessionOpsError(
                "OUTCOME_UNKNOWN",
                "Terminal or non-running session-create job cannot return to RECONCILE_PENDING",
            )
        self._harvest_wakeup.set()
        return {
            "_reconcile_pending": True,
            "conversation_id": conversation_id,
            "account": receipt["account"],
        }

    def _reconcile_session_create(
        self, row, conversation_id=None, lease_guard=None,
        reconcile_lease=None, skip_submit_lock=False, account_lock_held=False,
    ):
        """Recover an accepted create through GET under the account submit lock."""
        job_id, attempt_id = row["job_id"], row["active_attempt_id"]
        initial_receipt = self._load_initial_create_receipt(job_id=job_id, attempt_id=attempt_id)
        account = initial_receipt["account"]
        row_conv_id = row["conversation_id"] if "conversation_id" in row.keys() else None
        conv_id = canonical_conversation_id(conversation_id, row_conv_id, initial_receipt["conversation_id"])
        if initial_receipt["state"] != "FINALIZED":
            deferred = self._defer_create_on_cooldown(
                row=row, receipt=initial_receipt, account=account,
                conv_id=conv_id, reconcile_lease=reconcile_lease, log_deferral=True,
            )
            if deferred is not None:
                return deferred
        state = {"api": None, "receipt": None, "rate_limit_gen": None, "conv_id": conv_id}
        lock = nullcontext() if (skip_submit_lock or account_lock_held) else self._get_account_submit_lock(account)
        try:
            with lock:
                return self._reconcile_create_locked(
                    row=row, job_id=job_id, attempt_id=attempt_id, account=account,
                    state=state, lease_guard=lease_guard, reconcile_lease=reconcile_lease,
                )
        except SessionOpsError as exc:
            if getattr(exc, "status", None) == 200 and state["rate_limit_gen"] is not None:
                self._record_harvest_incomplete_200(account, state["rate_limit_gen"])
            raise
        except Exception as exc:
            return self._handle_reconcile_exception(
                exc, row=row, job_id=job_id, account=account,
                initial_receipt=initial_receipt, state=state, reconcile_lease=reconcile_lease,
            )
        finally:
            session = getattr(state["api"], "session", None) if state["api"] is not None else None
            close = getattr(session, "close", None)
            if callable(close):
                close()

    _CREATE_RECEIPT_SQL = (
        "SELECT account,state,user_message_id,submitted_at,http_status,conversation_id,archive_path,archive_sha256,archive_size "
        "FROM chatgpt_session_create_receipts WHERE job_id=? AND attempt_id=?"
    )

    @staticmethod
    def _is_valid_create_receipt(receipt) -> bool:
        return bool(
            receipt and receipt["state"] in ("SUBMITTED", "OUTCOME_UNKNOWN", "FINALIZED")
            and receipt["submitted_at"] and receipt["http_status"] == 200
            and receipt["user_message_id"] and receipt["account"]
        )

    def _load_initial_create_receipt(self, *, job_id: str, attempt_id: str):
        with self._connect() as conn:
            receipt = conn.execute(self._CREATE_RECEIPT_SQL, (job_id, attempt_id)).fetchone()
        if not self._is_valid_create_receipt(receipt):
            raise SessionOpsError("OUTCOME_UNKNOWN", "session.create has no durable HTTP-200 recovery checkpoint")
        return receipt

    def _defer_create_on_cooldown(
        self, *, row, receipt, account: str, conv_id, reconcile_lease, log_deferral: bool,
    ):
        if not self.enable_async_harvest:
            return None
        cooldown_until = self._get_harvest_cooldown_until(account)
        if cooldown_until <= time.time():
            return None
        if log_deferral:
            logger.info(
                "chatgpt_create_reconcile_deferred job_id=%s account=%s conv_id=%s cooldown_remaining=%.1fs",
                row["job_id"], account, conv_id or "-", max(0.0, cooldown_until - time.time()),
            )
        if reconcile_lease is None:
            return self._defer_session_create_reconciliation(
                row, receipt, next_probe_at=cooldown_until, conversation_id=conv_id,
            )
        return {"_harvest_pending": True, "_cooldown_deferred": True, "conversation_id": conv_id, "account": account}

    def _load_locked_create_checkpoint(self, *, job_id: str, attempt_id: str, account: str):
        with self._connect() as conn:
            job = conn.execute("SELECT * FROM chatgpt_jobs WHERE job_id=?", (job_id,)).fetchone()
            receipt = conn.execute(self._CREATE_RECEIPT_SQL, (job_id, attempt_id)).fetchone()
        if (
            job is None or job["active_attempt_id"] != attempt_id or job["status"] != "running"
            or not self._is_valid_create_receipt(receipt) or receipt["account"] != account
        ):
            raise SessionOpsError("OUTCOME_UNKNOWN", "session.create recovery checkpoint changed before reconciliation")
        return job, receipt

    def _reconcile_probe_options(self, reconcile_fn, *, lease_guard):
        import inspect
        try:
            params = inspect.signature(reconcile_fn).parameters
        except (TypeError, ValueError):
            params = {}
        accepts_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
        pacing = reconciliation_candidate_pacing_seconds(self._get_harvest_account_min_interval_seconds())
        return {
            k: v for k, v in (("retry_429", False), ("candidate_pacing_seconds", pacing), ("lease_guard", lease_guard))
            if k in params or accepts_kw
        }

    def _probe_reconcile_create_get(
        self, *, row, job_id: str, account: str, current_job, receipt, state: dict, lease_guard, reconcile_lease,
    ):
        prompt_path = current_job["prompt_path"]
        if not prompt_path:
            raise SessionOpsError("OUTCOME_UNKNOWN", "session.create recovery prompt was not retained")
        api = self._cli.ChatGPTAPI(account=account)
        state["api"] = api
        prompt_text = self._cli.load_prompt_text(prompt_path)
        state["rate_limit_gen"] = self._get_harvest_rate_limit_generation(account)
        state["conv_id"] = canonical_conversation_id(state["conv_id"], receipt["conversation_id"])
        deferred = self._defer_create_on_cooldown(
            row=row, receipt=receipt, account=account, conv_id=state["conv_id"],
            reconcile_lease=reconcile_lease, log_deferral=False,
        )
        if deferred is not None:
            return deferred, None
        if lease_guard is not None and not lease_guard():
            raise SessionOpsError("OUTCOME_UNKNOWN", "stale reconciliation fencing token before GET")
        reconcile_fn = self._cli.reconcile_session_create
        options = self._reconcile_probe_options(reconcile_fn, lease_guard=lease_guard)
        result = reconcile_fn(
            api, prompt_path, prompt_text, receipt["user_message_id"], receipt["submitted_at"],
            conversation_id=state["conv_id"],
            archive_key=hashlib.sha256(job_id.encode("utf-8")).hexdigest()[:32],
            **options,
        )
        return None, result

    def _reconcile_create_locked(
        self, *, row, job_id: str, attempt_id: str, account: str, state: dict, lease_guard, reconcile_lease,
    ):
        current_job, receipt = self._load_locked_create_checkpoint(job_id=job_id, attempt_id=attempt_id, account=account)
        state["receipt"] = receipt
        if receipt["state"] == "FINALIZED":
            result = self._verify_finalized_create_archive(receipt, account)
        else:
            deferred, result = self._probe_reconcile_create_get(
                row=row, job_id=job_id, account=account, current_job=current_job,
                receipt=receipt, state=state, lease_guard=lease_guard, reconcile_lease=reconcile_lease,
            )
            if deferred is not None:
                return deferred
        if result.get("account") != account or canonical_conversation_id(result.get("conversation_id")) is None:
            raise SessionOpsError("OUTCOME_UNKNOWN", "session.create GET reconciliation identity mismatch")
        if lease_guard is not None and not lease_guard():
            raise SessionOpsError("OUTCOME_UNKNOWN", "stale reconciliation fencing token after GET")
        self._finalize_reconciled_create_in_db(
            job_id=job_id, attempt_id=attempt_id, account=account, current_job=current_job,
            receipt=receipt, result=result, lease_guard=lease_guard, reconcile_lease=reconcile_lease,
        )
        if state["rate_limit_gen"] is not None:
            self._record_harvest_incomplete_200(account, state["rate_limit_gen"])
        result["_terminalized"] = True
        if current_job["prompt_path"]:
            self._cleanup_prompt_file(current_job["prompt_path"])
        self._notify_events_dispatcher()
        self._notify_job_waiters()
        return result

    def _retry_reconcile_transient(self, exc, *, job_id: str, account: str, conv_id):
        with self._connect() as conn:
            db_row = conn.execute("SELECT harvest_attempts FROM chatgpt_jobs WHERE job_id=?", (job_id,)).fetchone()
        attempts = int(db_row["harvest_attempts"] or 0) if db_row is not None else 0
        if attempts >= CHATGPT_CREATE_RECONCILE_TRANSIENT_MAX_ATTEMPTS:
            return None
        logger.warning(
            "chatgpt_create_reconcile_transient_retry job_id=%s account=%s conv_id=%s status=0 attempt=%d/%d exc_type=%s detail=%s",
            job_id, account, conv_id or "-", attempts + 1, CHATGPT_CREATE_RECONCILE_TRANSIENT_MAX_ATTEMPTS, type(exc).__name__, exc,
        )
        return {"_harvest_pending": True, "_transient_retry": True, "conversation_id": conv_id, "account": account}

    def _handle_reconcile_rate_limit(self, exc, *, row, job_id: str, conv_id, target_receipt, reconcile_lease):
        rl_account = target_receipt["account"]
        cooldown_until, cooldown_s = self._record_harvest_rate_limit(rl_account, getattr(exc, "retry_after", None))
        logger.warning(
            "chatgpt_create_reconcile_rate_limited job_id=%s account=%s conv_id=%s cooldown=%.1fs defer_to_harvest=%s",
            job_id, rl_account, conv_id or "-", cooldown_s, bool(self.enable_async_harvest),
        )
        if not self.enable_async_harvest:
            return None
        if reconcile_lease is None:
            return self._defer_session_create_reconciliation(row, target_receipt, next_probe_at=cooldown_until, conversation_id=conv_id)
        return {"_harvest_pending": True, "conversation_id": conv_id, "account": rl_account}

    def _handle_reconcile_exception(
        self, exc, *, row, job_id: str, account: str, initial_receipt, state: dict, reconcile_lease,
    ):
        status, conv_id = getattr(exc, "status", None), state["conv_id"]
        if status == 200 and state["rate_limit_gen"] is not None:
            self._record_harvest_incomplete_200(account, state["rate_limit_gen"])
        if status == 401:
            self._mark_account_auth_unavailable(account, "session.create GET reconciliation upstream HTTP 401; credentials rejected")
        if type(status) is int and status == 0 and self.enable_async_harvest and reconcile_lease is None:
            retry_res = self._retry_reconcile_transient(exc, job_id=job_id, account=account, conv_id=conv_id)
            if retry_res is not None:
                return retry_res
        if status == 429:
            rl_res = self._handle_reconcile_rate_limit(
                exc, row=row, job_id=job_id, conv_id=conv_id,
                target_receipt=state["receipt"] or initial_receipt, reconcile_lease=reconcile_lease,
            )
            if rl_res is not None:
                return rl_res
        logger.warning(
            "chatgpt_create_reconcile_failed job_id=%s account=%s conv_id=%s status=%s exc_type=%s detail=%s",
            job_id, account, conv_id or "-", status, type(exc).__name__, exc,
        )
        raise SessionOpsError("OUTCOME_UNKNOWN", "session.create GET-only reconciliation failed", retryable=False, status=status) from exc

    @staticmethod
    def _hash_regular_archive_fd(fd: int):
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("archive is not a regular file")
        digest = hashlib.sha256()
        size = 0
        while True:
            chunk = os.read(fd, 1024 * 1024)
            if not chunk:
                return size, digest.hexdigest()
            size += len(chunk)
            digest.update(chunk)

    @classmethod
    def _verify_finalized_create_archive(cls, receipt, account: str):
        """Verify immutable FINALIZED archive before local recovery without a second GET."""
        archive_path = Path(receipt["archive_path"] or "")
        try:
            fd = os.open(archive_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            try:
                size, digest_hex = cls._hash_regular_archive_fd(fd)
            finally:
                os.close(fd)
        except (OSError, ValueError) as exc:
            raise SessionOpsError("OUTCOME_UNKNOWN", "FINALIZED archive evidence is unavailable") from exc
        if size != receipt["archive_size"] or digest_hex != receipt["archive_sha256"]:
            raise SessionOpsError("OUTCOME_UNKNOWN", "FINALIZED archive evidence digest mismatch")
        return {
            "account": account, "conversation_id": receipt["conversation_id"],
            "archive_path": receipt["archive_path"], "archive_sha256": receipt["archive_sha256"],
            "archive_size": receipt["archive_size"], "response_chars": 0,
            "reply_state": "archive_verified_recovery",
        }

    @staticmethod
    def _finalize_create_receipt_in_tx(conn, *, job_id, attempt_id, account, receipt, result):
        current_receipt = conn.execute(
            "SELECT state,account,user_message_id,submitted_at,http_status,conversation_id,archive_path,archive_sha256,archive_size "
            "FROM chatgpt_session_create_receipts WHERE job_id=? AND attempt_id=?",
            (job_id, attempt_id),
        ).fetchone()
        if (
            current_receipt is None
            or current_receipt["state"] not in ("SUBMITTED", "OUTCOME_UNKNOWN", "FINALIZED")
            or current_receipt["account"] != account
            or current_receipt["user_message_id"] != receipt["user_message_id"]
            or current_receipt["submitted_at"] != receipt["submitted_at"]
            or current_receipt["http_status"] != 200
        ):
            raise SessionOpsError("OUTCOME_UNKNOWN", "session.create receipt changed before finalization")
        if current_receipt["state"] == "FINALIZED":
            if any(current_receipt[k] != result[k] for k in ("conversation_id", "archive_path", "archive_sha256", "archive_size")):
                raise SessionOpsError("OUTCOME_UNKNOWN", "FINALIZED receipt evidence changed")
            return
        updated = conn.execute(
            "UPDATE chatgpt_session_create_receipts SET state='FINALIZED',conversation_id=?,archive_path=?,archive_sha256=?,archive_size=? "
            "WHERE job_id=? AND attempt_id=? AND state=? AND account=? AND user_message_id=? AND submitted_at=? AND http_status=200",
            (result["conversation_id"], result["archive_path"], result["archive_sha256"], result["archive_size"],
             job_id, attempt_id, current_receipt["state"], account, current_receipt["user_message_id"], current_receipt["submitted_at"]),
        )
        if updated.rowcount != 1:
            raise SessionOpsError("OUTCOME_UNKNOWN", "session.create receipt changed during finalization")

    def _finalize_create_job_and_owner_in_tx(self, conn, *, job_id, attempt_id, account, current_job, result, term_at):
        owner = conn.execute(
            "SELECT tenant_id,principal_id,account FROM chatgpt_session_owners WHERE conversation_id=?",
            (result["conversation_id"],),
        ).fetchone()
        if owner and (owner["tenant_id"] != current_job["tenant_id"] or owner["principal_id"] != current_job["principal_id"] or owner["account"] != account):
            raise SessionOpsError("OUTCOME_UNKNOWN", "session.create conversation ownership conflicts")
        conn.execute(
            "INSERT OR IGNORE INTO chatgpt_session_owners VALUES(?,?,?,?,?)",
            (result["conversation_id"], current_job["tenant_id"], current_job["principal_id"], account, _now()),
        )
        link_outcome = self._auto_link_work_item_locked(conn, current_job=current_job, conversation_id=result["conversation_id"], linked_at=term_at)
        if link_outcome is not None:
            result["work_item_link"] = link_outcome
        job_update = conn.execute(
            "UPDATE chatgpt_jobs SET status='succeeded',phase='completed',conversation_id=?,resolved_account=?,result_json=?,completed_at=?,outcome_unknown=0,error_json=NULL,prompt_path=NULL "
            "WHERE job_id=? AND status='running' AND active_attempt_id=?",
            (result["conversation_id"], account, json.dumps(result), term_at, job_id, attempt_id),
        )
        reply_text = result.get("reply")
        if job_update.rowcount == 1 and isinstance(reply_text, str) and reply_text:
            self._upsert_conversation_snapshot_in_conn(
                conn, conversation_id=result["conversation_id"], tenant_id=current_job["tenant_id"],
                principal_id=current_job["principal_id"], account=account,
                messages=[{"message_id": result.get("assistant_message_id") or f"reconcile-{job_id}",
                           "role": "assistant", "content": reply_text, "created_at": term_at}],
                complete=False, source="session_create_reconcile", source_job_id=job_id, captured_at=term_at,
            )
        if job_update.rowcount != 1:
            already = conn.execute("SELECT status,conversation_id FROM chatgpt_jobs WHERE job_id=?", (job_id,)).fetchone()
            if not already or already["status"] != "succeeded" or already["conversation_id"] != result["conversation_id"]:
                raise SessionOpsError("CONFLICT", "session.create Job cannot be finalized from receipt")

    @staticmethod
    def _finalize_create_lease_in_tx(conn, *, job_id, account, reconcile_lease, term_at):
        if reconcile_lease is None:
            conn.execute(
                "UPDATE chatgpt_job_reconciliations SET state='completed',lease_holder=NULL,lease_fencing_token=NULL,updated_at=? "
                "WHERE job_id=? AND state IN ('pending','leased')", (term_at, job_id),
            )
            return
        valid = conn.execute(
            "SELECT 1 FROM chatgpt_reconcile_leases WHERE account_id=? AND lease_holder=? AND fencing_token=? AND expires_at>?",
            (reconcile_lease.account_id, reconcile_lease.holder, reconcile_lease.fencing_token, _now()),
        ).fetchone()
        claim = conn.execute(
            "SELECT 1 FROM chatgpt_job_reconciliations WHERE job_id=? AND account_id=? AND state='leased' AND lease_holder=? AND lease_fencing_token=?",
            (job_id, reconcile_lease.account_id, reconcile_lease.holder, reconcile_lease.fencing_token),
        ).fetchone()
        if not valid or not claim or reconcile_lease.account_id != account:
            raise SessionOpsError("OUTCOME_UNKNOWN", "stale reconciliation fencing token before commit")
        done = conn.execute(
            "UPDATE chatgpt_job_reconciliations SET state='completed',lease_holder=NULL,lease_fencing_token=NULL,updated_at=? "
            "WHERE job_id=? AND state='leased' AND lease_holder=? AND lease_fencing_token=?",
            (term_at, job_id, reconcile_lease.holder, reconcile_lease.fencing_token),
        )
        if done.rowcount != 1:
            raise SessionOpsError("OUTCOME_UNKNOWN", "reconciliation claim changed before completion")

    def _finalize_reconciled_create_in_db(
        self, *, job_id, attempt_id, account, current_job, receipt, result, lease_guard, reconcile_lease,
    ):
        # Account lock is already held. The only nested lock order
        # permitted here is acct_lock -> _db_lock.
        with self._db_lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if lease_guard is not None and not lease_guard():
                raise SessionOpsError("OUTCOME_UNKNOWN", "stale reconciliation fencing token before finalization")
            self._finalize_create_receipt_in_tx(
                conn, job_id=job_id, attempt_id=attempt_id, account=account, receipt=receipt, result=result,
            )
            term_at = _now()
            self._finalize_create_job_and_owner_in_tx(
                conn, job_id=job_id, attempt_id=attempt_id, account=account,
                current_job=current_job, result=result, term_at=term_at,
            )
            self._finalize_create_lease_in_tx(
                conn, job_id=job_id, account=account, reconcile_lease=reconcile_lease, term_at=term_at,
            )
            if lease_guard is not None and not lease_guard():
                raise SessionOpsError("OUTCOME_UNKNOWN", "stale reconciliation fencing token before commit")
            conn.execute("COMMIT")

    def mark_session_create_post_started(self, job_id, account, user_message_id, *, allowed_accounts=None, attempt_id=None):
        """Persist the no-replay boundary and exact message identity before POST."""
        self._canonical_uuid4(user_message_id, "user_message_id")
        if not isinstance(account, str) or not re.fullmatch(r"acct[1-9][0-9]*", account):
            raise SessionOpsError("NOT_SUBMITTED", "session.create requires a pinned authenticated account")
        if allowed_accounts is None:
            allowed_accounts = self._active_accounts()
        if account not in allowed_accounts:
            raise SessionOpsError("NOT_SUBMITTED", "session.create account is no longer active before POST")
        with self._db_lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            job = conn.execute(
                "SELECT status,operation,active_attempt_id FROM chatgpt_jobs WHERE job_id=?", (job_id,)
            ).fetchone()
            expected_attempt = attempt_id or (job["active_attempt_id"] if job else None)
            if not job or job["active_attempt_id"] != expected_attempt:
                raise SessionOpsError("CONFLICT", "session.create Attempt is no longer active")
            receipt = conn.execute(
                "SELECT state,requested_account FROM chatgpt_session_create_receipts WHERE job_id=? AND attempt_id=?",
                (job_id, expected_attempt),
            ).fetchone()
            if not job or job["operation"] != "session.create" or job["status"] != "running" or not receipt:
                raise SessionOpsError("CONFLICT", "session.create receipt is not running")
            if receipt["state"] != "PREPARED":
                raise SessionOpsError("OUTCOME_UNKNOWN", "session.create POST authorization was already consumed")
            if receipt["requested_account"] not in ("auto", account):
                raise SessionOpsError("CONFLICT", "session.create account differs from admitted request")
            conn.execute(
                "UPDATE chatgpt_session_create_receipts SET state='POST_STARTED',account=?,user_message_id=? "
                "WHERE job_id=? AND attempt_id=? AND state='PREPARED'",
                (account, user_message_id, job_id, expected_attempt),
            )
            conn.execute("COMMIT")

    def mark_session_create_submitted(
        self, job_id, account, user_message_id, http_status, *, attempt_id=None, initial_probe_delay_seconds=0.0
    ):
        """Persist accepted HTTP response headers; recovery after this is GET-only."""
        if http_status != 200:
            raise SessionOpsError("CONFLICT", "only HTTP 200 is an accepted create checkpoint")
        with self._db_lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            receipt = conn.execute(
                "SELECT r.state,r.account,r.user_message_id,r.submitted_at,r.http_status,j.status AS job_status "
                "FROM chatgpt_session_create_receipts r JOIN chatgpt_jobs j ON j.job_id=r.job_id AND r.attempt_id=j.active_attempt_id "
                "WHERE r.job_id=? AND j.operation='session.create' AND r.attempt_id=COALESCE(?,j.active_attempt_id)",
                (job_id, attempt_id),
            ).fetchone()
            if not receipt or receipt["job_status"] != "running" or receipt["state"] != "POST_STARTED":
                raise SessionOpsError("CONFLICT", "session.create is not awaiting acceptance")
            if receipt["account"] != account or receipt["user_message_id"] != user_message_id:
                raise SessionOpsError("CONFLICT", "session.create acceptance identity mismatch")
            if receipt["submitted_at"]:
                if receipt["http_status"] != http_status:
                    raise SessionOpsError("CONFLICT", "session.create acceptance checkpoint changed")
                submitted_at = receipt["submitted_at"]
            else:
                submitted_at = _now()
                conn.execute(
                    "UPDATE chatgpt_session_create_receipts SET state='SUBMITTED',submitted_at=?,http_status=? "
                    "WHERE job_id=? AND attempt_id=COALESCE(?,(SELECT active_attempt_id FROM chatgpt_jobs WHERE job_id=?)) AND state='POST_STARTED' AND submitted_at IS NULL",
                    (submitted_at, http_status, job_id, attempt_id, job_id),
                )
            conn.execute(
                "UPDATE chatgpt_jobs SET phase='RECONCILE_PENDING' WHERE job_id=? AND status='running'",
                (job_id,),
            )
            if initial_probe_delay_seconds and float(initial_probe_delay_seconds) > 0:
                next_probe_at = self._format_harvest_after(
                    time.time() + float(initial_probe_delay_seconds)
                )
            else:
                next_probe_at = submitted_at
            conn.execute(
                "INSERT OR IGNORE INTO chatgpt_job_reconciliations "
                "(job_id,account_id,user_message_id,submitted_at,http_status,state,next_probe_at,updated_at) "
                "VALUES(?,?,?, ?,200,'pending',?,?)",
                (job_id, account, user_message_id, submitted_at, next_probe_at, _now()),
            )
            reconciliation = conn.execute(
                "SELECT account_id,user_message_id,submitted_at,http_status "
                "FROM chatgpt_job_reconciliations WHERE job_id=?", (job_id,)
            ).fetchone()
            if (
                reconciliation is None
                or reconciliation["account_id"] != account
                or reconciliation["user_message_id"] != user_message_id
                or reconciliation["submitted_at"] != submitted_at
                or reconciliation["http_status"] != 200
            ):
                raise SessionOpsError("CONFLICT", "session.create reconciliation row conflicts with accepted POST")
            conn.execute("COMMIT")

    def _get_account_submit_lock(self, account: str):
        """返回线程互斥 + 跨进程账号文件锁；文件锁失败必须向上抛出。"""
        with self._locks_guard:
            lock = self._account_submit_locks.get(account)
            if lock is None:
                thread_lock = threading.Lock()
                lock = _AccountSubmitLock(thread_lock, self._cli, account)
                self._account_submit_locks[account] = lock
            return lock

    def _get_conv_lock(self, conversation_id: str) -> threading.Lock:
        with self._locks_guard:
            lock = self._conv_locks.get(conversation_id)
            if lock is None:
                lock = threading.Lock()
                self._conv_locks[conversation_id] = lock
            return lock
