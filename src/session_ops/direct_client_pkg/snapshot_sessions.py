"""Domain mixin: snapshot_sessions."""

from __future__ import annotations

from .common import *  # noqa: F401,F403


class SnapshotSessionsMixin:
    def _normalize_raw_conversation(self, raw: str) -> tuple[list[dict[str, Any]], bool]:
        rows, complete = self._cli._scan_mapping(raw)
        messages: list[dict[str, Any]] = []
        for row_message_id, role, content in rows:
            row_message_id = str(row_message_id) if row_message_id is not None else ""
            if role not in ("user", "assistant", "system", "tool") or not row_message_id:
                continue
            if not isinstance(content, str):
                raise SessionOpsError(
                    "DEPENDENCY_UNAVAILABLE", "conversation message content is malformed"
                )
            messages.append({
                "message_id": row_message_id,
                "role": role,
                "content": content,
                "created_at": None,
            })
        return messages, bool(complete)

    def _upsert_conversation_snapshot_in_conn(
        self,
        conn,
        *,
        conversation_id: str,
        tenant_id: str,
        principal_id: str,
        account: str,
        messages: list[dict[str, Any]],
        complete: bool,
        source: str,
        source_job_id: str | None = None,
        captured_at: str | None = None,
    ) -> bool:
        bounded_messages, trimmed = self._bound_snapshot_messages(
            messages, max_bytes=CHATGPT_SNAPSHOT_MAX_BYTES
        )
        serialized = json.dumps(bounded_messages, ensure_ascii=False, separators=(",", ":"))
        if trimmed:
            logger.warning(
                "chatgpt_snapshot_trimmed_to_budget conv_id=%s original_msgs=%d kept_msgs=%d bytes=%d limit=%d",
                conversation_id,
                len(messages),
                len(bounded_messages),
                len(serialized.encode("utf-8")),
                CHATGPT_SNAPSHOT_MAX_BYTES,
            )
            complete = False
        ts = captured_at or datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chatgpt_conversation_snapshots'"
        ).fetchone()
        if has_table is None:
            logger.warning(
                "chatgpt_snapshot_table_missing conv_id=%s source=%s",
                conversation_id,
                source,
            )
            return False
        existing = conn.execute(
            "SELECT tenant_id, principal_id, account, snapshot_epoch, snapshot_seq "
            "FROM chatgpt_conversation_snapshots WHERE conversation_id=?",
            (conversation_id,),
        ).fetchone()
        if existing is None:
            epoch = 1
            seq = 1
        elif (
            existing["tenant_id"] != tenant_id
            or existing["principal_id"] != principal_id
            or existing["account"] != account
        ):
            epoch = int(existing["snapshot_epoch"] or 1) + 1
            seq = 1
        else:
            epoch = int(existing["snapshot_epoch"] or 1)
            seq = int(existing["snapshot_seq"] or 0) + 1
        conn.execute(
            """INSERT INTO chatgpt_conversation_snapshots(
                   conversation_id, tenant_id, principal_id, account,
                   schema_version, snapshot_epoch, snapshot_seq,
                   messages_json, complete, source, source_job_id, captured_at
               ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(conversation_id) DO UPDATE SET
                   tenant_id = excluded.tenant_id,
                   principal_id = excluded.principal_id,
                   account = excluded.account,
                   schema_version = excluded.schema_version,
                   snapshot_epoch = excluded.snapshot_epoch,
                   snapshot_seq = excluded.snapshot_seq,
                   messages_json = excluded.messages_json,
                   complete = excluded.complete,
                   source = excluded.source,
                   source_job_id = excluded.source_job_id,
                   captured_at = excluded.captured_at""",
            (
                conversation_id,
                tenant_id,
                principal_id,
                account,
                CHATGPT_SNAPSHOT_SCHEMA_VERSION,
                epoch,
                seq,
                serialized,
                1 if complete else 0,
                source,
                source_job_id,
                ts,
            ),
        )
        return True

    @staticmethod
    def _bound_snapshot_messages(
        messages: list[dict[str, Any]], *, max_bytes: int = CHATGPT_SNAPSHOT_MAX_BYTES
    ) -> tuple[list[dict[str, Any]], bool]:
        serialized = json.dumps(messages, ensure_ascii=False, separators=(",", ":"))
        if len(serialized.encode("utf-8")) <= max_bytes:
            return messages, False
        if not messages:
            return [], False
        # Keep the newest tail window of complete messages that fits within max_bytes.
        kept: list[dict[str, Any]] = []
        for idx in range(len(messages) - 1, -1, -1):
            candidate = [messages[idx], *kept]
            cand_bytes = len(
                json.dumps(candidate, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            )
            if cand_bytes <= max_bytes:
                kept = candidate
            else:
                break
        if kept:
            return kept, True
        # Even the single newest message exceeds max_bytes: bound its content safely.
        newest = dict(messages[-1])
        shell = dict(newest)
        shell["content"] = ""
        shell_bytes = len(
            json.dumps([shell], ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        )
        content_budget = max(0, max_bytes - shell_bytes - 32)
        raw_content = newest.get("content") if isinstance(newest.get("content"), str) else ""
        prefix, _consumed, _trunc, _raw_used, _json_used = _utf8_prefix_by_budget(
            raw_content, content_budget
        )
        newest["content"] = prefix
        return [newest], True

    def _evict_stale_snapshots(self, *, max_rows: int = 200) -> int:
        if self.execution_mode == "gateway" or self._closed:
            return 0
        try:
            ttl_days = max(1, int(os.getenv("SO_MCP_SNAPSHOT_TTL_DAYS", str(CHATGPT_SNAPSHOT_TTL_DAYS))))
        except (TypeError, ValueError):
            ttl_days = CHATGPT_SNAPSHOT_TTL_DAYS
        try:
            max_total_bytes = max(
                1024 * 1024,
                int(os.getenv("SO_MCP_SNAPSHOT_MAX_TOTAL_BYTES", str(CHATGPT_SNAPSHOT_MAX_TOTAL_BYTES))),
            )
        except (TypeError, ValueError):
            max_total_bytes = CHATGPT_SNAPSHOT_MAX_TOTAL_BYTES
        cutoff_ts = (datetime.now(timezone.utc) - timedelta(days=ttl_days)).isoformat(timespec="seconds").replace("+00:00", "Z")
        evicted = 0
        with self._db_lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            has_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chatgpt_conversation_snapshots'"
            ).fetchone()
            if has_table is None:
                return 0
            # 1. TTL-based eviction excluding conversations with active jobs or refresh requests.
            ttl_rows = conn.execute(
                """SELECT s.conversation_id, s.captured_at
                   FROM chatgpt_conversation_snapshots s
                   WHERE s.captured_at < ?
                     AND NOT EXISTS (
                         SELECT 1 FROM chatgpt_jobs j
                         WHERE j.conversation_id = s.conversation_id AND j.status IN ('queued', 'running')
                     )
                     AND NOT EXISTS (
                         SELECT 1 FROM chatgpt_snapshot_refresh_requests r
                         WHERE r.conversation_id = s.conversation_id AND r.status IN ('pending', 'running')
                     )
                   ORDER BY s.captured_at ASC
                   LIMIT ?""",
                (cutoff_ts, max_rows),
            ).fetchall()
            if ttl_rows:
                cur = conn.executemany(
                    "DELETE FROM chatgpt_conversation_snapshots WHERE conversation_id=? AND captured_at=?",
                    [(r["conversation_id"], r["captured_at"]) for r in ttl_rows],
                )
                if cur.rowcount and cur.rowcount > 0:
                    evicted += int(cur.rowcount)
            # 2. Total storage budget eviction (oldest captured_at first, bounded batch).
            total_bytes = conn.execute(
                "SELECT COALESCE(SUM(LENGTH(CAST(messages_json AS BLOB))), 0) FROM chatgpt_conversation_snapshots"
            ).fetchone()[0]
            if int(total_bytes or 0) > max_total_bytes and evicted < max_rows:
                remaining_budget = max_rows - evicted
                candidates = conn.execute(
                    """SELECT s.conversation_id, s.captured_at, LENGTH(CAST(s.messages_json AS BLOB)) AS sz
                       FROM chatgpt_conversation_snapshots s
                       WHERE NOT EXISTS (
                           SELECT 1 FROM chatgpt_jobs j
                           WHERE j.conversation_id = s.conversation_id AND j.status IN ('queued', 'running')
                       )
                       AND NOT EXISTS (
                           SELECT 1 FROM chatgpt_snapshot_refresh_requests r
                           WHERE r.conversation_id = s.conversation_id AND r.status IN ('pending', 'running')
                       )
                       ORDER BY s.captured_at ASC
                       LIMIT ?""",
                    (remaining_budget,),
                ).fetchall()
                to_delete = []
                running_total = int(total_bytes)
                for cand in candidates:
                    if running_total <= max_total_bytes:
                        break
                    to_delete.append((cand["conversation_id"], cand["captured_at"]))
                    running_total -= int(cand["sz"] or 0)
                if to_delete:
                    cur = conn.executemany(
                        "DELETE FROM chatgpt_conversation_snapshots WHERE conversation_id=? AND captured_at=?",
                        to_delete,
                    )
                    if cur.rowcount and cur.rowcount > 0:
                        evicted += int(cur.rowcount)
        if evicted > 0:
            logger.info("chatgpt_snapshot_evicted rows=%d ttl_days=%d max_total_bytes=%d", evicted, ttl_days, max_total_bytes)
        return evicted

    def _is_snapshot_fresh(
        self, conn, snap_row, *, conversation_id: str, tenant_id: str, principal_id: str, account: str
    ) -> bool:
        if snap_row is None:
            return False
        if (
            snap_row["tenant_id"] != tenant_id
            or snap_row["principal_id"] != principal_id
            or snap_row["account"] != account
            or int(snap_row["schema_version"] or 0) != CHATGPT_SNAPSHOT_SCHEMA_VERSION
        ):
            return False
        in_flight = conn.execute(
            "SELECT 1 FROM chatgpt_jobs "
            "WHERE conversation_id=? AND status IN ('queued','running') LIMIT 1",
            (conversation_id,),
        ).fetchone()
        if in_flight is not None:
            return False
        latest_job = conn.execute(
            "SELECT job_id, completed_at FROM chatgpt_jobs "
            "WHERE conversation_id=? AND status='succeeded' "
            "ORDER BY completed_at DESC, job_id DESC LIMIT 1",
            (conversation_id,),
        ).fetchone()
        if latest_job is not None:
            if snap_row["source_job_id"] == latest_job["job_id"]:
                return True
            if snap_row["source"] not in ("refresh", "direct_read"):
                return False
            snap_dt = self._parse_iso_utc(snap_row["captured_at"])
            job_dt = self._parse_iso_utc(latest_job["completed_at"])
            if snap_dt is None or job_dt is None:
                return False
            return snap_dt > job_dt
        return snap_row["source"] in ("harvest", "refresh", "direct_read")

    def _enqueue_snapshot_refresh(
        self, *, conversation_id: str, tenant_id: str, principal_id: str, account: str
    ) -> int:
        now_ts = _now()
        with self._db_lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT status, request_gen, lease_expires_at "
                "FROM chatgpt_snapshot_refresh_requests WHERE conversation_id=?",
                (conversation_id,),
            ).fetchone()
            if existing is None:
                conn.execute(
                    """INSERT INTO chatgpt_snapshot_refresh_requests(
                           conversation_id, tenant_id, principal_id, account,
                           status, request_gen, completed_gen, failed_gen,
                           claim_token, lease_expires_at, rerun_requested,
                           error_code, error_detail, retryable,
                           requested_at, updated_at, completed_at
                       ) VALUES(?, ?, ?, ?, 'pending', 1, 0, 0, NULL, NULL, 0, NULL, NULL, 0, ?, ?, NULL)""",
                    (conversation_id, tenant_id, principal_id, account, now_ts, now_ts),
                )
                target_gen = 1
            elif existing["status"] == "pending":
                target_gen = int(existing["request_gen"] or 1)
                conn.execute(
                    "UPDATE chatgpt_snapshot_refresh_requests "
                    "SET tenant_id=?, principal_id=?, account=?, updated_at=? "
                    "WHERE conversation_id=?",
                    (tenant_id, principal_id, account, now_ts, conversation_id),
                )
            elif existing["status"] == "running":
                lease_dt = self._parse_iso_utc(existing["lease_expires_at"])
                lease_expired = lease_dt is None or lease_dt.timestamp() <= time.time()
                target_gen = int(existing["request_gen"] or 1) + 1
                if lease_expired:
                    conn.execute(
                        """UPDATE chatgpt_snapshot_refresh_requests
                           SET tenant_id=?, principal_id=?, account=?,
                               status='pending', request_gen=?, claim_token=NULL,
                               lease_expires_at=NULL, rerun_requested=0,
                               error_code=NULL, error_detail=NULL, retryable=0,
                               requested_at=?, updated_at=?, completed_at=NULL
                           WHERE conversation_id=?""",
                        (tenant_id, principal_id, account, target_gen, now_ts, now_ts, conversation_id),
                    )
                else:
                    cur = conn.execute(
                        """UPDATE chatgpt_snapshot_refresh_requests
                           SET tenant_id=?, principal_id=?, account=?,
                               request_gen=?, rerun_requested=1, updated_at=?
                           WHERE conversation_id=? AND status='running'""",
                        (tenant_id, principal_id, account, target_gen, now_ts, conversation_id),
                    )
                    if cur.rowcount == 0:
                        conn.execute(
                            """UPDATE chatgpt_snapshot_refresh_requests
                               SET tenant_id=?, principal_id=?, account=?,
                                   status='pending', request_gen=?, claim_token=NULL,
                                   lease_expires_at=NULL, rerun_requested=0,
                                   error_code=NULL, error_detail=NULL, retryable=0,
                                   requested_at=?, updated_at=?, completed_at=NULL
                               WHERE conversation_id=?""",
                            (
                                tenant_id, principal_id, account,
                                target_gen, now_ts, now_ts, conversation_id,
                            ),
                        )
            else:
                target_gen = int(existing["request_gen"] or 1) + 1
                conn.execute(
                    """UPDATE chatgpt_snapshot_refresh_requests
                       SET tenant_id=?, principal_id=?, account=?,
                           status='pending', request_gen=?, claim_token=NULL,
                           lease_expires_at=NULL, rerun_requested=0,
                           error_code=NULL, error_detail=NULL, retryable=0,
                           requested_at=?, updated_at=?, completed_at=NULL
                       WHERE conversation_id=?""",
                    (tenant_id, principal_id, account, target_gen, now_ts, now_ts, conversation_id),
                )
            conn.commit()
        if self.execution_mode != "gateway":
            self._harvest_wakeup.set()
        return target_gen

    def _process_snapshot_refresh_requests(self) -> int:
        if self.execution_mode == "gateway" or self._closed:
            return 0
        now_ts = _now()
        with self._db_lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            due_rows = conn.execute(
                """SELECT * FROM chatgpt_snapshot_refresh_requests
                   WHERE status='pending'
                      OR (status='running' AND (lease_expires_at IS NULL OR lease_expires_at <= ?))
                   ORDER BY requested_at ASC
                   LIMIT 10""",
                (now_ts,),
            ).fetchall()
            conn.commit()

        processed = 0
        for row in due_rows:
            if self._closed:
                break
            conv_id = row["conversation_id"]
            account = row["account"]
            if self._get_harvest_pacing_until(account) > time.time():
                continue

            with self._harvest_in_flight_lock:
                if conv_id in self._snapshot_refresh_in_flight_conversations:
                    continue
                self._snapshot_refresh_in_flight_conversations.add(conv_id)

            claim_token = str(uuid.uuid4())
            lease_until = self._format_harvest_after(
                time.time() + CHATGPT_SNAPSHOT_REFRESH_LEASE_SECONDS
            )
            claim_ts = _now()
            try:
                with self._db_lock, self._connect() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    cur = conn.execute(
                        """UPDATE chatgpt_snapshot_refresh_requests
                           SET status='running', claim_token=?, lease_expires_at=?, updated_at=?
                           WHERE conversation_id=?
                             AND (status='pending'
                                  OR (status='running' AND (lease_expires_at IS NULL OR lease_expires_at <= ?)))""",
                        (claim_token, lease_until, claim_ts, conv_id, claim_ts),
                    )
                    claimed_row = (
                        conn.execute(
                            "SELECT * FROM chatgpt_snapshot_refresh_requests "
                            "WHERE conversation_id=? AND claim_token=?",
                            (conv_id, claim_token),
                        ).fetchone()
                        if cur.rowcount == 1
                        else None
                    )
                    conn.commit()
            except BaseException:
                with self._harvest_in_flight_lock:
                    self._snapshot_refresh_in_flight_conversations.discard(conv_id)
                raise

            if claimed_row is None:
                with self._harvest_in_flight_lock:
                    self._snapshot_refresh_in_flight_conversations.discard(conv_id)
                continue

            executor = self._get_harvest_executor()
            if executor is None:
                try:
                    self._release_snapshot_refresh_claim(conv_id, claim_token)
                finally:
                    with self._harvest_in_flight_lock:
                        self._snapshot_refresh_in_flight_conversations.discard(conv_id)
                continue

            try:
                executor.submit(
                    self._run_claimed_snapshot_refresh,
                    claimed_row,
                    claim_token,
                )
            except Exception:
                try:
                    self._release_snapshot_refresh_claim(conv_id, claim_token)
                finally:
                    with self._harvest_in_flight_lock:
                        self._snapshot_refresh_in_flight_conversations.discard(conv_id)
                continue
            processed += 1

        return processed

    def _release_snapshot_refresh_claim(
        self, conversation_id: str, claim_token: str
    ) -> None:
        now_ts = _now()
        with self._db_lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """UPDATE chatgpt_snapshot_refresh_requests
                   SET status='pending', claim_token=NULL,
                       lease_expires_at=NULL, updated_at=?
                   WHERE conversation_id=?
                     AND status='running' AND claim_token=?""",
                (now_ts, conversation_id, claim_token),
            )
            conn.commit()

    def _run_claimed_snapshot_refresh(
        self, claimed_row: Any, claim_token: str
    ) -> None:
        conv_id = claimed_row["conversation_id"]
        account = claimed_row["account"]
        claimed_gen = int(claimed_row["request_gen"] or 1)
        err_code: str | None = None
        err_detail: str | None = None
        err_retryable = False
        snapshot_messages: list[dict[str, Any]] | None = None
        snapshot_complete = False

        try:
            if account not in self._active_accounts():
                err_code = "RESOURCE_EXHAUSTED"
                err_detail = "recorded session account is currently unavailable"
                err_retryable = True
            else:
                api = self._cli.ChatGPTAPI(account=account)
                with self._get_harvest_get_lock(account):
                    if self._get_harvest_cooldown_until(account) > time.time():
                        err_code = "RESOURCE_EXHAUSTED"
                        err_detail = "recorded session account is cooling down"
                        err_retryable = True
                    else:
                        rate_limit_gen = self._get_harvest_rate_limit_generation(account)
                        try:
                            _tail, raw, status, upstream_error = api.live_tail_once(
                                conv_id,
                                timeout=CHATGPT_READ_HTTP_TIMEOUT_SECONDS,
                            )
                        finally:
                            self._record_harvest_account_get(account)
                        if status == 429:
                            self._record_harvest_rate_limit(
                                account, getattr(api, "last_failure_retry_after", None)
                            )
                            err_code = "RESOURCE_EXHAUSTED"
                            err_detail = "upstream conversation read returned HTTP 429; account cooldown recorded"
                            err_retryable = True
                        elif status == 401:
                            self._mark_account_auth_unavailable(
                                account,
                                "ChatGPT snapshot refresh upstream HTTP 401; credentials rejected",
                            )
                            err_code = "UNAUTHENTICATED"
                            err_detail = "upstream conversation read returned HTTP 401"
                            err_retryable = False
                        elif status == 404:
                            err_code = "NOT_FOUND"
                            err_detail = "upstream conversation read returned HTTP 404"
                            err_retryable = False
                        elif status != 200:
                            if status in (408, 504) or (
                                status == 0
                                and any(
                                    tok in str(upstream_error).lower()
                                    for tok in ("timeout", "timed out")
                                )
                            ):
                                err_code = "TIMEOUT"
                                err_detail = "upstream conversation read timed out"
                            else:
                                err_code = "DEPENDENCY_UNAVAILABLE"
                                err_detail = f"upstream conversation read returned HTTP {status}"
                            err_retryable = True
                        elif not raw:
                            err_code = "DEPENDENCY_UNAVAILABLE"
                            err_detail = "conversation read returned no mapping"
                            err_retryable = True
                        else:
                            self._clear_harvest_rate_limit_strikes(account, rate_limit_gen)
                            snapshot_messages, snapshot_complete = self._normalize_raw_conversation(raw)
        except SessionOpsError as exc:
            err_code = exc.code
            err_detail = str(exc)
            err_retryable = exc.retryable
        except Exception as exc:
            err_code = "DEPENDENCY_UNAVAILABLE"
            err_detail = f"snapshot refresh failed: {type(exc).__name__}"
            err_retryable = True

        try:
            done_ts = _now()
            with self._db_lock, self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                current = conn.execute(
                    "SELECT rerun_requested, request_gen, completed_gen, failed_gen "
                    "FROM chatgpt_snapshot_refresh_requests "
                    "WHERE conversation_id=? AND status='running' AND claim_token=?",
                    (conv_id, claim_token),
                ).fetchone()
                if current is None:
                    conn.rollback()
                    return

                rerun = bool(current["rerun_requested"])
                if err_code is None and snapshot_messages is not None:
                    persisted = self._upsert_conversation_snapshot_in_conn(
                        conn,
                        conversation_id=conv_id,
                        tenant_id=claimed_row["tenant_id"],
                        principal_id=claimed_row["principal_id"],
                        account=account,
                        messages=snapshot_messages,
                        complete=snapshot_complete,
                        source="refresh",
                        source_job_id=None,
                        captured_at=None,
                    )
                    if not persisted:
                        err_code = "RESOURCE_EXHAUSTED"
                        err_detail = "conversation snapshot exceeded local storage size limit"
                        err_retryable = False

                if err_code is None:
                    next_completed = max(int(current["completed_gen"] or 0), claimed_gen)
                    if rerun:
                        conn.execute(
                            """UPDATE chatgpt_snapshot_refresh_requests
                               SET status='pending', completed_gen=?, rerun_requested=0,
                                   claim_token=NULL, lease_expires_at=NULL,
                                   error_code=NULL, error_detail=NULL, retryable=0,
                                   updated_at=?, completed_at=?
                               WHERE conversation_id=? AND status='running' AND claim_token=?""",
                            (next_completed, done_ts, done_ts, conv_id, claim_token),
                        )
                    else:
                        conn.execute(
                            """UPDATE chatgpt_snapshot_refresh_requests
                               SET status='succeeded', completed_gen=?, rerun_requested=0,
                                   claim_token=NULL, lease_expires_at=NULL,
                                   error_code=NULL, error_detail=NULL, retryable=0,
                                   updated_at=?, completed_at=?
                               WHERE conversation_id=? AND status='running' AND claim_token=?""",
                            (next_completed, done_ts, done_ts, conv_id, claim_token),
                        )
                else:
                    next_failed = max(int(current["failed_gen"] or 0), claimed_gen)
                    if rerun:
                        conn.execute(
                            """UPDATE chatgpt_snapshot_refresh_requests
                               SET status='pending', failed_gen=?, rerun_requested=0,
                                   claim_token=NULL, lease_expires_at=NULL,
                                   error_code=?, error_detail=?, retryable=?,
                                   updated_at=?, completed_at=?
                               WHERE conversation_id=? AND status='running' AND claim_token=?""",
                            (next_failed, err_code, err_detail, 1 if err_retryable else 0,
                             done_ts, done_ts, conv_id, claim_token),
                        )
                    else:
                        conn.execute(
                            """UPDATE chatgpt_snapshot_refresh_requests
                               SET status='failed', failed_gen=?, rerun_requested=0,
                                   claim_token=NULL, lease_expires_at=NULL,
                                   error_code=?, error_detail=?, retryable=?,
                                   updated_at=?, completed_at=?
                               WHERE conversation_id=? AND status='running' AND claim_token=?""",
                            (next_failed, err_code, err_detail, 1 if err_retryable else 0,
                             done_ts, done_ts, conv_id, claim_token),
                        )
                conn.commit()
        finally:
            with self._harvest_in_flight_lock:
                self._snapshot_refresh_in_flight_conversations.discard(conv_id)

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
        def cached_fallback():
            with self._connect() as conn:
                row = conn.execute("SELECT * FROM chatgpt_conversation_snapshots WHERE conversation_id=? AND tenant_id=? AND principal_id=? AND account=?", (conversation_id, tenant_id, principal_id, owner["account"])).fetchone()
                if not self._is_snapshot_fresh(conn, row, conversation_id=conversation_id, tenant_id=tenant_id, principal_id=principal_id, account=owner["account"]): return None
            try: messages = json.loads(row["messages_json"]) if row is not None else None
            except Exception: messages = None
            if not isinstance(messages, list): return None
            try: return self._paginate_normalized_messages(conversation_id=conversation_id, raw_messages=messages, complete=bool(row["complete"]), after_message_id=after_message_id, limit=limit, content_offset=content_offset, message_id=message_id)
            except SessionOpsError as exc:
                if exc.code == "INVALID_ARGUMENT": return None
                raise
        if self.execution_mode == "gateway":
            with self._connect() as conn:
                snap_row = conn.execute(
                    "SELECT * FROM chatgpt_conversation_snapshots WHERE conversation_id=?",
                    (conversation_id,),
                ).fetchone()
                if self._is_snapshot_fresh(
                    conn,
                    snap_row,
                    conversation_id=conversation_id,
                    tenant_id=tenant_id,
                    principal_id=principal_id,
                    account=owner["account"],
                ):
                    try:
                        cached_messages = json.loads(snap_row["messages_json"])
                    except Exception:
                        cached_messages = None
                    if isinstance(cached_messages, list):
                        return self._paginate_normalized_messages(
                            conversation_id=conversation_id,
                            raw_messages=cached_messages,
                            complete=bool(snap_row["complete"]),
                            after_message_id=after_message_id,
                            limit=limit,
                            content_offset=content_offset,
                            message_id=message_id,
                        )
            hb = self.worker_heartbeat_snapshot()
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
                    hb_now = self.worker_heartbeat_snapshot()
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

        if owner["account"] not in self._active_accounts():
            raise SessionOpsError("RESOURCE_EXHAUSTED", "recorded session account is currently unavailable")
        api = self._cli.ChatGPTAPI(account=owner["account"])
        _tail, raw, status, upstream_error = api.live_tail_once(
            conversation_id,
            timeout=CHATGPT_READ_HTTP_TIMEOUT_SECONDS,
        )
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
                    owner["account"], cooldown_seconds=cooldown_seconds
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
            if status in (408, 504) or (
                status == 0
                and any(token in str(upstream_error).lower() for token in ("timeout", "timed out"))
            ):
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
