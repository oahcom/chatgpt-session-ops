"""Domain mixin: operation_runner."""

from __future__ import annotations

from contextlib import contextmanager
from .common import *  # noqa: F401,F403


class OperationRunnerMixin:
    @staticmethod
    def _resolve_active_mapping_nodes(
        data: dict[str, Any], mapping: dict[str, Any]
    ) -> tuple[list[Any], bool]:
        """Return (nodes_in_order, is_chain) for the active conversation path.

        When top-level ``current_node`` resolves in ``mapping``, walk parent
        pointers back to the root (cycle-safe) and return root->tip order with
        ``is_chain=True``. Otherwise return ``list(mapping.values())`` with
        ``is_chain=False``.
        """
        current_node = data.get("current_node")
        if isinstance(current_node, str) and current_node in mapping:
            chain: list[Any] = []
            visited: set[str] = set()
            node_id: Any = current_node
            while (
                isinstance(node_id, str)
                and node_id in mapping
                and node_id not in visited
            ):
                visited.add(node_id)
                node = mapping[node_id]
                chain.append(node)
                node_id = node.get("parent") if isinstance(node, dict) else None
            chain.reverse()
            return chain, True
        return list(mapping.values()), False

    def _extract_completed_assistant_replies(
        self, raw: str, *, require_complete: bool = True
    ) -> tuple[list[str], bool]:
        timed, complete = self._extract_completed_assistant_replies_with_times(
            raw, require_complete=require_complete
        )
        return [txt for _ctime, txt in timed], complete

    def _extract_completed_assistant_replies_with_times(
        self, raw: str, *, require_complete: bool = True
    ) -> tuple[list[tuple[float, str]], bool]:
        """Return completed, user-facing assistant replies from a conversation snapshot.

        Streaming snapshots from ChatGPT expose an assistant node with
        status='in_progress' and end_turn=False/None as soon as the first few
        tokens arrive, and intermediate tool calls use end_turn=False with
        non-'all' recipients (e.g. 'python', 'api_tool.call_tool'). Only
        finished, end-of-turn, user-visible assistant messages should count
        toward harvest completion and base_asst_count.

        Completeness for harvest is scoped to the target reply/active turn so
        historical turns containing structured parts (e.g. badges/boxes/images)
        or unusable timestamps do not permanently poison Turn 2+ harvesting,
        while still strictly rejecting malformed or incomplete target replies.
        """
        try:
            data = json.loads(raw) if isinstance(raw, str) else None
        except Exception:
            data = None
        mapping = data.get("mapping") if isinstance(data, dict) else None
        if not isinstance(mapping, dict) or not mapping:
            # Preserve mock/unit-test compatibility when _scan_mapping is patched
            # with synthetic non-mapping or empty-mapping raw payloads.
            rows, complete = self._cli._scan_mapping(raw)
            if require_complete and not complete:
                return [], False
            fallback = [
                (0.0, txt) for _mid, role, txt in rows
                if role == "assistant" and isinstance(txt, str)
            ]
            return fallback, bool(complete)

        active_nodes, is_chain = self._resolve_active_mapping_nodes(data, mapping)
        last_user_idx: int | None = None
        latest_user_ctime: float | None = None
        for idx, node in enumerate(active_nodes):
            if not isinstance(node, dict):
                continue
            msg = node.get("message")
            if not isinstance(msg, dict):
                continue
            author = msg.get("author")
            if not isinstance(author, dict) or author.get("role") != "user":
                continue
            if is_chain:
                last_user_idx = idx
            else:
                raw_ct = msg.get("create_time")
                ok_ct, ct = self._cli._as_ctime(raw_ct)
                if raw_ct is not None and ok_ct:
                    if latest_user_ctime is None or ct >= latest_user_ctime:
                        latest_user_ctime = ct
                        last_user_idx = idx
                elif last_user_idx is None:
                    last_user_idx = idx

        completed_entries: list[tuple[float, int, str]] = []
        target_issues: list[tuple[float | None, int]] = []
        for idx, node in enumerate(active_nodes):
            if not isinstance(node, dict):
                if last_user_idx is None or idx > last_user_idx:
                    target_issues.append((None, idx))
                continue
            msg = node.get("message")
            if msg is None:
                continue
            if not isinstance(msg, dict):
                if last_user_idx is None or idx > last_user_idx:
                    target_issues.append((None, idx))
                continue
            raw_ct = msg.get("create_time")
            ok_ct, ctime = self._cli._as_ctime(raw_ct)
            if is_chain:
                in_target_turn = last_user_idx is None or idx > last_user_idx
            elif latest_user_ctime is not None and raw_ct is not None and ok_ct:
                in_target_turn = ctime >= latest_user_ctime
            else:
                in_target_turn = last_user_idx is None or idx > last_user_idx

            author = msg.get("author")
            if not isinstance(author, dict):
                if in_target_turn:
                    target_issues.append(
                        (ctime if (raw_ct is not None and ok_ct) else None, idx)
                    )
                continue
            if author.get("role") != "assistant":
                continue
            status = msg.get("status")
            if "status" in msg and status != "finished_successfully":
                continue
            recipient = msg.get("recipient")
            if recipient is not None and recipient != "all":
                continue
            if "end_turn" in msg:
                end_turn = msg.get("end_turn")
                if status == "finished_successfully":
                    if end_turn not in (True, None):
                        continue
                elif end_turn is not True:
                    continue
            content = msg.get("content")
            if not isinstance(content, dict):
                if in_target_turn:
                    target_issues.append(
                        (ctime if (raw_ct is not None and ok_ct) else None, idx)
                    )
                continue
            ctype = content.get("content_type")
            if ctype in ("thoughts", "reasoning_recap"):
                continue
            parts = content.get("parts")
            if parts is None:
                if ctype in ("code", "text") and isinstance(content.get("text"), str):
                    parts = [content["text"]]
                else:
                    parts = []
            elif not isinstance(parts, list):
                if in_target_turn:
                    target_issues.append(
                        (ctime if (raw_ct is not None and ok_ct) else None, idx)
                    )
                continue
            texts, structured, malformed = self._cli._split_parts(parts)
            if malformed or structured or not ok_ct:
                if in_target_turn:
                    target_issues.append(
                        (ctime if (raw_ct is not None and ok_ct) else None, idx)
                    )
                continue
            text = self._cli._assistant_text(texts)
            if not text:
                continue
            completed_entries.append((ctime, idx, text))

        if not is_chain:
            completed_entries.sort(key=lambda item: (item[0], item[1]))

        target_complete = True
        if not completed_entries:
            if target_issues:
                target_complete = False
        else:
            latest_ctime, latest_idx, _ = completed_entries[-1]
            for issue_ctime, issue_idx in target_issues:
                if is_chain:
                    if issue_idx >= latest_idx:
                        target_complete = False
                        break
                elif issue_ctime is not None:
                    if (issue_ctime, issue_idx) >= (latest_ctime, latest_idx):
                        target_complete = False
                        break
                elif issue_idx >= latest_idx:
                    target_complete = False
                    break

        if require_complete and not target_complete:
            return [], False
        return [(ct, txt) for ct, _idx, txt in completed_entries], target_complete

    def _set_session_send_attempt_state(self, job_id, state):
        """Durably checkpoint generic session.send dispatch and outcome."""
        if not job_id:
            # Direct unit-level execution helpers may omit a persisted Job.
            return
        with self._db_lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute(
                "SELECT state FROM chatgpt_session_send_attempts WHERE job_id=?", (job_id,)
            ).fetchone()
            if current is None:
                job = conn.execute(
                    "SELECT operation,status,idempotency_key FROM chatgpt_jobs WHERE job_id=?", (job_id,)
                ).fetchone()
                if job is None:
                    # Direct adapter unit tests invoke _run_operation without
                    # an admitted durable Job; production dispatch always has one.
                    conn.execute("ROLLBACK")
                    return
                if job["operation"] != "session.send" or job["status"] != "running":
                    raise SessionOpsError("CONFLICT", "session.send durable attempt is missing")
                # Safe lazy seed for legacy/injected running rows. This is
                # committed before dispatch and cannot itself authorize POST.
                conn.execute(
                    "INSERT INTO chatgpt_session_send_attempts(job_id,attempt_id,idempotency_key,state,created_at,updated_at) "
                    "VALUES(?,?,?,'PREPARED',?,?)",
                    (job_id, "ssa_" + uuid.uuid4().hex, job["idempotency_key"], _now(), _now()),
                )
                current = conn.execute(
                    "SELECT state FROM chatgpt_session_send_attempts WHERE job_id=?", (job_id,)
                ).fetchone()
            if current["state"] == state:
                conn.execute("COMMIT")
                return
            changed = conn.execute(
                "UPDATE chatgpt_session_send_attempts SET state=?,updated_at=? WHERE job_id=? AND state=?",
                (state, _now(), job_id, current["state"]),
            )
            if changed.rowcount != 1:
                raise SessionOpsError("CONFLICT", "session.send attempt checkpoint changed concurrently")
            conn.execute("COMMIT")

    def _run_operation(self, row):
        if row["operation"] == "work_item.submit.v1":
            raise SessionOpsError(
                "WORK_ITEM_SUBMIT_DISABLED",
                "WorkItem submit v1 must use the private Attempt-aware worker dispatch",
            )
        tenant_id, principal_id = row["tenant_id"], row["principal_id"]
        requested = row["requested_account"] or "auto"
        prompt_path = row["prompt_path"]
        if row["operation"] == "session.create":
            return self._run_session_create(
                row,
                tenant_id=tenant_id,
                principal_id=principal_id,
                requested=requested,
                prompt_path=prompt_path,
            )
        return self._run_session_send(
            row,
            tenant_id=tenant_id,
            principal_id=principal_id,
            requested=requested,
            prompt_path=prompt_path,
        )

    def _remote_send_outcome_unknown_error(self, exc):
        remote_error = getattr(self._cli, "RemoteSendOutcomeUnknown", None)
        if remote_error is None or not isinstance(exc, remote_error):
            return None
        return SessionOpsError(
            "OUTCOME_UNKNOWN",
            str(exc) or "ChatGPT send outcome is unknown; do not retry",
            retryable=False,
            status=getattr(exc, "status", None),
        )

    def _run_session_create(
        self,
        row,
        *,
        tenant_id,
        principal_id,
        requested,
        prompt_path,
    ):
        # Re-check at execution: health can change after enqueue preflight.
        active = self._validate_create_account(requested)
        acct_lock = self._get_account_submit_lock(requested if requested != "auto" else "create_rotation")
        job_id = row["job_id"]
        create_result = {}
        previous = None
        exit_code = None
        lock_timeout_cls = getattr(self._cli, "LockTimeout", None)
        try:
            try:
                with acct_lock:
                    # WorkItem context disables anonymous fallback locally; do
                    # not mutate process-global environment for other callers.
                    previous = (self._cli.load_rotation().get("last") or {}).get("conv_id")
                    import inspect
                    create_kwargs = {
                        "result_out": create_result,
                        "work_item_context": {
                            "job_id": job_id,
                            "tenant_id": tenant_id,
                            "principal_id": principal_id,
                            "before_post": lambda account, message_id: self.mark_session_create_post_started(
                                job_id, account, message_id, allowed_accounts=self._admissible_accounts(active), attempt_id=row["active_attempt_id"]
                            ),
                            "on_submitted": lambda account, message_id, status, _headers: self.mark_session_create_submitted(
                                job_id, account, message_id, status, attempt_id=row["active_attempt_id"], initial_probe_delay_seconds=25.0
                            ),
                            "on_rate_limited": lambda account, seconds: self._cooldown_bound_account_after_429(
                                account, cooldown_seconds=seconds, scope="submit"
                            ),
                            "return_after_submitted": True,
                            "defer_sse_drain": True,
                        },
                        "account": None if requested == "auto" else requested,
                    }
                    supports_primary_pool = (
                        "primary_pool"
                        in inspect.signature(
                            self._cli.create_chat_rotating
                        ).parameters
                    )
                    retry_number = 0
                    while True:
                        # For auto, rotate the candidate priority without
                        # changing the durable attempt identity or allowed set.
                        base_pool = active
                        now_epoch = time.time()
                        if requested == "auto" and active:
                            ok = self._admissible_accounts(active)
                            if not ok: raise SessionOpsError("RESOURCE_EXHAUSTED", "no active logged-in accounts")
                            non_cooled = [a for a in ok if self._get_submit_cooldown_until(a) <= now_epoch]
                            if not non_cooled:
                                if getattr(self, "_db_lock", None) is not None:
                                    raise SessionOpsError(
                                        "RESOURCE_EXHAUSTED",
                                        "all active accounts are currently cooling down",
                                        retryable=True,
                                    )
                            else:
                                base_pool = [a for a in non_cooled if self._get_harvest_cooldown_until(a) <= now_epoch] or non_cooled
                        elif requested != "auto" and not self._admissible_accounts((requested,)): raise SessionOpsError("RESOURCE_EXHAUSTED", f"account {requested} is unavailable")
                        elif (
                            requested != "auto"
                            and getattr(self, "_db_lock", None) is not None
                            and self._get_submit_cooldown_until(requested) > now_epoch
                        ):
                            raise SessionOpsError(
                                "RESOURCE_EXHAUSTED",
                                "requested account is rate limited and cooling down",
                                retryable=True,
                            )
                        candidate_pool = base_pool
                        if requested == "auto" and base_pool and retry_number:
                            offset = retry_number % len(base_pool)
                            candidate_pool = base_pool[offset:] + base_pool[:offset]

                        if supports_primary_pool:
                            create_kwargs["primary_pool"] = candidate_pool
                            exit_code = self._cli.create_chat_rotating(
                                prompt_path, **create_kwargs
                            )
                        else:
                            with self._rotation_lock:
                                previous_pool = self._cli.ROTATION_PRIMARY
                                self._cli.ROTATION_PRIMARY = candidate_pool
                                try:
                                    exit_code = self._cli.create_chat_rotating(
                                        prompt_path, **create_kwargs
                                    )
                                finally:
                                    self._cli.ROTATION_PRIMARY = previous_pool

                        if exit_code != 4:
                            break
                        attempts = create_result.get("attempts") or []
                        last_attempt = attempts[-1] if attempts else {}
                        failure_status = last_attempt.get("status")
                        transient = (
                            last_attempt.get("stage") == "requirements"
                            and last_attempt.get("submitted") is False
                            and (
                                failure_status == 0
                                or (
                                    type(failure_status) is int
                                    and failure_status >= 500
                                )
                            )
                        )
                        if (
                            not transient
                            or retry_number >= self._pre_submit_transient_retries
                            or not self._pre_submit_retry_state_allows(
                                job_id,
                                attempt_id=row["active_attempt_id"],
                                require_prepared_receipt=True,
                            )
                        ):
                            break
                        retry_number += 1
                        delay = self._pre_submit_retry_delay(retry_number)
                        if delay:
                            self._sleep_fn(delay)
            except Exception as exc:
                outcome_error = self._remote_send_outcome_unknown_error(exc)
                if outcome_error is not None:
                    raise outcome_error from exc
                if lock_timeout_cls is not None and isinstance(exc, lock_timeout_cls):
                    # Lock acquisition timed out before any POST could be submitted.
                    if self._pre_submit_retry_state_allows(
                        job_id,
                        attempt_id=row["active_attempt_id"],
                        require_prepared_receipt=False,
                    ):
                        raise SessionOpsError(
                            "DEPENDENCY_UNAVAILABLE",
                            "account submit lock busy before conversation POST; safe to retry",
                            retryable=True,
                        ) from exc
                raise
            if exit_code == 5:
                failure = getattr(self._cli, "LAST_CREATE_FAILURE", None) or {}
                failed_account = failure.get("account")
                cooldown_seconds = failure.get("cooldown_seconds")
                quarantine_targets = (
                    (failed_account,) if failed_account in active else active
                )
                for target in quarantine_targets:
                    self._quarantine_account(
                        target,
                        "requirements HTTP 429 cooldown persistence failed; "
                        "conversation POST was not submitted",
                        cooldown_seconds=cooldown_seconds,
                    )
                raise SessionOpsError(
                    "RESOURCE_EXHAUSTED",
                    "ChatGPT requirements returned HTTP 429 before conversation POST; "
                    "cooldown persistence failed, affected account quarantined, "
                    "and this job will not retry automatically",
                    retryable=False,
                )
            if exit_code == 4:
                raise SessionOpsError(
                    "DEPENDENCY_UNAVAILABLE",
                    "ChatGPT requirements could not be obtained before the conversation POST; "
                    "no remote session create was submitted",
                    retryable=True,
                )
            conversation_id = create_result.get("conversation_id")
            account = create_result.get("account")
            terminal_cause = create_result.get("terminal_cause")
            outcomes = create_result.get("outcomes") or {}
            for failed_account in active:
                if outcomes.get(failed_account) == 401:
                    self._mark_account_auth_unavailable(
                        failed_account,
                        "ChatGPT session.create upstream HTTP 401; credentials rejected",
                    )
            sse_drain = create_result.pop("sse_drain", None)
            if terminal_cause == "SSE_DEFERRED" and sse_drain is not None:
                sse_text = sse_drain.drain()
                sse_drain = None
                peek_conv = self._cli._extract_conversation_id_from_sse(sse_text)
                sse_reply, sse_complete, _sse_detail = self._cli.ChatGPTAPI.extract_reply_sse_checked(sse_text)
                if peek_conv and sse_complete and isinstance(sse_reply, str) and sse_reply.strip():
                    conversation_id = peek_conv
                    create_result["conversation_id"] = peek_conv
                    create_result["sse_reply_text"] = sse_reply
                    create_result["sse_assistant_message_id"] = self._cli._extract_assistant_message_id_from_sse(sse_text)
                    terminal_cause = "SSE_DONE"
                else:
                    conversation_id = peek_conv
                    terminal_cause = "RECONCILE_PENDING"
            if terminal_cause == "SSE_DONE":
                sse_done_result = self._finalize_session_create_sse_done(
                    row=row,
                    job_id=job_id,
                    tenant_id=tenant_id,
                    principal_id=principal_id,
                    prompt_path=prompt_path,
                    active=active,
                    previous=previous,
                    account=account,
                    conversation_id=conversation_id,
                    create_result=create_result,
                )
                if sse_done_result is not None:
                    return sse_done_result
                terminal_cause = "RECONCILE_PENDING"
            if terminal_cause == "RECONCILE_PENDING":
                peek_conv = (
                    str(conversation_id).lower()
                    if re.fullmatch(
                        r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
                        str(conversation_id or ""),
                        re.IGNORECASE,
                    )
                    else None
                )
                if peek_conv:
                    try:
                        with self._db_lock, self._connect() as conn:
                            self._persist_session_create_receipt_conversation_id(
                                conn,
                                job_id=job_id,
                                attempt_id=row["active_attempt_id"],
                                conversation_id=peek_conv,
                            )
                    except Exception:
                        logger.debug(
                            "chatgpt_create_peek_conv_persist_skipped job_id=%s",
                            job_id,
                            exc_info=True,
                        )
                try:
                    now_ts = _now()
                    next_probe_ts = now_ts
                    if account and getattr(self, "_db_lock", None) is not None:
                        cooldown_until = self._get_harvest_cooldown_until(account)
                        if cooldown_until > time.time():
                            stagger = self._get_effective_harvest_min_interval_seconds(
                                account
                            )
                            next_probe_ts = self._format_harvest_after(
                                cooldown_until + stagger + self._jitter_fn(1.0, 3.0)
                            )
                    with self._db_lock, self._connect() as conn:
                        conn.execute(
                            "UPDATE chatgpt_job_reconciliations SET next_probe_at=?, updated_at=? "
                            "WHERE job_id=? AND state='pending'",
                            (next_probe_ts, now_ts, job_id),
                        )
                except Exception:
                    logger.debug("chatgpt_create_reconcile_probe_reset_skipped job_id=%s", job_id, exc_info=True)
                return {
                    "_reconcile_pending": True,
                    "user_message_id": None,
                    "http_status": 200,
                    "conversation_id": peek_conv,
                }
            if terminal_cause == "SUCCESS":
                if (
                    not re.fullmatch(r"[0-9a-f-]{36}", str(conversation_id or ""))
                    or conversation_id == previous
                    or account not in active
                ):
                    raise SessionOpsError("OUTCOME_UNKNOWN", "create reported success without a valid new conversation/account binding; do not retry")
                attempt_id = (
                    row["active_attempt_id"]
                    if "active_attempt_id" in row.keys()
                    else None
                )
                if attempt_id is not None:
                    with self._db_lock, self._connect() as conn:
                        self._persist_session_create_receipt_conversation_id(
                            conn,
                            job_id=job_id,
                            attempt_id=attempt_id,
                            conversation_id=conversation_id,
                        )
            elif terminal_cause == "HTTP_413":
                raise SessionOpsError("RESOURCE_EXHAUSTED", "ChatGPT rejected the create payload with HTTP 413; no conversation was created")
            elif terminal_cause == "THINKING_MODEL_UNAVAILABLE":
                raise SessionOpsError("DEPENDENCY_UNAVAILABLE", "no eligible account provided the required thinking model")
            elif terminal_cause in ("ALL_ACCOUNTS_FAILED", "ANON_FALLBACK_BLOCKED") or exit_code == 1:
                attempted_statuses = [outcomes.get(name) for name in active]
                state = self._cli.load_rotation()
                unavailable = state.get("unavailable", {})
                for failed_account in active:
                    failure_reason = str(unavailable.get(failed_account, {}).get("reason", ""))
                    if outcomes.get(failed_account) is None and "401" in failure_reason:
                        self._mark_account_auth_unavailable(
                            failed_account,
                            "ChatGPT session.create upstream HTTP 401; credentials rejected",
                        )
                result_attempts = (
                    create_result.get("attempts", [])
                    if isinstance(create_result, dict)
                    else []
                )
                strict_preflight_403 = bool(result_attempts) and all(
                    isinstance(attempt, dict)
                    and attempt.get("status") == 403
                    and attempt.get("submitted") is False
                    and attempt.get("failure_kind") == "REQUIREMENTS_PREFLIGHT_403"
                    and attempt.get("stage") == "requirements"
                    for attempt in result_attempts
                )
                if requested != "auto":
                    status = outcomes.get(requested)
                    reason = str(unavailable.get(requested, {}).get("reason", ""))
                    if status == 429 or (status is None and "429" in reason):
                        raise SessionOpsError("RESOURCE_EXHAUSTED", "explicit account is rate limited and has been cooled down", retryable=True)
                    if status == 401 or (status is None and "401" in reason):
                        raise SessionOpsError("UNAUTHENTICATED", "explicit account credentials are rejected")
                    if status == 403 and strict_preflight_403:
                        raise SessionOpsError(
                            "DEPENDENCY_UNAVAILABLE",
                            "ChatGPT requirements preflight rejected the pinned account before conversation POST",
                            retryable=True,
                        )
                    if status == 403 or (status is None and "403" in reason):
                        raise SessionOpsError("PERMISSION_DENIED", "explicit account is blocked by upstream policy")
                    if (isinstance(status, int) and status >= 500) or "requirements" in reason or "HTTP 5" in reason:
                        raise SessionOpsError("DEPENDENCY_UNAVAILABLE", "ChatGPT requirements preflight failed before conversation POST", retryable=True)
                if attempted_statuses and all(status == 429 for status in attempted_statuses):
                    raise SessionOpsError(
                        "RESOURCE_EXHAUSTED",
                        "all eligible ChatGPT accounts were rate-limited before conversation POST",
                        retryable=True,
                    )
                if attempted_statuses and all(status == 401 for status in attempted_statuses):
                    raise SessionOpsError("UNAUTHENTICATED", "all active account credentials are rejected")
                # A 403 is retryable only when the CLI explicitly
                # classified every attempted 403 as a requirements
                # preflight rejection before conversation POST.
                # Generic account 403s remain permission failures.
                strict_preflight_403 = strict_preflight_403 and all(
                    status == 403
                    for status in attempted_statuses
                    if status is not None
                )
                if strict_preflight_403:
                    raise SessionOpsError(
                        "DEPENDENCY_UNAVAILABLE",
                        "ChatGPT requirements preflight rejected all eligible accounts before conversation POST",
                        retryable=True,
                    )
                if any(status == 403 for status in attempted_statuses):
                    raise SessionOpsError("PERMISSION_DENIED", "active accounts are blocked by upstream policy")
                if any(isinstance(status, int) and status >= 500 for status in attempted_statuses):
                    raise SessionOpsError("DEPENDENCY_UNAVAILABLE", "ChatGPT requirements preflight failed before conversation POST", retryable=True)
                reasons = [str(unavailable.get(name, {}).get("reason", "")) for name in active]
                if active and all("429" in reason for reason in reasons):
                    raise SessionOpsError("RESOURCE_EXHAUSTED", "all active accounts are rate limited and have been cooled down", retryable=True)
                if active and all("401" in reason for reason in reasons):
                    raise SessionOpsError("UNAUTHENTICATED", "all active account credentials are rejected")
                if any("403" in reason for reason in reasons):
                    raise SessionOpsError("PERMISSION_DENIED", "active accounts are blocked by upstream policy")
                if any("requirements" in reason or "HTTP 5" in reason for reason in reasons):
                    raise SessionOpsError("DEPENDENCY_UNAVAILABLE", "ChatGPT requirements preflight failed before conversation POST", retryable=True)
                raise SessionOpsError(
                    "DEPENDENCY_UNAVAILABLE",
                    "all account attempts failed before an accepted conversation POST; safe to retry after recovery",
                    retryable=True,
                )
            elif terminal_cause == "OUTCOME_UNKNOWN" or exit_code == 2:
                raise SessionOpsError("OUTCOME_UNKNOWN", "session create may have reached ChatGPT but did not produce a uniquely verified result; do not retry")
            else:
                # Compatibility fallback for older CLI adapters that
                # only return the integer code and rotation state.
                state = self._cli.load_rotation()
                last = state.get("last") or {}
                if exit_code == 0:
                    conversation_id = conversation_id or last.get("conv_id")
                    account = account or last.get("account")
                if exit_code != 0 or not conversation_id or conversation_id == previous or account not in active:
                    raise SessionOpsError("OUTCOME_UNKNOWN", "session create returned without a uniquely verified result; do not retry")
            if not conversation_id or conversation_id == previous or account not in active:
                raise SessionOpsError("OUTCOME_UNKNOWN", "session create returned without a uniquely verified new conversation; do not retry")
        finally:
            leftover_drain = create_result.pop("sse_drain", None)
            if leftover_drain is not None:
                leftover_drain.close()
        return self._reconcile_session_create(row, conversation_id=conversation_id)

    def _finalize_session_create_sse_done(
        self,
        *,
        row,
        job_id,
        tenant_id,
        principal_id,
        prompt_path,
        active,
        previous,
        account,
        conversation_id,
        create_result,
    ):
        sse_conv = (
            str(conversation_id).lower()
            if re.fullmatch(
                r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
                str(conversation_id or ""),
                re.IGNORECASE,
            )
            else None
        )
        sse_reply = create_result.get("sse_reply_text")
        if (
            sse_conv
            and sse_conv != previous
            and account in active
            and isinstance(sse_reply, str)
            and sse_reply.strip()
        ):
            try:
                import hashlib as _hashlib
                api_arch = self._cli.ChatGPTAPI(account=account)
                archive_key = _hashlib.sha256(job_id.encode("utf-8")).hexdigest()[:32]
                prompt_label = os.path.basename(os.fspath(prompt_path)) if prompt_path else "prompt.txt"
                archive_path = api_arch.save_reply(
                    sse_conv, prompt_label, sse_reply, archive_key=archive_key
                )
                raw_arch = Path(archive_path).read_bytes()
                if not raw_arch:
                    raise ValueError("empty archive")
                archive_sha256 = _hashlib.sha256(raw_arch).hexdigest()
                archive_size = len(raw_arch)
                sse_result = {
                    "conversation_id": sse_conv,
                    "account": account,
                    "response_chars": len(sse_reply),
                    "reply_state": "captured",
                    "reply_source": "sse_done",
                    "archive_path": str(archive_path),
                    "archive_sha256": archive_sha256,
                    "archive_size": archive_size,
                }
                raw_asst_mid = create_result.get("sse_assistant_message_id")
                sse_asst_mid = (
                    str(raw_asst_mid).lower()
                    if isinstance(raw_asst_mid, str)
                    and re.fullmatch(
                        r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
                        raw_asst_mid,
                        re.IGNORECASE,
                    )
                    else f"sse-create-{job_id}"
                )
                attempt_id = row["active_attempt_id"]
                with self._db_lock, self._connect() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        current_job = conn.execute(
                            "SELECT * FROM chatgpt_jobs WHERE job_id=?",
                            (job_id,),
                        ).fetchone()
                        if (
                            current_job is None
                            or current_job["status"] != "running"
                            or current_job["active_attempt_id"] != attempt_id
                        ):
                            raise ValueError("job not running or active_attempt_id changed")
                        cur_rcpt = conn.execute(
                            "SELECT state,account,user_message_id,submitted_at,http_status "
                            "FROM chatgpt_session_create_receipts WHERE job_id=? AND attempt_id=?",
                            (job_id, attempt_id),
                        ).fetchone()
                        if (
                            cur_rcpt is None
                            or cur_rcpt["state"] != "SUBMITTED"
                            or cur_rcpt["account"] != account
                            or cur_rcpt["http_status"] != 200
                        ):
                            raise ValueError("receipt not in SUBMITTED state")
                        upd = conn.execute(
                            "UPDATE chatgpt_session_create_receipts "
                            "SET state='FINALIZED',conversation_id=?,archive_path=?,archive_sha256=?,archive_size=? "
                            "WHERE job_id=? AND attempt_id=? AND state='SUBMITTED' AND account=? AND http_status=200",
                            (sse_conv, str(archive_path), archive_sha256, archive_size, job_id, attempt_id, account),
                        )
                        if upd.rowcount != 1:
                            raise ValueError("receipt update raced")
                        owner = conn.execute(
                            "SELECT tenant_id,principal_id,account FROM chatgpt_session_owners WHERE conversation_id=?",
                            (sse_conv,),
                        ).fetchone()
                        if owner and (owner["tenant_id"] != tenant_id or owner["principal_id"] != principal_id or owner["account"] != account):
                            raise ValueError("ownership conflict")
                        term_at = _now()
                        conn.execute(
                            "INSERT OR IGNORE INTO chatgpt_session_owners(conversation_id,tenant_id,principal_id,account,created_at) VALUES(?,?,?,?,?)",
                            (sse_conv, tenant_id, principal_id, account, term_at),
                        )
                        link_outcome = self._auto_link_work_item_locked(
                            conn, current_job=current_job, conversation_id=sse_conv, linked_at=term_at
                        )
                        if link_outcome is not None:
                            sse_result["work_item_link"] = link_outcome
                        self._upsert_conversation_snapshot_in_conn(
                            conn,
                            conversation_id=sse_conv,
                            tenant_id=tenant_id,
                            principal_id=principal_id,
                            account=account,
                            messages=[{
                                "message_id": sse_asst_mid,
                                "role": "assistant",
                                "content": sse_reply,
                                "created_at": term_at,
                            }],
                            complete=True,
                            source="session_create_sse_done",
                            source_job_id=job_id,
                            captured_at=term_at,
                        )
                        job_upd = conn.execute(
                            "UPDATE chatgpt_jobs SET status='succeeded',phase='completed',conversation_id=?,resolved_account=?,result_json=?,completed_at=?,outcome_unknown=0,error_json=NULL,prompt_path=NULL "
                            "WHERE job_id=? AND status='running' AND active_attempt_id=?",
                            (sse_conv, account, json.dumps(sse_result), term_at, job_id, attempt_id),
                        )
                        if job_upd.rowcount != 1:
                            raise ValueError("job update raced")
                        conn.execute(
                            "UPDATE chatgpt_job_reconciliations SET state='completed',lease_holder=NULL,lease_fencing_token=NULL,updated_at=? "
                            "WHERE job_id=? AND state IN ('pending','leased')",
                            (term_at, job_id),
                        )
                        conn.execute("COMMIT")
                    except Exception:
                        conn.rollback()
                        raise
                sse_result["_terminalized"] = True
                if prompt_path:
                    self._cleanup_prompt_file(prompt_path)
                self._notify_events_dispatcher()
                self._notify_job_waiters()
                return sse_result
            except Exception:
                logger.warning(
                    "chatgpt_create_sse_done_finalize_fallback job_id=%s conv_id=%s",
                    job_id,
                    sse_conv,
                    exc_info=True,
                )
        return None

    def _run_session_send(
        self,
        row,
        *,
        tenant_id,
        principal_id,
        requested,
        prompt_path,
    ):
        conversation_id = row["conversation_id"]
        owner = self._owner(conversation_id, tenant_id, principal_id)
        account = owner["account"]
        if account not in self._active_accounts():
            raise SessionOpsError("RESOURCE_EXHAUSTED", "recorded session account is currently unavailable")
        if requested != "auto" and requested != account:
            raise SessionOpsError("CONFLICT", "requested account does not match the recorded session owner")
        def _ensure_account_send_admitted() -> None:
            rotation = self._load_rotation_state()
            if not self._admissible_accounts((account,)): raise SessionOpsError("RESOURCE_EXHAUSTED", "recorded session account is currently unavailable")
            if self._cli.is_unavailable(rotation, account) or (
                getattr(self, "_db_lock", None) is not None
                and self._get_submit_cooldown_until(account) > time.time()
            ):
                raise SessionOpsError(
                    "RESOURCE_EXHAUSTED",
                    "recorded session account is rate limited and cooling down; "
                    "conversation ownership prevents account rotation",
                    retryable=True,
                )

        def _raise_known_429_cooldown(cause: Exception | None = None) -> None:
            cooldown_persisted = self._cooldown_bound_account_after_429(
                account,
                cooldown_seconds=getattr(api, "last_failure_retry_after", None),
                scope="submit",
            )
            detail = (
                "upstream rejected send with HTTP 429; account cooldown recorded"
                if cooldown_persisted
                else "upstream rejected send with HTTP 429; account quarantined "
                     "because cooldown persistence failed"
            )
            err = SessionOpsError("RESOURCE_EXHAUSTED", detail, retryable=cooldown_persisted)
            if cause is not None:
                raise err from cause
            raise err

        _ensure_account_send_admitted()
        api = self._cli.ChatGPTAPI(account=account)
        conv_lock = self._get_conv_lock(conversation_id)
        acct_lock = self._get_account_submit_lock(account)
        send_job_id = row["job_id"] if "job_id" in row.keys() else None
        lock_timeout_cls = getattr(self._cli, "LockTimeout", None)
        @contextmanager
        def _retryable_submit_lock(lock):
            try:
                lock.__enter__()
            except Exception as exc:
                if lock_timeout_cls is not None and isinstance(exc, lock_timeout_cls):
                    raise SessionOpsError(
                        "DEPENDENCY_UNAVAILABLE",
                        "account submit lock busy before conversation POST; safe to retry",
                        retryable=True,
                    ) from exc
                raise
            try:
                yield
            except BaseException as exc:
                if not lock.__exit__(type(exc), exc, exc.__traceback__):
                    raise
            else:
                lock.__exit__(None, None, None)

        with conv_lock, _retryable_submit_lock(acct_lock):
            _ensure_account_send_admitted()
            local_tail_id = None
            if self.enable_async_harvest:
                try:
                    base_asst_count = None
                    with self._connect() as conn:
                        snap_row = conn.execute(
                            "SELECT messages_json, complete FROM chatgpt_conversation_snapshots "
                            "WHERE conversation_id=? AND tenant_id=? AND principal_id=? AND account=?",
                            (conversation_id, tenant_id, principal_id, account),
                        ).fetchone()
                    if snap_row is not None and snap_row["messages_json"]:
                        snap_msgs = json.loads(snap_row["messages_json"])
                        if isinstance(snap_msgs, list):
                            base_asst_count = sum(
                                1 for m in snap_msgs
                                if isinstance(m, dict) and m.get("role") == "assistant"
                            )
                            if bool(snap_row["complete"]) and snap_msgs and isinstance(snap_msgs[-1], dict):
                                cand_id = snap_msgs[-1].get("message_id") or snap_msgs[-1].get("id")
                                if isinstance(cand_id, str) and cand_id.strip() and not cand_id.startswith("sse-create-"):
                                    local_tail_id = cand_id.strip()
                    if base_asst_count is not None:
                        with self._db_lock, self._connect() as conn:
                            conn.execute(
                                "UPDATE chatgpt_jobs SET base_asst_count=? WHERE job_id=? AND status='running'",
                                (base_asst_count, row["job_id"]),
                            )
                except Exception:
                    pass
                api.fast_submit = True
                api.last_fast_submit_acked = False
                api._skip_pre_post_tail = True
                if local_tail_id:
                    api._prefetched_tail = local_tail_id
            retry_number = 0
            while True:
                if retry_number > 0:
                    api = self._cli.ChatGPTAPI(account=account)
                    if self.enable_async_harvest:
                        api.fast_submit = True
                        api.last_fast_submit_acked = False
                        api._skip_pre_post_tail = True
                        if local_tail_id:
                            api._prefetched_tail = local_tail_id
                send_exception = None
                try:
                    # Commit before entering the adapter that may issue POST.
                    # A crash from this point onward is conservatively uncertain.
                    self._set_session_send_attempt_state(send_job_id, "DISPATCH_ARMED")
                    status, path, conv = self._cli.send_prompt(
                        api, conversation_id, prompt_path
                    )
                except Exception as exc:
                    outcome_error = self._remote_send_outcome_unknown_error(exc)
                    if outcome_error is not None:
                        raise outcome_error from exc
                    send_exception = exc
                    failure_status = getattr(api, "last_failure_status", None)
                    if failure_status is None:
                        failure_status = getattr(api, "last_status", 0)
                    status = failure_status

                failure_status = getattr(api, "last_failure_status", None)
                effective_status = status if failure_status is None else failure_status
                transient = (
                    self._is_pre_submit_transient_requirements_failure(
                        api, status
                    )
                    and effective_status == 0
                )
                known_not_submitted = self._is_known_not_submitted(api, status)
                may_retry = (
                    transient
                    and retry_number < self._pre_submit_transient_retries
                    and known_not_submitted
                    and self._pre_submit_retry_state_allows(row["job_id"])
                )
                if known_not_submitted:
                    # Persist proof that this dispatch did not reach POST. If
                    # retrying, re-arm through PREPARED in a separate durable
                    # checkpoint; the SQLite transition trigger remains strict.
                    self._set_session_send_attempt_state(send_job_id, "NOT_SUBMITTED")
                if not may_retry:
                    if send_exception is not None:
                        if known_not_submitted:
                            if status == 429:
                                _raise_known_429_cooldown(send_exception)
                            raise self._known_send_failure(api, status) from send_exception
                        raise send_exception
                    break

                # Explicitly transition NOT_SUBMITTED -> PREPARED before the
                # next iteration attempts PREPARED -> DISPATCH_ARMED.
                self._set_session_send_attempt_state(send_job_id, "PREPARED")
                retry_number += 1
                delay = self._pre_submit_retry_delay(retry_number)
                if delay:
                    self._sleep_fn(delay)
            if status == 429 and self._is_known_not_submitted(api, status):
                # Persist cooldown before releasing acct_lock so queued waiters re-check cleanly.
                _raise_known_429_cooldown()
        if (
            self.enable_async_harvest
            and status == 200
            and getattr(api, "last_fast_submit_acked", False)
            and getattr(conv, "reply_complete", None) is not True
        ):
            self._store_owner(conversation_id, tenant_id, principal_id, account)
            return {"_harvest_pending": True, "conversation_id": conversation_id, "account": account}
        if self._is_known_not_submitted(api, status):
            # API certainty is lower-level evidence only. Receipt/Attempt state
            # is separately guarded by the Option A transition trigger; a
            # POST_STARTED receipt is never downgraded by this classification.
            if status == 401:
                self._mark_account_auth_unavailable(
                    account,
                    "ChatGPT upstream HTTP 401 before conversation POST; credentials rejected",
                )
            raise self._known_send_failure(api, status)
        if (
            status != 200
            or getattr(conv, "send_truncated", False)
            or getattr(conv, "reply_complete", None) is not True
        ):
            raise SessionOpsError("OUTCOME_UNKNOWN", "send was not confirmed complete; do not retry automatically")
        reply = getattr(api, "_last_reply_text", None)
        import hashlib
        result = {
            "conversation_id": conversation_id,
            "account": account,
            "response_chars": len(reply) if isinstance(reply, str) else None,
            "reply_sha256": hashlib.sha256(reply.encode("utf-8")).hexdigest() if isinstance(reply, str) else None,
            "reply_state": "captured" if isinstance(reply, str) else "unavailable",
            "reply_source": "upstream_cli" if isinstance(reply, str) else None,
            "receipt_durable": bool(path),
        }
        if isinstance(reply, str) and row["operation"] == "session.send":
            result["_harvest_reply"] = reply
        return result

    def _store_owner(self, conversation_id, tenant_id, principal_id, account):
        with self._db_lock, self._connect() as conn:
            conn.execute("INSERT OR IGNORE INTO chatgpt_session_owners VALUES(?,?,?,?,?)", (conversation_id, tenant_id, principal_id, account, _now()))

    def _owner(self, conversation_id, tenant_id, principal_id):
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM chatgpt_session_owners WHERE conversation_id=?", (conversation_id,)).fetchone()
        if not row or row["tenant_id"] != tenant_id or row["principal_id"] != principal_id:
            raise SessionOpsError("NOT_FOUND", "conversation not found")
        return dict(row)
