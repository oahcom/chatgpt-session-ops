"""Domain mixin: snapshot_sessions."""

from __future__ import annotations

from .common import *  # noqa: F401,F403
from .snapshot_session_read import SnapshotSessionReadMixin
from .snapshot_session_storage import SnapshotSessionStorageMixin


class SnapshotSessionsMixin(
    SnapshotSessionReadMixin,
    SnapshotSessionStorageMixin,
):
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

        def _select_due_rows(conn: sqlite3.Connection):
            rows = conn.execute(
                """SELECT * FROM chatgpt_snapshot_refresh_requests
                   WHERE status='pending'
                      OR (status='running' AND (lease_expires_at IS NULL OR lease_expires_at <= ?))
                   ORDER BY requested_at ASC
                   LIMIT 10""",
                (now_ts,),
            ).fetchall()
            conn.commit()
            return rows

        due_rows = self._run_with_sqlite_cantopen_retry(
            _select_due_rows,
            with_db_lock=True,
            begin_immediate=False,
        )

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

            def _claim_refresh_row(conn: sqlite3.Connection):
                cur = conn.execute(
                    """UPDATE chatgpt_snapshot_refresh_requests
                       SET status='running', claim_token=?, lease_expires_at=?, updated_at=?
                       WHERE conversation_id=?
                         AND (status='pending'
                              OR (status='running' AND (lease_expires_at IS NULL OR lease_expires_at <= ?)))""",
                    (claim_token, lease_until, claim_ts, conv_id, claim_ts),
                )
                row_claimed = (
                    conn.execute(
                        "SELECT * FROM chatgpt_snapshot_refresh_requests "
                        "WHERE conversation_id=? AND claim_token=?",
                        (conv_id, claim_token),
                    ).fetchone()
                    if cur.rowcount == 1
                    else None
                )
                conn.commit()
                return row_claimed

            try:
                claimed_row = self._run_with_sqlite_cantopen_retry(
                    _claim_refresh_row,
                    with_db_lock=True,
                    begin_immediate=True,
                )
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
                    elif self._get_harvest_pacing_until(account) > time.time():
                        err_code = "RESOURCE_EXHAUSTED"
                        err_detail = "recorded session account is pacing upstream reads"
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
                            snapshot_messages, snapshot_complete = self._normalize_raw_conversation(raw)
                            self._record_harvest_incomplete_200(account, rate_limit_gen)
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

