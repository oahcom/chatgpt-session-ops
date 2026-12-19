"""Domain mixin: harvest_memory."""

from __future__ import annotations

from .common import *  # noqa: F401,F403


class HarvestMemoryMixin:
    def _verified_harvest_capability_snapshot(
        self, *, work_item_id: str, session_id: str
    ):
        """Build a write capability only from the current durable ownership state."""
        from src.session_ops.capability import CapabilityAuthoritySnapshot

        with self._connect() as conn:
            links = conn.execute(
                """
                SELECT s.work_item_id, o.tenant_id, o.owner_principal_id
                FROM session_links s
                JOIN work_item_owners o ON o.work_item_id = s.work_item_id
                WHERE s.session_id = ?
                  AND s.unlinked_at IS NULL
                """,
                (session_id,),
            ).fetchall()
            session_owner = conn.execute(
                """
                SELECT tenant_id, principal_id
                FROM chatgpt_session_owners
                WHERE conversation_id = ?
                """,
                (session_id,),
            ).fetchone()

        if len(links) != 1 or not session_owner:
            return None

        owner = links[0]
        if (
            owner["work_item_id"] != work_item_id
            or owner["tenant_id"] != session_owner["tenant_id"]
            or owner["owner_principal_id"] != session_owner["principal_id"]
        ):
            return None

        return CapabilityAuthoritySnapshot(
            principal_id=owner["owner_principal_id"],
            tenant_id=owner["tenant_id"],
            work_item_id=work_item_id,
            session_id=session_id,
            scope="write",
            session_link_active=True,
        )

    def _persist_harvest_memory(self, row: Any, reply: str, *, captured_at: str | None = None) -> None:
        """Persist a successful harvest independently of the Job terminal state."""
        if not self.memory_adapter_command or not isinstance(reply, str) or not reply.strip():
            return
        from src.session_ops.memory_adapter_client import (
            build_memory_adapter_client, MemoryAdapterError, MemoryProvenance,
            _compute_payload_digest,
        )
        from src.session_ops.capability import CapabilityAuthoritySnapshot
        args = json.loads(row["arguments_json"] or "{}")
        work_item_id = args.get("work_item_id") if isinstance(args, dict) else None
        if not work_item_id and row["operation"] == "work_item.submit.v1":
            with self._connect() as conn:
                attempt = conn.execute(
                    "SELECT work_item_id FROM chatgpt_work_item_attempts WHERE job_id=?",
                    (row["job_id"],),
                ).fetchone()
            work_item_id = attempt["work_item_id"] if attempt else None
        if not row["conversation_id"]:
            return
        with self._connect() as conn:
            links = conn.execute(
                "SELECT s.work_item_id,o.tenant_id,o.owner_principal_id FROM session_links s "
                "JOIN work_item_owners o ON o.work_item_id=s.work_item_id "
                "WHERE s.session_id=? AND s.unlinked_at IS NULL",
                (row["conversation_id"],),
            ).fetchall()
            owner = links[0] if len(links) == 1 else None
            if not work_item_id and row["operation"] == "session.send" and owner:
                work_item_id = owner["work_item_id"]
            session_owner = conn.execute(
                "SELECT tenant_id,principal_id FROM chatgpt_session_owners WHERE conversation_id=?",
                (row["conversation_id"],),
            ).fetchone()
        if (not session_owner or session_owner["tenant_id"] != row["tenant_id"]
                or session_owner["principal_id"] != row["principal_id"]):
            raise SessionOpsError("PERMISSION_DENIED", "harvest WorkItem/session scope is not owned by this Job")
        if not work_item_id and not links:
            if row["operation"] != "work_item.submit.v1":
                return
            raise SessionOpsError("PERMISSION_DENIED", "harvest WorkItem/session scope is not owned by this Job")
        if (not work_item_id or len(links) != 1 or not owner
                or owner["work_item_id"] != work_item_id
                or owner["tenant_id"] != row["tenant_id"]
                or owner["owner_principal_id"] != row["principal_id"]):
            raise SessionOpsError("PERMISSION_DENIED", "harvest WorkItem/session scope is not owned by this Job")
        captured_at = captured_at or row["completed_at"] or _now()
        key = "so-harvest-" + hashlib.sha256(row["job_id"].encode()).hexdigest()[:48]
        request_id = key
        provenance = MemoryProvenance("execution_result", row["job_id"], captured_at)
        metadata = {
            "job_id": row["job_id"],
            "reply_source": "assistant_harvest",
            "confidentiality_level": "private",
        }
        digest = _compute_payload_digest(
            content=reply, metadata=metadata, provenance=provenance,
            session_id=row["conversation_id"], work_item_id=work_item_id,
        )
        payload = {"work_item_id": work_item_id, "session_id": row["conversation_id"],
                   "content": reply, "provenance": {"source_type": provenance.source_type,
                   "source_id": provenance.source_id, "captured_at": provenance.captured_at},
                   "metadata": metadata}
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        with self._db_lock, self._connect() as conn:
            inserted = conn.execute("INSERT OR IGNORE INTO chatgpt_memory_harvests "
                         "(job_id,work_item_id,session_id,idempotency_key,payload_digest,payload_json,status,memory_id,request_id,updated_at) "
                         "VALUES(?,?,?,?,?,?,'OUTCOME_UNKNOWN',NULL,?,?)",
                         (row["job_id"], work_item_id, row["conversation_id"], key, digest, encoded, request_id, _now()))
            saved = conn.execute("SELECT * FROM chatgpt_memory_harvests WHERE job_id=?", (row["job_id"],)).fetchone()
        if saved["payload_digest"] != digest or saved["payload_json"] != encoded:
            raise SessionOpsError("CONFLICT", "harvest memory identity changed for an existing Job")
        if saved["status"] in ("PERSISTED", "FAILED"):
            return
        client = build_memory_adapter_client(
            self.memory_adapter_command,
            timeout_seconds=20,
            capability_key=getattr(self, "memory_capability_key", None),
            capability_signer=getattr(self, "memory_capability_signer", None),
            capability_enabled=getattr(self, "memory_capability_enabled", None),
        )
        try:
            store_kwargs = dict(
                work_item_id=work_item_id,
                session_id=row["conversation_id"],
                content=reply,
                provenance=provenance,
                metadata=payload["metadata"],
                idempotency_key=key,
                payload_digest=digest,
                request_id=request_id,
            )
            if client.capability_enabled:
                store_kwargs["capability_snapshot"] = CapabilityAuthoritySnapshot(
                    principal_id=owner["owner_principal_id"],
                    tenant_id=owner["tenant_id"],
                    work_item_id=work_item_id,
                    session_id=row["conversation_id"],
                    scope="write",
                    session_link_active=True,
                )
            stored = client.store(**store_kwargs)
            state, memory_id = "PERSISTED", stored.memory_id
        except MemoryAdapterError as exc:
            if exc.code not in {"ADAPTER_TIMEOUT", "ADAPTER_UNAVAILABLE", "ADAPTER_CRASHED", "SERIALIZATION_ERROR"}:
                state, memory_id = "FAILED", None
            else:
                state, memory_id = "OUTCOME_UNKNOWN", None
        with self._db_lock, self._connect() as conn:
            conn.execute("UPDATE chatgpt_memory_harvests SET status=?,memory_id=?,updated_at=? WHERE job_id=? AND status='OUTCOME_UNKNOWN'",
                         (state, memory_id, _now(), row["job_id"]))

    def reconcile_memory_harvests(
        self, *, limit: int = 50, max_duration_seconds: float | None = None,
        per_item_timeout_seconds: float = 20.0,
        min_age_seconds: float = 0.0,
    ) -> int:
        """Reconcile durable ambiguous MA writes without changing Job status."""
        if not self.memory_adapter_command:
            return 0
        from src.session_ops.memory_adapter_client import (
            MemoryAdapterError, MemoryProvenance, build_memory_adapter_client,
        )
        clamped_limit = max(1, min(int(limit), 500))
        with self._connect() as conn:
            if min_age_seconds > 0:
                cutoff = (
                    datetime.now(timezone.utc) - timedelta(seconds=min_age_seconds)
                ).strftime("%Y-%m-%dT%H:%M:%SZ")
                rows = conn.execute(
                    "SELECT * FROM chatgpt_memory_harvests WHERE status='OUTCOME_UNKNOWN' "
                    "AND updated_at <= ? ORDER BY updated_at,job_id LIMIT ?",
                    (cutoff, clamped_limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM chatgpt_memory_harvests WHERE status='OUTCOME_UNKNOWN' "
                    "ORDER BY updated_at,job_id LIMIT ?",
                    (clamped_limit,),
                ).fetchall()
        if not rows:
            return 0
        client = build_memory_adapter_client(
            self.memory_adapter_command,
            timeout_seconds=per_item_timeout_seconds,
            capability_key=getattr(self, "memory_capability_key", None),
            capability_signer=getattr(self, "memory_capability_signer", None),
            capability_enabled=getattr(self, "memory_capability_enabled", None),
        )
        deadline = (
            time.monotonic() + max_duration_seconds
            if max_duration_seconds is not None else None
        )
        changed = 0
        for item in rows:
            if getattr(self, "_closed", False):
                break
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining < 0.1:
                    break
                client.timeout_seconds = min(
                    float(per_item_timeout_seconds), remaining
                )
            try:
                payload = json.loads(item["payload_json"])
                store_kwargs = dict(
                    work_item_id=item["work_item_id"],
                    session_id=item["session_id"],
                    content=payload["content"],
                    provenance=MemoryProvenance(**payload["provenance"]),
                    metadata=payload["metadata"],
                    idempotency_key=item["idempotency_key"],
                    payload_digest=item["payload_digest"],
                    request_id=item["idempotency_key"],
                )
                if client.capability_enabled:
                    snapshot = self._verified_harvest_capability_snapshot(
                        work_item_id=item["work_item_id"],
                        session_id=item["session_id"],
                    )
                    if snapshot is None:
                        with self._db_lock, self._connect() as conn:
                            conn.execute(
                                "UPDATE chatgpt_memory_harvests SET updated_at=? WHERE job_id=? AND status='OUTCOME_UNKNOWN'",
                                (_now(), item["job_id"]),
                            )
                        continue
                    store_kwargs["capability_snapshot"] = snapshot
                stored = client.store(**store_kwargs)
                state, memory_id = "PERSISTED", stored.memory_id
            except MemoryAdapterError as exc:
                if exc.code not in {
                    "ADAPTER_TIMEOUT", "ADAPTER_UNAVAILABLE",
                    "ADAPTER_CRASHED", "SERIALIZATION_ERROR",
                }:
                    state, memory_id = "FAILED", None
                else:
                    with self._db_lock, self._connect() as conn:
                        conn.execute(
                            "UPDATE chatgpt_memory_harvests SET updated_at=? "
                            "WHERE job_id=? AND status='OUTCOME_UNKNOWN'",
                            (_now(), item["job_id"]),
                        )
                    continue
            except Exception:
                with self._db_lock, self._connect() as conn:
                    conn.execute(
                        "UPDATE chatgpt_memory_harvests SET updated_at=? "
                        "WHERE job_id=? AND status='OUTCOME_UNKNOWN'",
                        (_now(), item["job_id"]),
                    )
                continue
            with self._db_lock, self._connect() as conn:
                changed += conn.execute("UPDATE chatgpt_memory_harvests SET status=?,memory_id=?,updated_at=? "
                    "WHERE job_id=? AND status='OUTCOME_UNKNOWN'",
                    (state, memory_id, _now(), item["job_id"])).rowcount
        return changed

    def _extract_completed_assistant_reply_for_user_message(
        self,
        raw: str,
        user_message_id: str,
        *,
        require_complete: bool = True,
    ) -> tuple[tuple[float, str] | None, bool]:
        """Return the completed assistant reply descending directly from user_message_id."""
        _rows, complete = self._cli._scan_mapping(raw)
        if require_complete and not complete:
            return None, False
        try:
            data = json.loads(raw) if isinstance(raw, str) else None
        except Exception:
            data = None
        mapping = data.get("mapping") if isinstance(data, dict) else None
        if not isinstance(mapping, dict) or not mapping:
            return None, bool(complete)

        user_node_key = None
        for node_key, node in mapping.items():
            if not isinstance(node, dict):
                continue
            msg = node.get("message")
            if not isinstance(msg, dict):
                continue
            if msg.get("id") == user_message_id or node_key == user_message_id:
                author = msg.get("author")
                if isinstance(author, dict) and author.get("role") == "user":
                    user_node_key = node_key
                    break
        if user_node_key is None:
            logger.warning(
                "chatgpt_harvest_user_node_missing user_message_id=%s mapping_nodes=%d complete=%s",
                user_message_id,
                len(mapping),
                bool(complete),
            )
            return None, bool(complete)

        active_chain: set[str] = set()
        cur_node = data.get("current_node")
        while isinstance(cur_node, str) and cur_node and cur_node not in active_chain:
            node_obj = mapping.get(cur_node)
            if not isinstance(node_obj, dict):
                break
            active_chain.add(cur_node)
            cur_node = node_obj.get("parent")

        def _descends_from_user_turn(start_key: str, start_node: dict[str, Any]) -> bool:
            parent_id = start_node.get("parent")
            visited = {start_key}
            while isinstance(parent_id, str) and parent_id:
                if parent_id == user_node_key or parent_id == user_message_id:
                    return True
                if parent_id in visited:
                    return False
                visited.add(parent_id)
                parent_node = mapping.get(parent_id)
                if not isinstance(parent_node, dict):
                    return False
                parent_msg = parent_node.get("message")
                if isinstance(parent_msg, dict):
                    if parent_msg.get("id") == user_message_id:
                        return True
                    parent_author = parent_msg.get("author")
                    if isinstance(parent_author, dict) and parent_author.get("role") == "user":
                        return False
                parent_id = parent_node.get("parent")
            return False

        matched: list[tuple[float, str]] = []
        active_matched: list[tuple[float, str]] = []
        for node_key, node in mapping.items():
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
            if msg.get("end_turn") is False:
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
            if not text or not _descends_from_user_turn(node_key, node):
                continue
            _ok, ctime = self._cli._as_ctime(msg.get("create_time"))
            entry = (ctime, text)
            matched.append(entry)
            if active_chain and node_key in active_chain:
                active_matched.append(entry)
        candidates = active_matched if active_matched else matched
        if not candidates:
            return None, bool(complete)
        candidates.sort(key=lambda item: item[0])
        return candidates[-1], bool(complete)

    def _harvest_one(self, row: Any) -> None:
        job_id = row["job_id"]
        conversation_id = row["conversation_id"]
        account = row["resolved_account"]
        is_session_create = row["operation"] == "session.create"
        prior_attempts = int(row["harvest_attempts"] or 0)
        attempts = prior_attempts + 1
        elapsed_seconds = self._harvest_elapsed_seconds(row)
        if (not account) or (not is_session_create and not conversation_id):
            if is_session_create:
                self._record_job_failure_with_busy_retry(
                    job_id,
                    "OUTCOME_UNKNOWN",
                    unknown=True,
                    attempt_id=row["active_attempt_id"],
                )
                self._notify_events_dispatcher()
                if conversation_id:
                    self._dispatch_next_queued_session_send(conversation_id)
            else:
                with self._db_lock, self._connect() as conn:
                    term_at = _now()
                    cur = conn.execute(
                        "UPDATE chatgpt_jobs SET status='failed',phase='completed',error_json=?,outcome_unknown=1,completed_at=? WHERE job_id=? AND status='running'",
                        (json.dumps({"code": "OUTCOME_UNKNOWN", "retryable": False}), term_at, job_id),
                    )
                if cur.rowcount == 1:
                    if not is_session_create:
                        with self._connect() as attempt_conn:
                            attempt = attempt_conn.execute(
                                "SELECT state FROM chatgpt_session_send_attempts WHERE job_id=?", (job_id,)
                            ).fetchone()
                        if attempt and attempt["state"] == "SUBMITTED":
                            self._set_session_send_attempt_state(job_id, "OUTCOME_UNKNOWN")
                    self._notify_events_dispatcher()
                    if not is_session_create and conversation_id:
                        self._dispatch_next_queued_session_send(conversation_id)
            self._notify_job_waiters()
            return
        try:
            max_attempts = int(
                getattr(
                    self,
                    "_harvest_max_attempts",
                    os.getenv("SO_MCP_HARVEST_MAX_ATTEMPTS", "140"),
                )
            )
        except (TypeError, ValueError):
            max_attempts = 140
        max_attempts = max(1, max_attempts)
        try:
            max_seconds = float(
                getattr(
                    self,
                    "_harvest_max_seconds",
                    os.getenv("SO_MCP_HARVEST_MAX_SECONDS", "1800"),
                )
            )
        except (TypeError, ValueError):
            max_seconds = 1800.0
        if not math.isfinite(max_seconds):
            max_seconds = 1800.0
        max_seconds = max(1.0, max_seconds)
        cooldown_until = self._get_harvest_cooldown_until(account)
        effective_soft_max, hard_max_seconds, _cooldown_comp = (
            self._get_harvest_effective_deadlines(
                row, max_seconds, account_in_cooldown=(cooldown_until > time.time())
            )
        )
        soft_deadline_exceeded = elapsed_seconds >= effective_soft_max
        if attempts > max_attempts or elapsed_seconds >= hard_max_seconds:
            self._terminate_harvest_timeout(row, attempts=attempts, elapsed_seconds=elapsed_seconds)
            return
        if cooldown_until > time.time():
            if soft_deadline_exceeded and (prior_attempts > 0 or is_session_create):
                self._terminate_harvest_timeout(row, attempts=attempts, elapsed_seconds=elapsed_seconds)
                return
            self._record_harvest_job_cooldown_wait(
                job_id,
                cooldown_until=cooldown_until,
                duration_seconds=max(0.0, cooldown_until - time.time()),
            )
            next_ts = self._format_harvest_after(
                cooldown_until + self._jitter_fn(0.5, 3.0)
            )
            with self._db_lock, self._connect() as conn:
                conn.execute(
                    "UPDATE chatgpt_jobs SET harvest_after=? WHERE job_id=? AND status='running'",
                    (next_ts, job_id),
                )
            return
        pacing_until = self._get_harvest_pacing_until(account)
        if pacing_until > time.time():
            if soft_deadline_exceeded and (prior_attempts > 0 or is_session_create):
                self._terminate_harvest_timeout(row, attempts=attempts, elapsed_seconds=elapsed_seconds)
                return
            next_ts = self._format_harvest_after(
                pacing_until + self._jitter_fn(0.2, 1.0)
            )
            with self._db_lock, self._connect() as conn:
                conn.execute(
                    "UPDATE chatgpt_jobs SET harvest_after=? WHERE job_id=? AND status='running'",
                    (next_ts, job_id),
                )
            logger.debug(
                "chatgpt_harvest_paced job_id=%s account=%s conv_id=%s next=%s",
                job_id, account, conversation_id, next_ts,
            )
            return
        if is_session_create:
            if soft_deadline_exceeded:
                self._terminate_harvest_timeout(row, attempts=attempts, elapsed_seconds=elapsed_seconds)
                return
            self._harvest_session_create_one(row, attempts, elapsed_seconds)
            # Re-read after the worker returns: a concurrent 429 observer may
            # have extended cooldown while this attempt was finalizing its retry.
            cooldown_until = self._get_harvest_cooldown_until(account)
            if cooldown_until > time.time():
                target = self._format_harvest_after(cooldown_until + self._jitter_fn(0.5, 3.0))
                target_epoch = datetime.fromisoformat(target.replace("Z", "+00:00")).timestamp()
                with self._db_lock, self._connect() as conn:
                    saved = conn.execute("SELECT harvest_after FROM chatgpt_jobs WHERE job_id=? AND status='running'", (job_id,)).fetchone()
                    if saved:
                        try:
                            current_epoch = datetime.fromisoformat(saved["harvest_after"].replace("Z", "+00:00")).timestamp() if saved["harvest_after"] else 0.0
                        except (TypeError, ValueError, AttributeError):
                            current_epoch = 0.0
                        if current_epoch < target_epoch:
                            conn.execute("UPDATE chatgpt_jobs SET harvest_after=? WHERE job_id=? AND status='running'", (target, job_id))
            return
        try:
            api = self._cli.ChatGPTAPI(account=account)
            deferred_cooldown_until = None
            deferred_pacing_until = None
            rate_limit_result = None
            auth_failed = False
            with self._get_harvest_get_lock(account):
                cooldown_until = self._get_harvest_cooldown_until(account)
                if cooldown_until > time.time():
                    deferred_cooldown_until = cooldown_until
                else:
                    pacing_until = self._get_harvest_pacing_until(account)
                    if pacing_until > time.time():
                        deferred_pacing_until = pacing_until
                    else:
                        rate_limit_gen = self._get_harvest_rate_limit_generation(account)
                        try:
                            _tail, raw, status, _err = api.live_tail_once(
                                conversation_id,
                                timeout=CHATGPT_READ_HTTP_TIMEOUT_SECONDS,
                            )
                        finally:
                            self._record_harvest_account_get(account)
                        if status == 429:
                            # Publish the cooldown before releasing the per-account GET lock.
                            rate_limit_result = self._record_harvest_rate_limit(
                                account, getattr(api, "last_failure_retry_after", None)
                            )
                        elif status == 401:
                            auth_failed = True

            if auth_failed:
                self._mark_account_auth_unavailable(
                    account,
                    "ChatGPT harvest GET upstream HTTP 401; credentials rejected",
                )
                self._clear_harvest_job_cooldown_wait(job_id)
                logger.warning(
                    "chatgpt_harvest_auth_failed job_id=%s account=%s conv_id=%s",
                    job_id,
                    account,
                    conversation_id,
                )
                self._record_job_failure_with_busy_retry(
                    job_id,
                    "UNAUTHENTICATED",
                    unknown=False,
                    retryable=False,
                    attempt_id=row["active_attempt_id"] if is_session_create else None,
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

            if deferred_cooldown_until is not None:
                if soft_deadline_exceeded and prior_attempts > 0:
                    self._terminate_harvest_timeout(row, attempts=attempts, elapsed_seconds=elapsed_seconds)
                    return
                self._record_harvest_job_cooldown_wait(
                    job_id,
                    cooldown_until=deferred_cooldown_until,
                    duration_seconds=max(0.0, deferred_cooldown_until - time.time()),
                )
                next_ts = self._format_harvest_after(
                    deferred_cooldown_until + self._jitter_fn(0.5, 3.0)
                )
                with self._db_lock, self._connect() as conn:
                    conn.execute(
                        "UPDATE chatgpt_jobs SET harvest_after=? WHERE job_id=? AND status='running'",
                        (next_ts, job_id),
                    )
                return

            if deferred_pacing_until is not None:
                if soft_deadline_exceeded and prior_attempts > 0:
                    self._terminate_harvest_timeout(row, attempts=attempts, elapsed_seconds=elapsed_seconds)
                    return
                next_ts = self._format_harvest_after(
                    deferred_pacing_until + self._jitter_fn(0.2, 1.0)
                )
                with self._db_lock, self._connect() as conn:
                    conn.execute(
                        "UPDATE chatgpt_jobs SET harvest_after=? WHERE job_id=? AND status='running'",
                        (next_ts, job_id),
                    )
                logger.debug(
                    "chatgpt_harvest_paced job_id=%s account=%s conv_id=%s next=%s",
                    job_id, account, conversation_id, next_ts,
                )
                return

            if rate_limit_result is not None:
                cooldown_until, cooldown_seconds = rate_limit_result
                if soft_deadline_exceeded:
                    with self._db_lock, self._connect() as conn:
                        conn.execute(
                            "UPDATE chatgpt_jobs SET rate_limit_deferrals=COALESCE(rate_limit_deferrals, 0) + 1 "
                            "WHERE job_id=? AND status='running'",
                            (job_id,),
                        )
                    logger.warning(
                        "chatgpt_harvest_rate_limited job_id=%s account=%s conv_id=%s cooldown=%.1fs",
                        job_id, account, conversation_id, cooldown_seconds,
                    )
                    self._terminate_harvest_timeout(row, attempts=attempts, elapsed_seconds=elapsed_seconds, record_attempt=True)
                    return
                self._record_harvest_job_cooldown_wait(
                    job_id,
                    cooldown_until=cooldown_until,
                    duration_seconds=cooldown_seconds,
                )
                next_ts = self._format_harvest_after(
                    cooldown_until + self._jitter_fn(0.5, 3.0)
                )
                with self._db_lock, self._connect() as conn:
                    conn.execute(
                        "UPDATE chatgpt_jobs SET rate_limit_deferrals=COALESCE(rate_limit_deferrals, 0) + 1, harvest_after="
                        "CASE WHEN harvest_after IS NOT NULL AND harvest_after > ? "
                        "THEN harvest_after ELSE ? END "
                        "WHERE job_id=? AND status='running'",
                        (next_ts, next_ts, job_id),
                    )
                logger.warning(
                    "chatgpt_harvest_rate_limited job_id=%s account=%s conv_id=%s cooldown=%.1fs",
                    job_id, account, conversation_id, cooldown_seconds,
                )
                return
            if status == 200 and raw:
                user_message_id = (
                    row["user_message_id"]
                    if "user_message_id" in row.keys()
                    else None
                )
                reply = None
                if isinstance(user_message_id, str) and user_message_id.strip():
                    bound_match, complete = self._extract_completed_assistant_reply_for_user_message(
                        raw,
                        user_message_id.strip(),
                        require_complete=True,
                    )
                    if complete and bound_match is not None:
                        reply = bound_match[1]
                else:
                    timed_msgs, complete = self._extract_completed_assistant_replies_with_times(
                        raw, require_complete=True
                    )
                    base_asst_count = row["base_asst_count"] if "base_asst_count" in row.keys() else None
                    submitted_raw = row["submitted_at"] if "submitted_at" in row.keys() else None
                    if base_asst_count is not None:
                        try:
                            count_matched = len(timed_msgs) > int(base_asst_count)
                        except (TypeError, ValueError):
                            count_matched = False
                    elif is_session_create:
                        count_matched = bool(timed_msgs)
                    else:
                        # Fail-Closed: session.send without base_asst_count must prove
                        # recency strictly via time_matched against submitted_at.
                        count_matched = False
                    time_matched = False
                    if not count_matched and timed_msgs:
                        if submitted_raw:
                            sub_ep = self._cli.parse_utc_epoch(submitted_raw)
                            reply_ep = self._cli.parse_utc_epoch(timed_msgs[-1][0])
                            if sub_ep is not None and reply_ep is not None and reply_ep > sub_ep:
                                time_matched = True
                    # Guardrail against stale local snapshot base_asst_count: if a real
                    # reply timestamp is strictly older than submitted_at minus a 5s
                    # clock-skew margin, it is provably stale.
                    if not is_session_create and timed_msgs and submitted_raw:
                        sub_ep = self._cli.parse_utc_epoch(submitted_raw)
                        reply_ep = self._cli.parse_utc_epoch(timed_msgs[-1][0])
                        if sub_ep is not None and reply_ep is not None and reply_ep < sub_ep - 5.0:
                            count_matched = False
                            time_matched = False
                    if complete and timed_msgs and (count_matched or time_matched):
                        reply = timed_msgs[-1][1]
                if reply is not None:
                    snapshot_messages, snapshot_complete = self._normalize_raw_conversation(raw)
                    archive_path, reply_sha = self._write_reply_archive(job_id, reply)
                    result = {
                        "conversation_id": conversation_id,
                        "account": account,
                        "response_chars": len(reply),
                        "reply_sha256": reply_sha,
                        "reply_state": "captured",
                        "reply_source": "async_harvest",
                        "receipt_durable": True,
                        "archive_durable": bool(archive_path),
                    }
                    if archive_path:
                        result["archive_path"] = archive_path
                        result["archive_sha256"] = reply_sha
                    with self._db_lock, self._connect() as conn:
                        term_at = _now()
                        cur = conn.execute(
                            "UPDATE chatgpt_jobs SET status='succeeded',phase='completed',result_json=?,completed_at=?,harvest_attempts=? WHERE job_id=? AND status='running'",
                            (json.dumps(result), term_at, attempts, job_id),
                        )
                        if cur.rowcount == 1 and not is_session_create:
                            conn.execute(
                                "UPDATE chatgpt_session_send_attempts SET state='FINALIZED',updated_at=? WHERE job_id=? AND state='SUBMITTED'",
                                (term_at, job_id),
                            )
                        if cur.rowcount == 1 and conversation_id:
                            self._upsert_conversation_snapshot_in_conn(
                                conn,
                                conversation_id=conversation_id,
                                tenant_id=row["tenant_id"],
                                principal_id=row["principal_id"],
                                account=account,
                                messages=snapshot_messages,
                                complete=snapshot_complete,
                                source="harvest",
                                source_job_id=job_id,
                                captured_at=term_at,
                            )
                    if cur.rowcount == 1:
                        self._clear_harvest_job_cooldown_wait(job_id)
                        self._record_harvest_incomplete_200(
                            account, rate_limit_gen
                        )
                        self._notify_events_dispatcher()
                        try:
                            self._persist_harvest_memory(row, reply, captured_at=term_at)
                        except Exception:
                            logger.exception("chatgpt_harvest_memory_persist_error job_id=%s", job_id)
                    self._notify_job_waiters()
                    if cur.rowcount == 1 and not is_session_create and conversation_id:
                        self._dispatch_next_queued_session_send(conversation_id)
                    logger.info("chatgpt_harvest_succeeded job_id=%s account=%s conv_id=%s attempts=%d chars=%d", job_id, account, conversation_id, attempts, len(reply))
                    return
            if status == 200:
                self._record_harvest_incomplete_200(
                    account, rate_limit_gen
                )
            else:
                self._reset_harvest_clean_200_streak(account)
            if soft_deadline_exceeded:
                self._terminate_harvest_timeout(row, attempts=attempts, elapsed_seconds=elapsed_seconds, record_attempt=True)
                return
            strikes = self._get_harvest_rate_limit_strikes(account)
            backoff_s = self._compute_harvest_backoff_seconds(
                attempts,
                elapsed_seconds,
                strikes=strikes,
            )
            if strikes > 0:
                backoff_s = max(backoff_s, self._get_effective_harvest_min_interval_seconds(account))
            next_ts = datetime.fromtimestamp(time.time() + backoff_s, tz=timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
            with self._db_lock, self._connect() as conn:
                conn.execute(
                    "UPDATE chatgpt_jobs SET harvest_attempts=?, harvest_after=? WHERE job_id=? AND status='running'",
                    (attempts, next_ts, job_id),
                )
        except Exception as exc:
            self._reset_harvest_clean_200_streak(account)
            if soft_deadline_exceeded:
                logger.warning("chatgpt_harvest_retry job_id=%s account=%s conv_id=%s attempts=%d exc=%s", job_id, account, conversation_id, attempts, type(exc).__name__)
                self._terminate_harvest_timeout(row, attempts=attempts, elapsed_seconds=elapsed_seconds, record_attempt=True)
                return
            strikes = self._get_harvest_rate_limit_strikes(account)
            backoff_s = self._compute_harvest_backoff_seconds(
                attempts,
                elapsed_seconds,
                is_error=True,
                strikes=strikes,
            )
            if strikes > 0:
                backoff_s = max(backoff_s, self._get_effective_harvest_min_interval_seconds(account))
            next_ts = datetime.fromtimestamp(time.time() + backoff_s, tz=timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
            with self._db_lock, self._connect() as conn:
                conn.execute(
                    "UPDATE chatgpt_jobs SET harvest_attempts=?, harvest_after=? WHERE job_id=? AND status='running'",
                    (attempts, next_ts, job_id),
                )
            logger.warning("chatgpt_harvest_retry job_id=%s account=%s conv_id=%s attempts=%d exc=%s", job_id, account, conversation_id, attempts, type(exc).__name__)

    def _terminate_harvest_timeout(
        self,
        row: Any,
        *,
        attempts: int,
        elapsed_seconds: float,
        record_attempt: bool = False,
    ) -> None:
        job_id = row["job_id"]
        conversation_id = row["conversation_id"]
        account = row["resolved_account"]
        self._clear_harvest_job_cooldown_wait(job_id)
        is_session_create = row["operation"] == "session.create"
        if is_session_create:
            self._record_job_failure_with_busy_retry(
                job_id,
                "OUTCOME_UNKNOWN",
                unknown=True,
                attempt_id=row["active_attempt_id"],
            )
            self._notify_events_dispatcher()
            if conversation_id:
                self._dispatch_next_queued_session_send(conversation_id)
        else:
            with self._db_lock, self._connect() as conn:
                term_at = _now()
                if record_attempt:
                    cur = conn.execute(
                        "UPDATE chatgpt_jobs SET status='failed',phase='completed',error_json=?,outcome_unknown=1,completed_at=?,harvest_attempts=? WHERE job_id=? AND status='running'",
                        (json.dumps({"code": "OUTCOME_UNKNOWN", "retryable": False}), term_at, attempts, job_id),
                    )
                else:
                    cur = conn.execute(
                        "UPDATE chatgpt_jobs SET status='failed',phase='completed',error_json=?,outcome_unknown=1,completed_at=? WHERE job_id=? AND status='running'",
                        (json.dumps({"code": "OUTCOME_UNKNOWN", "retryable": False}), term_at, job_id),
                    )
            if cur.rowcount == 1:
                with self._connect() as attempt_conn:
                    attempt = attempt_conn.execute(
                        "SELECT state FROM chatgpt_session_send_attempts WHERE job_id=?", (job_id,)
                    ).fetchone()
                if attempt and attempt["state"] == "SUBMITTED":
                    self._set_session_send_attempt_state(job_id, "OUTCOME_UNKNOWN")
                self._notify_events_dispatcher()
                if conversation_id:
                    self._dispatch_next_queued_session_send(conversation_id)
        self._notify_job_waiters()
        logger.warning(
            "chatgpt_harvest_timeout job_id=%s account=%s "
            "conv_id=%s attempts=%d elapsed_seconds=%.1f",
            job_id, account, conversation_id, attempts, elapsed_seconds,
        )

    def _harvest_session_create_one(
        self, row: Any, attempts: int, elapsed_seconds: float
    ) -> None:
        job_id = row["job_id"]
        conversation_id = row["conversation_id"]
        account = row["resolved_account"]
        attempt_id = row["active_attempt_id"]
        try:
            result = self._reconcile_session_create(
                row, conversation_id=conversation_id
            )
            if isinstance(result, dict) and result.get("_reconcile_pending"):
                self._harvest_wakeup.set()
                return
            if isinstance(result, dict) and result.get("_harvest_pending"):
                cooldown_until = self._get_harvest_cooldown_until(account)
                if result.get("_transient_retry"):
                    backoff_s = self._compute_harvest_backoff_seconds(
                        attempts, elapsed_seconds, is_error=True
                    )
                    next_epoch = time.time() + backoff_s
                    if cooldown_until > next_epoch:
                        next_epoch = cooldown_until + self._jitter_fn(0.5, 3.0)
                    next_ts = self._format_harvest_after(next_epoch)
                    with self._db_lock, self._connect() as conn:
                        cur = conn.execute(
                            """UPDATE chatgpt_jobs
                               SET harvest_attempts=COALESCE(harvest_attempts, 0) + 1,
                                   harvest_after=?
                               WHERE job_id=?
                                 AND status='running'
                                 AND COALESCE(harvest_attempts, 0) < ?""",
                            (
                                next_ts,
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
                            attempt_id=attempt_id,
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
                else:
                    if cooldown_until > time.time():
                        next_ts = self._format_harvest_after(
                            cooldown_until + self._jitter_fn(0.5, 3.0)
                        )
                    else:
                        backoff_s = self._compute_harvest_backoff_seconds(
                            attempts, elapsed_seconds
                        )
                        next_ts = self._format_harvest_after(time.time() + backoff_s)
                    next_epoch = datetime.fromisoformat(next_ts.replace("Z", "+00:00")).timestamp()
                    if cooldown_until > 0:
                        next_ts = self._format_harvest_after(max(next_epoch, cooldown_until) + self._jitter_fn(0.5, 3.0))
                    with self._db_lock, self._connect() as conn:
                        conn.execute(
                            "UPDATE chatgpt_jobs SET harvest_after=? WHERE job_id=? AND status='running'",
                            (next_ts, job_id),
                        )
                return
            final_conv_id = result.get("conversation_id") or conversation_id
            final_account = result.get("account") or account
            with self._db_lock, self._connect() as conn:
                term_at = _now()
                cur = conn.execute(
                    "UPDATE chatgpt_jobs SET status='succeeded',phase='completed',"
                    "conversation_id=COALESCE(?,conversation_id),resolved_account=?,"
                    "result_json=?,completed_at=?,harvest_attempts=? "
                    "WHERE job_id=? AND status='running' AND active_attempt_id=?",
                    (
                        final_conv_id,
                        final_account,
                        json.dumps(result),
                        term_at,
                        attempts,
                        job_id,
                        attempt_id,
                    ),
                )
            prompt_path = row["prompt_path"]
            if cur.rowcount == 1:
                if prompt_path and self._cleanup_prompt_file(prompt_path):
                    with self._connect() as conn:
                        conn.execute(
                            "UPDATE chatgpt_jobs SET prompt_path=NULL WHERE job_id=? AND prompt_path=?",
                            (job_id, prompt_path),
                        )
                self._notify_events_dispatcher()
            self._notify_job_waiters()
            logger.info(
                "chatgpt_harvest_succeeded job_id=%s account=%s conv_id=%s attempts=%d chars=%d",
                job_id,
                final_account,
                final_conv_id or "-",
                attempts,
                int(result.get("response_chars") or 0),
            )
        except SessionOpsError as exc:
            logger.warning(
                "chatgpt_job_failed job_id=%s op=session.create account=%s code=%s retryable=%s",
                job_id,
                account or "-",
                exc.code,
                exc.retryable,
            )
            self._record_job_failure_with_busy_retry(
                job_id,
                exc.code,
                unknown=(exc.code == "OUTCOME_UNKNOWN"),
                retryable=exc.retryable,
                attempt_id=attempt_id,
            )
            self._notify_events_dispatcher()
            self._notify_job_waiters()
        except Exception as exc:
            backoff_s = self._compute_harvest_backoff_seconds(
                attempts, elapsed_seconds, is_error=True
            )
            next_epoch = time.time() + backoff_s
            cooldown_until = self._get_harvest_cooldown_until(account)
            if cooldown_until > next_epoch:
                next_epoch = cooldown_until + self._jitter_fn(0.5, 3.0)
            next_ts = self._format_harvest_after(next_epoch)
            with self._db_lock, self._connect() as conn:
                conn.execute(
                    "UPDATE chatgpt_jobs SET harvest_attempts=?, harvest_after=? WHERE job_id=? AND status='running'",
                    (attempts, next_ts, job_id),
                )
            logger.warning(
                "chatgpt_harvest_retry job_id=%s account=%s conv_id=%s attempts=%d exc=%s",
                job_id,
                account,
                conversation_id or "-",
                attempts,
                type(exc).__name__,
            )
