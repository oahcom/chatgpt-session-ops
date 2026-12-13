"""Domain mixin: work_item_intents_evidence."""

from __future__ import annotations

from .common import *  # noqa: F401,F403


class WorkItemIntentsEvidenceMixin:
    def prepare_work_item_submit_intent(
        self, *, tenant_id, principal_id, work_item_id, conversation_id,
        prompt, idempotency_key, account="auto", dispatch=True,
    ):
        """Serialize account-cooldown admission before entering the SQLite write transaction."""
        if type(dispatch) is not bool:
            raise SessionOpsError("INVALID_ARGUMENT", "dispatch must be a boolean")
        try:
            with self._cli._file_lock(
                self._cli.ROTATION_FILE,
                timeout=self._cli.LOCK_TIMEOUT_SEC,
                strict=True,
            ):
                return self._prepare_work_item_submit_intent_locked(
                    tenant_id=tenant_id,
                    principal_id=principal_id,
                    work_item_id=work_item_id,
                    conversation_id=conversation_id,
                    prompt=prompt,
                    idempotency_key=idempotency_key,
                    account=account,
                    dispatch=dispatch,
                )
        except self._cli.LockTimeout as exc:
            raise SessionOpsError(
                "RESOURCE_EXHAUSTED",
                "account rotation state lock unavailable before WorkItem submit admission",
            ) from exc

    def _prepare_work_item_submit_intent_locked(
        self, *, tenant_id, principal_id, work_item_id, conversation_id,
        prompt, idempotency_key, account="auto", dispatch=True,
    ):
        """Persist v1 Attempt intent + its sole chatgpt_jobs row atomically.

        This private v1 entrypoint backs the authenticated work_item.submit
        MCP tool and persists the immutable Attempt/Job/receipt contract before
        scheduling the committed Job on the in-process executor. The MCP
        service requires session_ops.work_item.write and
        session_ops.chatgpt.session.write and supplies tenant/principal from the
        verified AuthContext. Never source those identities from tool arguments
        or treat this as a generic enqueue API.
        """
        if self._closed:
            raise SessionOpsError("SERVICE_UNAVAILABLE", "ChatGPT executor is shutting down")
        self._validate_submit_intent_args(
            tenant_id=tenant_id, principal_id=principal_id,
            work_item_id=work_item_id, conversation_id=conversation_id,
            prompt=prompt, idempotency_key=idempotency_key, account=account,
        )

        conn = self._connect()
        prompt_path = None
        try:
            conn.execute("BEGIN IMMEDIATE")
            item, resolved_account = self._resolve_submit_intent_ownership(
                conn, tenant_id=tenant_id, principal_id=principal_id,
                work_item_id=work_item_id, conversation_id=conversation_id, account=account,
            )
            operation = "work_item.submit.v1"
            canonical_request = {
                "operation": operation,
                "work_item_id": work_item_id,
                "tenant_id": tenant_id,
                "principal_id": principal_id,
                "work_item_created_at": item["created_at"],
                "conversation_id": conversation_id,
                "prompt": prompt,
                "account": resolved_account,
            }
            request_digest = hashlib.sha256(json.dumps(
                canonical_request, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ).encode("utf-8")).hexdigest()
            # Match enqueue()'s cross-operation idempotency contract. The
            # database's historical UNIQUE constraint includes operation,
            # so this lookup is required to prevent another operation from
            # reusing the same tenant/principal key.
            existing_job = conn.execute(
                "SELECT job_id, operation, payload_hash, status, created_at, requested_account, error_json, outcome_unknown "
                "FROM chatgpt_jobs WHERE tenant_id=? AND principal_id=? AND idempotency_key=?",
                (tenant_id, principal_id, idempotency_key),
            ).fetchone()
            if existing_job:
                return self._handle_existing_submit_intent(
                    conn, existing_job, operation=operation, work_item_id=work_item_id,
                    tenant_id=tenant_id, principal_id=principal_id,
                    conversation_id=conversation_id, idempotency_key=idempotency_key,
                    resolved_account=resolved_account, request_digest=request_digest,
                    dispatch=dispatch,
                )

            rotation = self._load_rotation_state()
            if self._cli.is_unavailable(rotation, resolved_account):
                raise SessionOpsError(
                    "RESOURCE_EXHAUSTED",
                    "pinned conversation account is in rotation cooldown; "
                    "conversation ownership prevents account rotation",
                )
            if item["status"] != "active":
                raise SessionOpsError("CONFLICT", "WorkItem is not active")
            active_link = conn.execute(
                "SELECT link_id FROM session_links WHERE session_id=? AND work_item_id=? "
                "AND unlinked_at IS NULL",
                (conversation_id, work_item_id),
            ).fetchone()
            if active_link is None:
                raise SessionOpsError("NOT_FOUND", "conversation is not actively linked to this WorkItem")
            session_link_id = active_link["link_id"]
            # A new idempotency key must not bypass an unresolved side effect
            # for this WorkItem. Same-key replay was handled above; all other
            # admissions wait for reconciliation/finalization of the prior
            # Attempt, including ambiguous POST outcomes.
            unresolved = conn.execute(
                "SELECT 1 FROM chatgpt_jobs j "
                "JOIN chatgpt_work_item_attempts a ON a.job_id=j.job_id "
                "JOIN chatgpt_work_item_submit_receipts r "
                "ON r.job_id=j.job_id AND r.attempt_id=a.attempt_id "
                "WHERE a.work_item_id=? AND a.operation='work_item.submit.v1' "
                "AND (j.status IN ('queued','running') "
                "OR (j.status='failed' AND j.outcome_unknown=1) "
                "OR r.state IN ('POST_STARTED','EVIDENCE_DURABLE','OUTCOME_UNKNOWN')) "
                "LIMIT 1",
                (work_item_id,),
            ).fetchone()
            if unresolved:
                raise SessionOpsError(
                    "CONFLICT",
                    "WorkItem has an unresolved submit Attempt; reconcile it before creating another",
                )
            health = conn.execute(
                "SELECT state FROM chatgpt_account_health WHERE account=?",
                (resolved_account,),
            ).fetchone()
            if health and health["state"] != "active":
                raise SessionOpsError("DEPENDENCY_UNAVAILABLE", "conversation account is not eligible for a new send")

            outstanding = conn.execute(
                "SELECT count(*) FROM chatgpt_jobs WHERE status IN ('queued','running')"
            ).fetchone()[0]
            if outstanding >= self.max_queue_size:
                raise SessionOpsError("RESOURCE_EXHAUSTED", "ChatGPT job queue is full")

            now = _now()
            job_id = "cgj_" + str(uuid.uuid4())
            attempt_id = "att_" + str(uuid.uuid4())
            prompt_path = self._write_prompt(prompt)
            conn.execute(
                "INSERT INTO chatgpt_jobs(job_id,tenant_id,principal_id,operation,idempotency_key,status,conversation_id,requested_account,prompt_path,created_at,payload_hash) "
                "VALUES(?,?,?,?,?,'queued',?,?,?,?,?)",
                (job_id, tenant_id, principal_id, operation, idempotency_key,
                 conversation_id, resolved_account, prompt_path, now, request_digest),
            )
            conn.execute(
                "INSERT INTO chatgpt_work_item_attempts(attempt_id,job_id,work_item_id,tenant_id,principal_id,account,work_item_created_at,operation,request_digest,conversation_id,idempotency_key,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (attempt_id, job_id, work_item_id, tenant_id, principal_id,
                 resolved_account, item["created_at"], operation, request_digest, conversation_id,
                 idempotency_key, now),
            )
            conn.execute(
                "INSERT INTO chatgpt_work_item_submit_receipts "
                "(attempt_id,job_id,work_item_id,tenant_id,principal_id,account,conversation_id,session_link_id,state,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,'PREPARED',?)",
                (attempt_id, job_id, work_item_id, tenant_id, principal_id,
                 resolved_account, conversation_id, session_link_id, now),
            )
            conn.execute("COMMIT")
            # The committed job row now owns prompt_path; never unlink it on post-COMMIT failure.
            prompt_path = None
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            if prompt_path:
                Path(prompt_path).unlink(missing_ok=True)
            raise
        finally:
            conn.close()
        scheduled = self._dispatch_queued_work_item_job(job_id) if dispatch else False
        return {
            "attempt_id": attempt_id, "job_id": job_id, "operation": operation,
            "status": "queued", "created_at": now,
            "conversation_id": conversation_id, "request_digest": request_digest,
            "scheduled": scheduled,
        }

    def _validate_submit_intent_args(
        self, *, tenant_id, principal_id, work_item_id, conversation_id,
        prompt, idempotency_key, account,
    ):
        self._canonical_uuid4(idempotency_key, "idempotency_key")
        for value in (tenant_id, principal_id):
            if not isinstance(value, str) or not value or len(value) > 128:
                raise SessionOpsError("INVALID_ARGUMENT", "tenant_id and principal_id must be non-empty bounded strings")
        if not isinstance(work_item_id, str) or not re.fullmatch(
            r"wi_[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}",
            work_item_id,
        ):
            raise SessionOpsError("INVALID_ARGUMENT", "work_item_id must be a canonical wi_ UUIDv4")
        try:
            parsed_conversation = uuid.UUID(conversation_id)
        except (ValueError, TypeError, AttributeError) as exc:
            raise SessionOpsError("INVALID_ARGUMENT", "conversation_id must be a canonical UUID") from exc
        if str(parsed_conversation) != conversation_id:
            raise SessionOpsError("INVALID_ARGUMENT", "conversation_id must be canonical")
        if not isinstance(prompt, str) or not prompt or len(prompt) > 32768:
            raise SessionOpsError("INVALID_ARGUMENT", "prompt must contain 1..32768 characters")
        if not isinstance(account, str) or (account != "auto" and not re.fullmatch(r"acct[1-9][0-9]*", account)):
            raise SessionOpsError("INVALID_ARGUMENT", "account must be auto or a canonical acctN")

    def _resolve_submit_intent_ownership(
        self, conn, *, tenant_id, principal_id, work_item_id, conversation_id, account,
    ):
        owner = conn.execute(
            "SELECT tenant_id, owner_principal_id FROM work_item_owners WHERE work_item_id=?",
            (work_item_id,),
        ).fetchone()
        if not owner or owner["tenant_id"] != tenant_id or owner["owner_principal_id"] != principal_id:
            raise SessionOpsError("NOT_FOUND", "WorkItem not found")
        item = conn.execute(
            "SELECT created_at, status FROM work_items WHERE work_item_id=?",
            (work_item_id,),
        ).fetchone()
        if not item:
            raise SessionOpsError("NOT_FOUND", "WorkItem not found")
        session_owner = conn.execute(
            "SELECT tenant_id, principal_id, account FROM chatgpt_session_owners WHERE conversation_id=?",
            (conversation_id,),
        ).fetchone()
        if (
            not session_owner or session_owner["tenant_id"] != tenant_id
            or session_owner["principal_id"] != principal_id
        ):
            raise SessionOpsError("NOT_FOUND", "conversation not found")
        resolved_account = session_owner["account"]
        if account != "auto" and account != resolved_account:
            raise SessionOpsError("CONFLICT", "account does not match the recorded conversation owner")
        return item, resolved_account

    @staticmethod
    def _verify_existing_submit_attempt_binding(
        existing_job, existing_attempt, existing_receipt, *,
        work_item_id, tenant_id, principal_id, conversation_id, resolved_account, request_digest,
    ):
        if not existing_attempt or not existing_receipt or not existing_receipt["session_link_id"]:
            raise SessionOpsError("CONFLICT", "idempotency key has no matching immutable WorkItem Attempt")
        expected_pairs = (
            (existing_attempt["job_id"], existing_job["job_id"]),
            (existing_attempt["request_digest"], request_digest),
            (existing_attempt["account"], resolved_account),
            (existing_job["requested_account"], resolved_account),
            (existing_receipt["job_id"], existing_job["job_id"]),
            (existing_receipt["work_item_id"], work_item_id),
            (existing_receipt["tenant_id"], tenant_id),
            (existing_receipt["principal_id"], principal_id),
            (existing_receipt["account"], resolved_account),
            (existing_receipt["conversation_id"], conversation_id),
        )
        if any(actual != expected for actual, expected in expected_pairs):
            raise SessionOpsError("CONFLICT", "idempotency key has no matching immutable WorkItem Attempt")

    def _maybe_requeue_accepted_reconcile_retry(
        self, conn, existing_job, existing_receipt, *, dispatch, resolved_account,
    ):
        if not (
            dispatch
            and existing_job["status"] == "failed"
            and bool(existing_job["outcome_unknown"])
            and existing_receipt["state"] in ("POST_STARTED", "OUTCOME_UNKNOWN")
            and existing_receipt["submitted_at"]
            and existing_receipt["http_status"] == 200
        ):
            return False
        try:
            parsed_user_message_id = uuid.UUID(existing_receipt["user_message_id"])
        except (TypeError, ValueError, AttributeError):
            return False
        if (
            parsed_user_message_id.version != 4
            or str(parsed_user_message_id) != existing_receipt["user_message_id"]
        ):
            return False
        try:
            rotation = self._load_rotation_state()
            if self._cli.is_unavailable(rotation, resolved_account):
                return False
        except Exception:
            return False
        changed = conn.execute(
            "UPDATE chatgpt_jobs SET status='queued',started_at=NULL,completed_at=NULL,"
            "outcome_unknown=0,error_json=NULL "
            "WHERE job_id=? AND status='failed' AND outcome_unknown=1",
            (existing_job["job_id"],),
        )
        return changed.rowcount == 1

    @staticmethod
    def _is_finalization_retry_eligible(existing_job, existing_receipt, *, dispatch):
        if (
            not dispatch
            or existing_job["status"] != "failed"
            or existing_receipt["state"] != "EVIDENCE_DURABLE"
        ):
            return False
        try:
            prior_error = json.loads(existing_job["error_json"] or "{}")
        except (TypeError, ValueError):
            prior_error = {}
        return isinstance(prior_error, dict) and prior_error.get("code") == "FINALIZATION_PENDING"

    def _handle_existing_submit_intent(
        self, conn, existing_job, *, operation, work_item_id, tenant_id,
        principal_id, conversation_id, idempotency_key, resolved_account,
        request_digest, dispatch,
    ):
        if existing_job["operation"] != operation or existing_job["payload_hash"] != request_digest:
            raise SessionOpsError("CONFLICT", "idempotency key was already used for a different or unverifiable request")
        existing_attempt = conn.execute(
            "SELECT attempt_id, job_id, request_digest, account FROM chatgpt_work_item_attempts "
            "WHERE job_id=? AND tenant_id=? AND principal_id=? AND idempotency_key=?",
            (existing_job["job_id"], tenant_id, principal_id, idempotency_key),
        ).fetchone()
        existing_receipt = conn.execute(
            "SELECT job_id, work_item_id, tenant_id, principal_id, account, conversation_id, session_link_id, "
            "state, submitted_at, http_status, user_message_id "
            "FROM chatgpt_work_item_submit_receipts WHERE attempt_id=?",
            (existing_attempt["attempt_id"],) if existing_attempt else ("",),
        ).fetchone()
        self._verify_existing_submit_attempt_binding(
            existing_job, existing_attempt, existing_receipt,
            work_item_id=work_item_id, tenant_id=tenant_id, principal_id=principal_id,
            conversation_id=conversation_id, resolved_account=resolved_account,
            request_digest=request_digest,
        )
        accepted_reconcile_retry = self._maybe_requeue_accepted_reconcile_retry(
            conn, existing_job, existing_receipt,
            dispatch=dispatch, resolved_account=resolved_account,
        )
        finalization_retry = self._is_finalization_retry_eligible(
            existing_job, existing_receipt, dispatch=dispatch,
        )
        conn.execute("COMMIT")
        scheduled = False
        if dispatch and (existing_job["status"] == "queued" or accepted_reconcile_retry):
            scheduled = self._dispatch_queued_work_item_job(existing_job["job_id"])
        elif finalization_retry:
            # Durable evidence can only be retried through local finalization.
            scheduled = self._dispatch_finalization_job(existing_job["job_id"])
        result_status = "queued" if accepted_reconcile_retry else existing_job["status"]
        return {
            "attempt_id": existing_attempt["attempt_id"], "job_id": existing_job["job_id"],
            "operation": operation, "status": result_status,
            "created_at": existing_job["created_at"], "conversation_id": conversation_id,
            "request_digest": request_digest, "scheduled": scheduled,
        }

    def work_item_attempt_context(self, job_id):
        """Return immutable Attempt context only after cross-checking its job row."""
        conn = self._connect()
        try:
            return self._work_item_attempt_context(conn, job_id)
        finally:
            conn.close()

    def _work_item_attempt_context(self, conn, job_id, allow_post_started=False):
        """Validate and load a WorkItem Attempt using the caller's transaction."""
        row = conn.execute(
                "SELECT a.*, j.operation AS job_operation, j.tenant_id AS job_tenant_id, "
                "j.principal_id AS job_principal_id, j.conversation_id AS job_conversation_id, "
                "j.idempotency_key AS job_idempotency_key, j.payload_hash AS job_payload_hash, "
                "j.prompt_path AS job_prompt_path, w.created_at AS current_work_item_created_at, "
                "w.status AS current_work_item_status, o.tenant_id AS current_tenant_id, "
                "o.owner_principal_id AS current_owner_principal_id, j.requested_account AS job_account, "
                "so.tenant_id AS current_conversation_tenant_id, so.principal_id AS current_conversation_principal_id, "
                "so.account AS current_conversation_account "
                "FROM chatgpt_work_item_attempts a JOIN chatgpt_jobs j ON j.job_id=a.job_id "
                "JOIN work_items w ON w.work_item_id=a.work_item_id "
                "JOIN work_item_owners o ON o.work_item_id=a.work_item_id "
                "JOIN chatgpt_session_owners so ON so.conversation_id=a.conversation_id "
                "WHERE a.job_id=?", (job_id,),
        ).fetchone()
        if row is None:
            raise SessionOpsError("NOT_FOUND", "WorkItem Attempt not found")
        receipt = conn.execute(
            "SELECT job_id, work_item_id, tenant_id, principal_id, account, conversation_id, "
            "session_link_id, state, user_message_id, submitted_at, http_status "
            "FROM chatgpt_work_item_submit_receipts WHERE attempt_id=?",
            (row["attempt_id"],),
        ).fetchone()
        if (
            not receipt
            or receipt["job_id"] != row["job_id"]
            or receipt["work_item_id"] != row["work_item_id"]
            or receipt["tenant_id"] != row["tenant_id"]
            or receipt["principal_id"] != row["principal_id"]
            or receipt["account"] != row["account"]
            or receipt["conversation_id"] != row["conversation_id"]
            or not receipt["session_link_id"]
        ):
            raise SessionOpsError("CONFLICT", "WorkItem submit receipt is missing or inconsistent")
        accepted_checkpoint = bool(
            receipt["submitted_at"]
            and receipt["http_status"] == 200
            and receipt["user_message_id"]
        )
        if receipt["state"] == "OUTCOME_UNKNOWN" and not (
            allow_post_started and accepted_checkpoint
        ):
            raise SessionOpsError(
                "OUTCOME_UNKNOWN",
                "remote POST may have started; this Attempt must not be claimed or replayed",
            )
        if receipt["state"] == "POST_STARTED" and not (
            allow_post_started and accepted_checkpoint
        ):
            raise SessionOpsError(
                "OUTCOME_UNKNOWN",
                "remote POST may have started; this Attempt must not be claimed or replayed",
            )
        allowed_receipt_states = {"PREPARED", "EVIDENCE_DURABLE"}
        if allow_post_started and accepted_checkpoint:
            allowed_receipt_states.update(("POST_STARTED", "OUTCOME_UNKNOWN"))
        if receipt["state"] not in allowed_receipt_states:
            raise SessionOpsError("CONFLICT", "WorkItem submit receipt is terminal and cannot be claimed")
        if (
            row["job_operation"] != row["operation"]
            or row["job_tenant_id"] != row["tenant_id"]
            or row["job_principal_id"] != row["principal_id"]
            or row["job_conversation_id"] != row["conversation_id"]
            or row["job_idempotency_key"] != row["idempotency_key"]
            or row["job_payload_hash"] != row["request_digest"]
            or not row["account"]
            or row["job_account"] != row["account"]
            or row["current_work_item_created_at"] != row["work_item_created_at"]
            or row["current_work_item_status"] != "active"
            or row["current_tenant_id"] != row["tenant_id"]
            or row["current_owner_principal_id"] != row["principal_id"]
            or row["current_conversation_tenant_id"] != row["tenant_id"]
            or row["current_conversation_principal_id"] != row["principal_id"]
            or row["current_conversation_account"] != row["account"]
        ):
            raise SessionOpsError("CONFLICT", "WorkItem Attempt and job binding mismatch")
        bound_link = conn.execute(
            "SELECT link_id,session_id,work_item_id,unlinked_at FROM session_links WHERE link_id=?",
            (receipt["session_link_id"],),
        ).fetchone()
        if (
            bound_link is None
            or bound_link["session_id"] != row["conversation_id"]
            or bound_link["work_item_id"] != row["work_item_id"]
            or (receipt["state"] != "EVIDENCE_DURABLE" and bound_link["unlinked_at"] is not None)
        ):
            raise SessionOpsError("CONFLICT", "WorkItem session link identity is missing or no longer active")
        prompt = self._read_attempt_prompt(row["job_prompt_path"])
        canonical_request = {
            "operation": row["operation"],
            "work_item_id": row["work_item_id"],
            "tenant_id": row["tenant_id"],
            "principal_id": row["principal_id"],
            "work_item_created_at": row["work_item_created_at"],
            "conversation_id": row["conversation_id"],
            "prompt": prompt,
            "account": row["account"],
        }
        actual_digest = hashlib.sha256(json.dumps(
            canonical_request, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")).hexdigest()
        if actual_digest != row["request_digest"] or actual_digest != row["job_payload_hash"]:
            raise SessionOpsError("CONFLICT", "WorkItem Attempt prompt digest mismatch")
        context = {key: row[key] for key in (
            "attempt_id", "job_id", "work_item_id", "tenant_id", "principal_id",
            "work_item_created_at", "operation", "request_digest", "conversation_id",
            "idempotency_key", "created_at",
        )}
        context["account"] = row["account"]
        context["session_link_id"] = receipt["session_link_id"]
        context["receipt_state"] = receipt["state"]
        context["user_message_id"] = receipt["user_message_id"]
        context["submitted_at"] = receipt["submitted_at"]
        context["http_status"] = receipt["http_status"]
        # The worker must send this exact verified text; reopening prompt_path
        # after validation would reintroduce a time-of-check/time-of-use race.
        context["_prompt_text"] = prompt
        return context

    def mark_work_item_submit_post_started(self, job_id, attempt_id, user_message_id):
        """Durably persist message correlation and cross the no-resend boundary."""
        try:
            parsed_user_message_id = uuid.UUID(user_message_id)
        except (ValueError, TypeError, AttributeError) as exc:
            raise SessionOpsError("NOT_SUBMITTED", "user message id must be a canonical UUIDv4") from exc
        if parsed_user_message_id.version != 4 or str(parsed_user_message_id) != user_message_id:
            raise SessionOpsError("NOT_SUBMITTED", "user message id must be a canonical UUIDv4")
        try:
            # Rotation mutations (including operator-disable) use this same
            # file lock. Hold it through account revalidation and the SQLite
            # POST_STARTED commit so the authorization has one linearization point.
            with self._cli._file_lock(
                self._cli.ROTATION_FILE,
                timeout=self._cli.LOCK_TIMEOUT_SEC,
                strict=True,
            ):
                with self._db_lock, self._connect() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    receipt = conn.execute(
                        "SELECT r.state, r.attempt_id, r.job_id, j.status, j.operation "
                        "FROM chatgpt_work_item_submit_receipts r "
                        "JOIN chatgpt_jobs j ON j.job_id=r.job_id "
                        "WHERE r.job_id=? AND r.attempt_id=?",
                        (job_id, attempt_id),
                    ).fetchone()
                    if not receipt or receipt["operation"] != "work_item.submit.v1":
                        raise SessionOpsError("NOT_FOUND", "WorkItem submit receipt not found")
                    if receipt["status"] != "running":
                        raise SessionOpsError("CONFLICT", "WorkItem submit job is not running")
                    if receipt["state"] == "POST_STARTED":
                        raise SessionOpsError(
                            "OUTCOME_UNKNOWN",
                            "WorkItem submit Attempt already crossed POST_STARTED; reconcile before retry",
                        )
                    if receipt["state"] != "PREPARED":
                        raise SessionOpsError("CONFLICT", "WorkItem submit is not eligible for a remote POST")
                    account_row = conn.execute(
                        "SELECT account FROM chatgpt_work_item_attempts WHERE job_id=? AND attempt_id=?",
                        (job_id, attempt_id),
                    ).fetchone()
                    if account_row is None:
                        raise SessionOpsError("NOT_FOUND", "WorkItem submit Attempt not found")
                    # Revalidate under the same IMMEDIATE transaction that consumes
                    # the POST_STARTED receipt. This serializes against account-health
                    # writers so admission-time state cannot become stale in the gap.
                    try:
                        self._validate_create_account(account_row["account"])
                    except SessionOpsError as exc:
                        raise SessionOpsError(
                            "NOT_SUBMITTED",
                            "pinned WorkItem submit account is no longer active: %s" % exc,
                        ) from exc
                    context = self._work_item_attempt_context(conn, job_id)
                    if context["attempt_id"] != attempt_id or context["receipt_state"] != "PREPARED":
                        raise SessionOpsError("CONFLICT", "WorkItem submit Attempt binding changed before POST")
                    now = _now()
                    changed = conn.execute(
                        "UPDATE chatgpt_work_item_submit_receipts "
                        "SET state='POST_STARTED',post_started_at=?,user_message_id=? "
                        "WHERE attempt_id=? AND job_id=? AND state='PREPARED'",
                        (now, user_message_id, attempt_id, job_id),
                    )
                    if changed.rowcount != 1:
                        raise SessionOpsError("CONFLICT", "WorkItem submit POST authorization was already consumed")
                    conn.execute("COMMIT")
                    return {"attempt_id": attempt_id, "job_id": job_id, "state": "POST_STARTED"}

        except self._cli.LockTimeout as exc:
            raise SessionOpsError(
                "NOT_SUBMITTED",
                "account rotation state lock unavailable before POST",
            ) from exc

    def mark_work_item_submit_submitted(
        self, job_id, attempt_id, user_message_id, http_status
    ):
        """Durably record HTTP acceptance immediately after response headers arrive."""
        if http_status != 200:
            raise SessionOpsError("CONFLICT", "only HTTP 200 proves WorkItem submission acceptance")
        with self._db_lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            receipt = conn.execute(
                "SELECT r.state,r.user_message_id,r.submitted_at,r.http_status,r.account,r.conversation_id,j.status,j.operation "
                "FROM chatgpt_work_item_submit_receipts r "
                "JOIN chatgpt_jobs j ON j.job_id=r.job_id "
                "WHERE r.job_id=? AND r.attempt_id=?",
                (job_id, attempt_id),
            ).fetchone()
            if not receipt or receipt["operation"] != "work_item.submit.v1":
                raise SessionOpsError("NOT_FOUND", "WorkItem submit receipt not found")
            if receipt["status"] != "running" or receipt["state"] != "POST_STARTED":
                raise SessionOpsError("CONFLICT", "WorkItem submission is not awaiting HTTP acceptance")
            if receipt["user_message_id"] != user_message_id:
                raise SessionOpsError("CONFLICT", "accepted message id does not match the POST checkpoint")
            if receipt["submitted_at"] is not None:
                if receipt["http_status"] != http_status:
                    raise SessionOpsError("CONFLICT", "WorkItem acceptance checkpoint changed")
                conn.execute(
                    "INSERT OR IGNORE INTO chatgpt_job_reconciliations "
                    "(job_id,account_id,user_message_id,submitted_at,http_status,state,next_probe_at,updated_at) "
                    "VALUES(?,?,?,?,200,'pending',?,?)",
                    (job_id, receipt["account"], user_message_id, receipt["submitted_at"], receipt["submitted_at"], _now()),
                )
                existing = conn.execute("SELECT account_id,user_message_id,submitted_at,http_status FROM chatgpt_job_reconciliations WHERE job_id=?", (job_id,)).fetchone()
                if not existing or existing["account_id"] != receipt["account"] or existing["user_message_id"] != user_message_id or existing["submitted_at"] != receipt["submitted_at"] or existing["http_status"] != 200:
                    raise SessionOpsError("CONFLICT", "WorkItem reconciliation row conflicts with accepted POST")
                conn.execute("COMMIT")
                return {
                    "attempt_id": attempt_id, "job_id": job_id,
                    "state": "SUBMITTED", "submitted_at": receipt["submitted_at"],
                }
            submitted_at = _now()
            changed = conn.execute(
                "UPDATE chatgpt_work_item_submit_receipts SET submitted_at=?,http_status=? "
                "WHERE job_id=? AND attempt_id=? AND state='POST_STARTED' AND submitted_at IS NULL",
                (submitted_at, http_status, job_id, attempt_id),
            )
            if changed.rowcount != 1:
                raise SessionOpsError("CONFLICT", "WorkItem acceptance checkpoint was concurrently consumed")
            conn.execute(
                "UPDATE chatgpt_jobs SET phase='RECONCILE_PENDING' WHERE job_id=? AND status='running'",
                (job_id,),
            )
            conn.execute(
                "INSERT INTO chatgpt_job_reconciliations "
                "(job_id,account_id,user_message_id,submitted_at,http_status,state,next_probe_at,updated_at) "
                "VALUES(?,?,?, ?,200,'pending',?,?)",
                (job_id, receipt["account"], user_message_id, submitted_at, submitted_at, _now()),
            )
            conn.execute("COMMIT")
            return {
                "attempt_id": attempt_id, "job_id": job_id,
                "state": "SUBMITTED", "submitted_at": submitted_at,
            }

    def persist_work_item_submit_evidence(self, job_id, attempt_id, api, evidence, *, lease_guard=None):
        """Persist verified CLI evidence before any local finalization attempt."""
        if not isinstance(evidence, dict):
            raise SessionOpsError("CONFLICT", "WorkItem evidence must be an object")
        with self._db_lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if lease_guard is not None and not lease_guard():
                raise SessionOpsError("OUTCOME_UNKNOWN", "stale reconciliation fencing token before evidence persistence")
            context = self._work_item_attempt_context(
                conn, job_id, allow_post_started=True
            )
            if context["attempt_id"] != attempt_id:
                raise SessionOpsError("CONFLICT", "WorkItem evidence Attempt binding mismatch")
            receipt = conn.execute(
                "SELECT * FROM chatgpt_work_item_submit_receipts WHERE job_id=? AND attempt_id=?",
                (job_id, attempt_id),
            ).fetchone()
            if not receipt:
                raise SessionOpsError("CONFLICT", "WorkItem evidence receipt is missing")
            if receipt["state"] == "EVIDENCE_DURABLE":
                encoded = json.dumps(evidence, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
                if digest != receipt["evidence_sha256"] or encoded != receipt["evidence_json"]:
                    raise SessionOpsError("CONFLICT", "a different evidence payload is already durable")
                if lease_guard is not None and not lease_guard():
                    raise SessionOpsError("OUTCOME_UNKNOWN", "stale reconciliation fencing token before evidence commit")
                conn.execute("COMMIT")
                return {"attempt_id": attempt_id, "job_id": job_id, "state": "EVIDENCE_DURABLE"}

            receipt_state = receipt["state"]
            if receipt_state not in ("POST_STARTED", "OUTCOME_UNKNOWN"):
                raise SessionOpsError("CONFLICT", "WorkItem evidence requires an accepted POST checkpoint")
            if receipt["user_message_id"] != evidence.get("user_message_id"):
                raise SessionOpsError("CONFLICT", "WorkItem evidence user message id differs from durable POST identity")
            if receipt["submitted_at"] is None or receipt["http_status"] != 200:
                raise SessionOpsError(
                    "CONFLICT",
                    "WorkItem evidence requires a durable HTTP 200 acceptance checkpoint",
                )

            required = {
                "evidence_version": 1,
                "attempt_operation": "work_item.submit.v1",
                "remote_operation": "session.send",
                "attempt_id": attempt_id,
                "work_item_id": context["work_item_id"],
                "target_conversation_id": context["conversation_id"],
                "conversation_id": context["conversation_id"],
                "session_link_id": context["session_link_id"],
                "account": context["account"],
                "http_status": 200,
                "send_certainty": "SUBMITTED",
                "reply_complete": True,
                "reply_state": "captured",
                "prompt_chars": len(context["_prompt_text"]),
                "prompt_sha256": hashlib.sha256(context["_prompt_text"].encode("utf-8")).hexdigest(),
            }
            if any(evidence.get(key) != value for key, value in required.items()):
                raise SessionOpsError("CONFLICT", "WorkItem evidence does not match its immutable Attempt")
            for key in ("user_message_id", "assistant_message_id"):
                if not isinstance(evidence.get(key), str) or not evidence[key]:
                    raise SessionOpsError("CONFLICT", "WorkItem evidence message identity is missing")
            for key in ("reply_sha256", "mapping_sha256", "archive_sha256"):
                if not isinstance(evidence.get(key), str) or not re.fullmatch(r"[0-9a-f]{64}", evidence[key]):
                    raise SessionOpsError("CONFLICT", "WorkItem evidence digest is invalid")
            if type(evidence.get("reply_chars")) is not int or evidence["reply_chars"] <= 0:
                raise SessionOpsError("CONFLICT", "WorkItem evidence reply length is invalid")
            archive_size = evidence.get("archive_size")
            archive_path = evidence.get("archive_path")
            if type(archive_size) is not int or archive_size <= 0 or not isinstance(archive_path, str):
                raise SessionOpsError("CONFLICT", "WorkItem archive reference is invalid")
            base_dir = os.path.abspath(os.fspath(api.base_dir))
            replies_dir = os.path.join(base_dir, "replies")
            archive_path = os.path.abspath(archive_path)
            if (
                os.path.dirname(archive_path) != replies_dir
                or not re.fullmatch(r"reply-[0-9a-f]{8}-[0-9]{6}(?:-[0-9]+)?\.md", os.path.basename(archive_path))
            ):
                raise SessionOpsError("CONFLICT", "WorkItem archive path is outside the trusted replies directory")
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
                    raise SessionOpsError("CONFLICT", "WorkItem archive directory is unsafe")
                archive_fd = os.open(
                    os.path.basename(archive_path),
                    os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                    dir_fd=directory_fd,
                )
                archive_stat = os.fstat(archive_fd)
                if (
                    not stat.S_ISREG(archive_stat.st_mode)
                    or archive_stat.st_uid != os.geteuid()
                    or archive_stat.st_nlink != 1
                    or stat.S_IMODE(archive_stat.st_mode) != 0o600
                    or archive_stat.st_size != archive_size
                    or archive_size > 32 * 1024 * 1024
                ):
                    raise SessionOpsError("CONFLICT", "WorkItem archive metadata is unsafe")
                archive_hash = hashlib.sha256()
                total = 0
                while True:
                    chunk = os.read(archive_fd, 1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > 32 * 1024 * 1024:
                        raise SessionOpsError("CONFLICT", "WorkItem archive exceeds the size limit")
                    archive_hash.update(chunk)
                if total != archive_size or archive_hash.hexdigest() != evidence["archive_sha256"]:
                    raise SessionOpsError("CONFLICT", "WorkItem archive digest does not match verified evidence")
            except OSError as exc:
                raise SessionOpsError("CONFLICT", "WorkItem archive could not be securely reopened") from exc
            finally:
                if archive_fd is not None:
                    os.close(archive_fd)
                if directory_fd is not None:
                    os.close(directory_fd)

            encoded = json.dumps(evidence, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            evidence_digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
            changed = conn.execute(
                "UPDATE chatgpt_work_item_submit_receipts SET state='EVIDENCE_DURABLE',"
                "evidence_json=?,evidence_sha256=?,archive_path=?,archive_sha256=?,"
                "archive_size=?,evidence_durable_at=? WHERE job_id=? AND attempt_id=? "
                "AND state=?",
                (
                    encoded,
                    evidence_digest,
                    archive_path,
                    evidence["archive_sha256"],
                    archive_size,
                    _now(),
                    job_id,
                    attempt_id,
                    receipt_state,
                ),
            ).rowcount
            if changed != 1:
                raise SessionOpsError("CONFLICT", "WorkItem evidence receipt changed concurrently")
            if lease_guard is not None and not lease_guard():
                raise SessionOpsError("OUTCOME_UNKNOWN", "stale reconciliation fencing token before evidence commit")
            conn.execute("COMMIT")
            return {"attempt_id": attempt_id, "job_id": job_id, "state": "EVIDENCE_DURABLE"}

    def _read_attempt_prompt(self, prompt_path):
        """Read a bounded regular prompt file from the private prompt directory."""
        directory_fd = None
        prompt_fd = None
        try:
            if not isinstance(prompt_path, str):
                raise ValueError("prompt path is not a string")
            candidate = Path(prompt_path)
            if (
                not candidate.is_absolute()
                or candidate.parent != self.prompt_dir
                or not re.fullmatch(r"[0-9a-f]{32}\.txt", candidate.name)
            ):
                raise ValueError("prompt path is outside the managed directory")
            directory_flags = (
                os.O_RDONLY
                | getattr(os, "O_DIRECTORY", 0)
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_CLOEXEC", 0)
            )
            directory_fd = os.open(self.prompt_dir, directory_flags)
            directory_info = os.fstat(directory_fd)
            if (
                not stat.S_ISDIR(directory_info.st_mode)
                or directory_info.st_uid != os.geteuid()
                or stat.S_IMODE(directory_info.st_mode) != 0o700
            ):
                raise ValueError("prompt directory is not private")
            file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
            prompt_fd = os.open(candidate.name, file_flags, dir_fd=directory_fd)
            os.close(directory_fd)
            directory_fd = None
            info = os.fstat(prompt_fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_size < 1
                or info.st_size > 131072
            ):
                raise ValueError("prompt file is not a bounded private regular file")
            raw = bytearray()
            while len(raw) <= 131072:
                chunk = os.read(prompt_fd, min(16384, 131073 - len(raw)))
                if not chunk:
                    break
                raw.extend(chunk)
            if len(raw) > 131072:
                raise ValueError("prompt file exceeds the byte limit")
            prompt = bytes(raw).decode("utf-8", errors="strict")
            if not prompt or len(prompt) > 32768:
                raise ValueError("prompt file has an invalid character length")
            return prompt
        except (OSError, TypeError, ValueError, UnicodeError) as exc:
            raise SessionOpsError("CONFLICT", "WorkItem Attempt prompt file is missing or invalid") from exc
        finally:
            if prompt_fd is not None:
                os.close(prompt_fd)
            if directory_fd is not None:
                os.close(directory_fd)
