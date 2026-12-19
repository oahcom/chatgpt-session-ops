"""Domain mixin: operation_runner."""

from __future__ import annotations

from contextlib import contextmanager
from .common import *  # noqa: F401,F403
from .session_create_runner import SessionCreateRunnerMixin
from .cooldown_deferral import (
    get_send_cooldown_max_wait_seconds,
    resolve_deferrable_account_cooldown_until,
    wait_for_account_cooldown_or_raise,
)


class OperationRunnerMixin(SessionCreateRunnerMixin):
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
        """
        rows, complete = self._cli._scan_mapping(raw)
        if require_complete and not complete:
            return [], False
        try:
            data = json.loads(raw) if isinstance(raw, str) else None
        except Exception:
            data = None
        mapping = data.get("mapping") if isinstance(data, dict) else None
        if not isinstance(mapping, dict) or not mapping:
            # Preserve mock/unit-test compatibility when _scan_mapping is patched
            # with synthetic non-mapping or empty-mapping raw payloads.
            fallback = [
                (0.0, txt) for _mid, role, txt in rows
                if role == "assistant" and isinstance(txt, str)
            ]
            return fallback, bool(complete)

        completed: list[tuple[float, str]] = []
        for node in mapping.values():
            if not isinstance(node, dict):
                continue
            msg = node.get("message")
            if not isinstance(msg, dict):
                continue
            author = msg.get("author")
            if not isinstance(author, dict) or author.get("role") != "assistant":
                continue
            if "status" in msg and msg.get("status") != "finished_successfully":
                continue
            if "end_turn" in msg and msg.get("end_turn") is not True:
                continue
            recipient = msg.get("recipient")
            if recipient is not None and recipient != "all":
                continue
            content = msg.get("content")
            if not isinstance(content, dict):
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
                continue
            texts, structured, malformed = self._cli._split_parts(parts)
            if malformed or structured:
                continue
            text = self._cli._assistant_text(texts)
            if not text:
                continue
            _ok, ctime = self._cli._as_ctime(msg.get("create_time"))
            completed.append((ctime, text))
        completed.sort(key=lambda item: item[0])
        return completed, bool(complete)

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
        gemini_result = self._maybe_dispatch_gemini(row)
        if gemini_result is not None:
            return gemini_result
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
        def _ensure_account_send_admitted(*, allow_wait: bool = False) -> None:
            if not self._admissible_accounts((account,)):
                raise SessionOpsError("RESOURCE_EXHAUSTED", "recorded session account is currently unavailable")
            self._wait_for_account_cooldown_or_raise(
                account,
                error_detail=(
                    "recorded session account is rate limited and cooling down; "
                    "conversation ownership prevents account rotation"
                ),
                include_rotation=True,
                allow_wait=allow_wait,
                cooldown_scope="submit",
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

        _ensure_account_send_admitted(allow_wait=True)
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
            _ensure_account_send_admitted(allow_wait=False)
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
            raw_user_message_id = getattr(api, "last_user_message_id", None)
            user_message_id = (
                raw_user_message_id.strip()
                if isinstance(raw_user_message_id, str) and raw_user_message_id.strip()
                else None
            )
            self._store_owner(conversation_id, tenant_id, principal_id, account)
            return {
                "_harvest_pending": True,
                "conversation_id": conversation_id,
                "account": account,
                "user_message_id": user_message_id,
            }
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

    def _get_send_cooldown_max_wait_seconds(self) -> float:
        return get_send_cooldown_max_wait_seconds(self)

    def _resolve_deferrable_account_cooldown_until(
        self, account: str, *, include_rotation: bool = True, cooldown_scope: str = "harvest"
    ) -> tuple[bool, float | None]:
        return resolve_deferrable_account_cooldown_until(
            self, account, include_rotation=include_rotation, cooldown_scope=cooldown_scope
        )

    def _wait_for_account_cooldown_or_raise(
        self,
        account: str,
        *,
        error_detail: str,
        include_rotation: bool = True,
        allow_wait: bool = True,
        cooldown_scope: str = "harvest",
    ) -> None:
        wait_for_account_cooldown_or_raise(
            self,
            account,
            error_detail=error_detail,
            include_rotation=include_rotation,
            allow_wait=allow_wait,
            cooldown_scope=cooldown_scope,
        )
