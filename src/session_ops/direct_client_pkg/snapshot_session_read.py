"""Domain mixin: snapshot_session_read."""

from __future__ import annotations

from .common import *  # noqa: F401,F403


class SnapshotSessionReadMixin:
    @staticmethod
    def _paginate_normalized_messages(
        *,
        conversation_id: str,
        raw_messages: list[dict[str, Any]],
        complete: bool,
        after_message_id: str | None = None,
        limit: int = 20,
        content_offset: int = 0,
        message_id: str | None = None,
    ) -> dict[str, Any]:
        messages = []
        found_anchor = after_message_id is None
        for item in raw_messages:
            row_message_id = str(item.get("message_id")) if item.get("message_id") is not None else ""
            role = item.get("role")
            content = item.get("content")
            if after_message_id is not None and not found_anchor:
                if row_message_id == after_message_id:
                    found_anchor = True
                continue
            if after_message_id is not None and row_message_id == after_message_id:
                continue
            if role not in ("user", "assistant", "system", "tool") or not row_message_id:
                continue
            messages.append({
                "message_id": row_message_id,
                "role": role,
                "content": content,
                "created_at": item.get("created_at"),
            })
        if after_message_id is not None and not found_anchor:
            raise SessionOpsError("INVALID_ARGUMENT", "after_message_id was not found in the conversation")
        if message_id is not None:
            messages = [message for message in messages if message["message_id"] == message_id]
            if not messages:
                raise SessionOpsError("INVALID_ARGUMENT", "message_id was not found in the conversation")
        page = (
            messages[-1:] if message_id is not None
            else messages[-limit:] if after_message_id is None
            else messages[:limit]
        )
        candidates = (
            messages[:-1] if message_id is not None
            else messages[:-len(page)] if after_message_id is None and page
            else messages[len(page):]
        )
        next_after = (
            page[-1]["message_id"]
            if after_message_id is not None and candidates and page else None
        )
        remaining = _facade_attr("SESSION_READ_CONTENT_BUDGET_BYTES", SESSION_READ_CONTENT_BUDGET_BYTES)
        content_was_truncated = False
        original_page_len = len(page)
        indexed_page = list(enumerate(page))
        allocation_order = (
            list(reversed(indexed_page))
            if after_message_id is None and message_id is None and limit > 1
            else indexed_page
        )
        included_indices = set()
        for idx, message in allocation_order:
            metadata_overhead = _message_metadata_budget_bytes(message)
            if included_indices and remaining < metadata_overhead:
                content_was_truncated = True
                break
            content = message["content"]
            if not isinstance(content, str):
                raise SessionOpsError(
                    "DEPENDENCY_UNAVAILABLE", "conversation message content is malformed"
                )
            start = min(content_offset, len(content))
            if not included_indices and remaining < metadata_overhead and not content[start:]:
                content_was_truncated = True
                break
            overhead = metadata_overhead
            content_budget = max(0, remaining - overhead)
            prefix, consumed, truncated, raw_used, json_used = (
                _utf8_prefix_by_budget(content[start:], content_budget)
            )
            if content[start:] and consumed == 0:
                content_was_truncated = True
                break
            message["content"] = prefix
            included_indices.add(idx)
            remaining -= overhead + max(raw_used, json_used)
            if truncated:
                content_was_truncated = True
                message["content_truncated"] = True
                message["next_content_offset"] = start + consumed
                message["total_chars"] = len(content)
        page = [message for idx, message in indexed_page if idx in included_indices]
        if len(page) < original_page_len:
            content_was_truncated = True
            if after_message_id is not None and page:
                next_after = page[-1]["message_id"]

        result = {
            "conversation_id": conversation_id,
            "messages": page,
            "complete": bool(complete),
            "next_after_message_id": next_after,
        }
        if len(page) == 1 and page[0].get("content_truncated"):
            result["content_truncated"] = True
            result["next_content_offset"] = page[0]["next_content_offset"]
            result["total_chars"] = page[0]["total_chars"]
            result["content_message_id"] = page[0]["message_id"]
        elif content_was_truncated:
            result["content_truncated"] = True
        if message_id is not None and not page:
            raise SessionOpsError("INVALID_ARGUMENT", "message_id was not found in the conversation")
        return result

    def list_sessions(self, *, principal_id, tenant_id, page_size=25, cursor=None):
        offset = int(cursor or 0)
        if offset < 0 or offset > 1000000:
            raise SessionOpsError("INVALID_ARGUMENT", "invalid cursor")
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM chatgpt_session_owners WHERE tenant_id=? AND principal_id=? ORDER BY created_at DESC,conversation_id LIMIT ? OFFSET ?", (tenant_id, principal_id, page_size + 1, offset)).fetchall()
        has_more = len(rows) > page_size
        rows = rows[:page_size]
        return {"items": [{"conversation_id": r["conversation_id"], "account": r["account"], "created_at": r["created_at"], "last_message_at": None, "message_count": None} for r in rows], "next_cursor": str(offset + page_size) if has_more else None}

    def read_session(
        self, *, principal_id, tenant_id, conversation_id,
        after_message_id=None, limit=20, content_offset=0, message_id=None,
        _refresh_timeout_seconds=None,
    ):
        if (
            isinstance(content_offset, bool)
            or not isinstance(content_offset, int)
            or content_offset < 0
        ):
            raise SessionOpsError(
                "INVALID_ARGUMENT", "content_offset must be a non-negative integer"
            )
        if content_offset > 0 and limit != 1:
            raise SessionOpsError(
                "INVALID_ARGUMENT", "content_offset > 0 requires limit=1"
            )
        if content_offset > 0 and message_id is None:
            raise SessionOpsError(
                "INVALID_ARGUMENT", "content_offset > 0 requires message_id"
            )
        if message_id is not None and (
            not isinstance(message_id, str) or not 1 <= len(message_id) <= 256
        ):
            raise SessionOpsError(
                "INVALID_ARGUMENT", "message_id must contain 1..256 characters"
            )
        owner = self._owner(conversation_id, tenant_id, principal_id)
        if owner["account"] == "gemini":
            return self._read_gemini_session(
                conversation_id=conversation_id, tenant_id=tenant_id, principal_id=principal_id,
                after_message_id=after_message_id, limit=limit, content_offset=content_offset, message_id=message_id,
            )
        def cached_fallback():
            with self._connect() as conn:
                cached = self._read_fresh_snapshot_messages(
                    conn,
                    conversation_id=conversation_id,
                    tenant_id=tenant_id,
                    principal_id=principal_id,
                    account=owner["account"],
                )
            if cached is None:
                return None
            messages, complete = cached
            try:
                return self._paginate_normalized_messages(
                    conversation_id=conversation_id,
                    raw_messages=messages,
                    complete=complete,
                    after_message_id=after_message_id,
                    limit=limit,
                    content_offset=content_offset,
                    message_id=message_id,
                )
            except SessionOpsError as exc:
                if exc.code == "INVALID_ARGUMENT":
                    return None
                raise
        if self.execution_mode == "gateway":
            with self._connect() as conn:
                fresh = self._read_fresh_snapshot_messages(
                    conn,
                    conversation_id=conversation_id,
                    tenant_id=tenant_id,
                    principal_id=principal_id,
                    account=owner["account"],
                )
                if fresh is not None:
                    cached_messages, cached_complete = fresh
                    return self._paginate_normalized_messages(
                        conversation_id=conversation_id,
                        raw_messages=cached_messages,
                        complete=cached_complete,
                        after_message_id=after_message_id,
                        limit=limit,
                        content_offset=content_offset,
                        message_id=message_id,
                    )
            try:
                hb = self.worker_heartbeat_snapshot()
            except sqlite3.OperationalError as exc:
                logger.warning(
                    "Unable to read worker heartbeat snapshot before snapshot refresh",
                    exc_info=True,
                )
                raise SessionOpsError(
                    "DEPENDENCY_UNAVAILABLE",
                    "worker heartbeat check unavailable; snapshot refresh unavailable",
                    retryable=True,
                ) from exc
            if not hb.get("present") or hb.get("stale"):
                raise SessionOpsError(
                    "DEPENDENCY_UNAVAILABLE",
                    "worker heartbeat is stale; snapshot refresh unavailable",
                    retryable=True,
                )
            target_gen = self._enqueue_snapshot_refresh(
                conversation_id=conversation_id,
                tenant_id=tenant_id,
                principal_id=principal_id,
                account=owner["account"],
            )
            timeout_s = (
                float(_refresh_timeout_seconds)
                if _refresh_timeout_seconds is not None
                else float(CHATGPT_SNAPSHOT_REFRESH_DEFAULT_TIMEOUT_SECONDS)
            )
            deadline = time.monotonic() + max(0.05, timeout_s)
            poll_interval = CHATGPT_SNAPSHOT_REFRESH_POLL_INTERVAL_SECONDS
            last_hb_check = time.monotonic()
            while True:
                with self._connect() as conn:
                    req_row = conn.execute(
                        "SELECT status, completed_gen, failed_gen, error_code, error_detail, retryable "
                        "FROM chatgpt_snapshot_refresh_requests WHERE conversation_id=?",
                        (conversation_id,),
                    ).fetchone()
                    if req_row is not None and int(req_row["completed_gen"] or 0) >= target_gen:
                        snap_row = conn.execute(
                            "SELECT * FROM chatgpt_conversation_snapshots WHERE conversation_id=?",
                            (conversation_id,),
                        ).fetchone()
                        if (
                            snap_row is not None
                            and snap_row["tenant_id"] == tenant_id
                            and snap_row["principal_id"] == principal_id
                            and snap_row["account"] == owner["account"]
                        ):
                            cached_messages = json.loads(snap_row["messages_json"])
                            return self._paginate_normalized_messages(
                                conversation_id=conversation_id,
                                raw_messages=cached_messages,
                                complete=bool(snap_row["complete"]),
                                after_message_id=after_message_id,
                                limit=limit,
                                content_offset=content_offset,
                                message_id=message_id,
                            )
                        raise SessionOpsError(
                            "DEPENDENCY_UNAVAILABLE",
                            "refreshed conversation snapshot is unavailable",
                            retryable=True,
                        )
                    if req_row is not None and int(req_row["failed_gen"] or 0) >= target_gen:
                        if (req_row["error_code"] or "") == "RESOURCE_EXHAUSTED":
                            cached = cached_fallback()
                            if cached is not None: return cached
                        raise SessionOpsError(
                            req_row["error_code"] or "DEPENDENCY_UNAVAILABLE",
                            req_row["error_detail"] or "conversation snapshot refresh failed",
                            retryable=bool(req_row["retryable"]),
                        )
                if self._closed or time.monotonic() >= deadline:
                    raise SessionOpsError(
                        "TIMEOUT",
                        "conversation snapshot refresh timed out waiting for worker",
                        retryable=True,
                    )
                now_mono = time.monotonic()
                if now_mono - last_hb_check >= CHATGPT_SNAPSHOT_REFRESH_HEARTBEAT_CHECK_INTERVAL_SECONDS:
                    last_hb_check = now_mono
                    try:
                        hb_now = self.worker_heartbeat_snapshot()
                    except sqlite3.OperationalError as exc:
                        logger.warning(
                            "Unable to read worker heartbeat snapshot while waiting for snapshot refresh",
                            exc_info=True,
                        )
                        raise SessionOpsError(
                            "DEPENDENCY_UNAVAILABLE",
                            "worker heartbeat check unavailable while waiting for snapshot refresh",
                            retryable=True,
                        ) from exc
                    if not hb_now.get("present") or hb_now.get("stale"):
                        raise SessionOpsError(
                            "DEPENDENCY_UNAVAILABLE",
                            "worker heartbeat became stale while waiting for snapshot refresh",
                            retryable=True,
                        )
                time.sleep(min(poll_interval, max(0.01, deadline - time.monotonic())))
                poll_interval = min(
                    CHATGPT_SNAPSHOT_REFRESH_POLL_MAX_INTERVAL_SECONDS,
                    round(poll_interval * 1.5, 3),
                )

        account = owner["account"]
        if account not in self._active_accounts():
            raise SessionOpsError("RESOURCE_EXHAUSTED", "recorded session account is currently unavailable")
        api = self._cli.ChatGPTAPI(account=account)
        with self._get_harvest_get_lock(account):
            if self._get_harvest_cooldown_until(account) > time.time():
                cached = cached_fallback()
                if cached is not None: return cached
                raise SessionOpsError(
                    "RESOURCE_EXHAUSTED",
                    "recorded session account is cooling down",
                    retryable=True,
                )
            if self._get_harvest_pacing_until(account) > time.time():
                cached = cached_fallback()
                if cached is not None: return cached
                raise SessionOpsError(
                    "RESOURCE_EXHAUSTED",
                    "recorded session account is pacing upstream reads",
                    retryable=True,
                )
            try:
                _tail, raw, status, upstream_error = api.live_tail_once(
                    conversation_id,
                    timeout=CHATGPT_READ_HTTP_TIMEOUT_SECONDS,
                )
            finally:
                self._record_harvest_account_get(account)
        if status != 200:
            detail = f"upstream conversation read returned HTTP {status}"
            if status == 401:
                self._mark_account_auth_unavailable(
                    owner["account"],
                    "ChatGPT conversation read upstream HTTP 401; credentials rejected",
                )
                raise SessionOpsError("UNAUTHENTICATED", detail)
            if status == 429:
                cooldown_seconds = self._retry_after_seconds(api, upstream_error)
                cooldown_persisted = self._cooldown_bound_account_after_429(
                    owner["account"], cooldown_seconds=cooldown_seconds, scope="harvest"
                )
                cached = cached_fallback()
                if cached is not None: return cached
                raise SessionOpsError(
                    "RESOURCE_EXHAUSTED",
                    detail + ("; pinned account cooldown recorded" if cooldown_persisted
                              else "; pinned account quarantined because cooldown persistence failed"),
                    retryable=cooldown_persisted,
                )
            if status == 404:
                raise SessionOpsError("NOT_FOUND", detail)
            if self._is_upstream_read_timeout(status, upstream_error):
                raise SessionOpsError("TIMEOUT", "upstream conversation read timed out")
            raise SessionOpsError("DEPENDENCY_UNAVAILABLE", detail)
        if not raw:
            raise SessionOpsError("DEPENDENCY_UNAVAILABLE", "conversation read returned no mapping")
        normalized_messages, complete = self._normalize_raw_conversation(raw)
        try:
            with self._db_lock, self._connect() as conn:
                self._upsert_conversation_snapshot_in_conn(
                    conn,
                    conversation_id=conversation_id,
                    tenant_id=tenant_id,
                    principal_id=principal_id,
                    account=owner["account"],
                    messages=normalized_messages,
                    complete=complete,
                    source="direct_read",
                    source_job_id=None,
                )
        except Exception:
            logger.warning(
                "chatgpt_direct_read_snapshot_backfill_failed conv_id=%s",
                conversation_id,
                exc_info=True,
            )
        return self._paginate_normalized_messages(
            conversation_id=conversation_id,
            raw_messages=normalized_messages,
            complete=complete,
            after_message_id=after_message_id,
            limit=limit,
            content_offset=content_offset,
            message_id=message_id,
        )
