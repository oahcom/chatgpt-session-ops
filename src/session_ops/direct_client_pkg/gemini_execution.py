"""Domain mixin: Gemini channel execution, receipts, atomic archive, and ChatGPT fallback."""

from __future__ import annotations

from datetime import datetime, timezone

from .common import *  # noqa: F401,F403
from .gemini_config import resolve_routing_policy
from .gemini_router import GeminiExhaustedPreSubmit
from .gemini_transport import GeminiBridgeError

MIN_CHATGPT_FALLBACK_BUDGET_SECONDS = 180.0


class GeminiExecutionMixin:
    def _parse_job_channel_args(self, row) -> tuple[str, str, str, bool]:
        """Return (requested_provider, routing_policy, target_channel, idempotent_read_only)."""
        try:
            raw_args = (
                row["arguments_json"]
                if hasattr(row, "keys") and "arguments_json" in row.keys()
                else None
            )
            args = json.loads(raw_args or "{}")
            if not isinstance(args, dict):
                args = {}
        except (TypeError, ValueError, KeyError):
            args = {}
        provider = args.get("provider")
        raw_policy = args.get("routing_policy")
        default_policy = getattr(
            getattr(self, "_gemini_config", None),
            "default_routing_policy",
            "chatgpt_only",
        )
        policy, target_channel = resolve_routing_policy(
            provider=provider,
            routing_policy=raw_policy,
            default_routing_policy=default_policy,
        )
        requested_provider = str(provider or ("gemini" if target_channel != "chatgpt" else "chatgpt"))
        idempotent_ro = bool(args.get("idempotent_read_only", False))
        return requested_provider, policy, target_channel, idempotent_ro

    def _has_crossed_gemini_post_boundary(self, conn, job_id: str) -> bool:
        row = conn.execute(
            "SELECT 1 FROM channel_dispatch_receipts "
            "WHERE job_id=? AND state IN ('POST_STARTED','SUBMITTED','FINALIZED','OUTCOME_UNKNOWN') "
            "LIMIT 1",
            (job_id,),
        ).fetchone()
        return row is not None

    def _has_triggered_gemini_fallback(self, conn, job_id: str) -> bool:
        row = conn.execute(
            "SELECT 1 FROM channel_dispatch_receipts "
            "WHERE job_id=? AND state='FALLBACK_TRIGGERED' "
            "LIMIT 1",
            (job_id,),
        ).fetchone()
        return row is not None

    def _insert_channel_receipt(
        self,
        *,
        job_id: str,
        attempt_seq: int | None = None,
        tenant_id: str,
        principal_id: str,
        operation: str,
        requested_provider: str,
        routing_policy: str,
        resolved_provider: str,
        node_url: str | None,
        state: str,
        fallback_from_provider: str | None = None,
        error_code: str | None = None,
    ) -> str:
        receipt_id = "cdr_" + uuid.uuid4().hex
        now_ts = _now()
        with self._db_lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            next_seq = int(
                conn.execute(
                    "SELECT COALESCE(MAX(attempt_seq), 0) + 1 "
                    "FROM channel_dispatch_receipts WHERE job_id=?",
                    (job_id,),
                ).fetchone()[0]
            )
            effective_seq = max(next_seq, int(attempt_seq or 1))
            conn.execute(
                """INSERT INTO channel_dispatch_receipts(
                       receipt_id, job_id, attempt_seq, tenant_id, principal_id,
                       operation, requested_provider, routing_policy, resolved_provider,
                       node_url, state, fallback_from_provider, error_code,
                       created_at, updated_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    receipt_id,
                    job_id,
                    effective_seq,
                    tenant_id,
                    principal_id,
                    operation,
                    requested_provider,
                    routing_policy,
                    resolved_provider,
                    node_url,
                    state,
                    fallback_from_provider,
                    error_code,
                    now_ts,
                    now_ts,
                ),
            )
            conn.execute("COMMIT")
        return receipt_id

    def _update_channel_receipt(
        self,
        receipt_id: str,
        *,
        state: str,
        pre_submit: bool | None = None,
        http_status: int | None = None,
        error_code: str | None = None,
        conversation_id: str | None = None,
        bridge_chat_id: str | None = None,
        bridge_chat_url: str | None = None,
        archive_path: str | None = None,
        archive_sha256: str | None = None,
        archive_size: int | None = None,
        latency_ms: int | None = None,
    ) -> None:
        now_ts = _now()
        with self._db_lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """UPDATE channel_dispatch_receipts
                   SET state=?,
                       pre_submit=COALESCE(?, pre_submit),
                       http_status=COALESCE(?, http_status),
                       error_code=COALESCE(?, error_code),
                       conversation_id=COALESCE(?, conversation_id),
                       bridge_chat_id=COALESCE(?, bridge_chat_id),
                       bridge_chat_url=COALESCE(?, bridge_chat_url),
                       archive_path=COALESCE(?, archive_path),
                       archive_sha256=COALESCE(?, archive_sha256),
                       archive_size=COALESCE(?, archive_size),
                       latency_ms=COALESCE(?, latency_ms),
                       updated_at=?
                   WHERE receipt_id=?""",
                (
                    state,
                    None if pre_submit is None else (1 if pre_submit else 0),
                    http_status,
                    error_code,
                    conversation_id,
                    bridge_chat_id,
                    bridge_chat_url,
                    archive_path,
                    archive_sha256,
                    archive_size,
                    latency_ms,
                    now_ts,
                    receipt_id,
                ),
            )
            conn.execute("COMMIT")

    def _write_gemini_archive_atomic(self, job_id: str, reply_text: str) -> tuple[str, str, int]:
        """Atomically write Gemini reply under runtime_dir/gemini-archives with 0700/0600 perms."""
        day_str = datetime.now(timezone.utc).strftime("%Y%m%d")
        archives_root = self.runtime_dir / "gemini-archives"
        day_dir = archives_root / day_str
        for directory in (archives_root, day_dir):
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            if os.name != "nt":
                try:
                    os.chmod(directory, 0o700)
                except OSError:
                    pass
        digest_name = hashlib.sha256(job_id.encode("utf-8")).hexdigest()[:32]
        final_path = day_dir / f"{digest_name}.md"
        tmp_path = day_dir / f".{digest_name}.{uuid.uuid4().hex[:8]}.tmp"
        data = reply_text.encode("utf-8")
        sha256_hex = hashlib.sha256(data).hexdigest()
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(str(tmp_path), flags, 0o600)
        try:
            if os.name != "nt" and hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(str(tmp_path), str(final_path))
        except BaseException:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        return str(final_path), sha256_hex, len(data)

    def _persist_gemini_owner_and_snapshot(
        self,
        *,
        job_id: str,
        tenant_id: str,
        principal_id: str,
        conversation_id: str,
        prompt_text: str,
        reply_text: str,
    ) -> None:
        now_ts = _now()
        new_messages = [
            {
                "id": f"u_{uuid.uuid4().hex[:16]}",
                "role": "user",
                "content": prompt_text,
                "created_at": now_ts,
            },
            {
                "id": f"a_{uuid.uuid4().hex[:16]}",
                "role": "assistant",
                "content": reply_text,
                "created_at": now_ts,
            },
        ]
        with self._db_lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT messages_json FROM chatgpt_conversation_snapshots WHERE conversation_id=?",
                (conversation_id,),
            ).fetchone()
            merged_messages = list(new_messages)
            if existing is not None:
                try:
                    prior = json.loads(existing["messages_json"] or "[]")
                    if isinstance(prior, list):
                        merged_messages = prior + new_messages
                except (TypeError, ValueError):
                    merged_messages = list(new_messages)
            messages_json = json.dumps(merged_messages, ensure_ascii=False)
            conn.execute(
                """INSERT OR IGNORE INTO chatgpt_session_owners(
                       conversation_id, tenant_id, principal_id, account, created_at
                   ) VALUES(?,?,?,?,?)""",
                (conversation_id, tenant_id, principal_id, "gemini", now_ts),
            )
            conn.execute(
                """INSERT INTO chatgpt_conversation_snapshots(
                       conversation_id, tenant_id, principal_id, account,
                       schema_version, snapshot_epoch, snapshot_seq,
                       messages_json, complete, source, source_job_id, captured_at
                   ) VALUES(?,?,?,?,1,1,1,?,1,'gemini_bridge',?,?)
                   ON CONFLICT(conversation_id) DO UPDATE SET
                       snapshot_seq=snapshot_seq + 1,
                       messages_json=excluded.messages_json,
                       complete=1,
                       source=excluded.source,
                       source_job_id=excluded.source_job_id,
                       captured_at=excluded.captured_at""",
                (
                    conversation_id,
                    tenant_id,
                    principal_id,
                    "gemini",
                    messages_json,
                    job_id,
                    now_ts,
                ),
            )
            conn.execute("COMMIT")

    def _requeue_interrupted_pre_submit_job(self, job_id: str) -> None:
        """Return a pre-submit SIGTERM-interrupted job to queued for restart recovery."""
        with self._db_lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not self._has_crossed_gemini_post_boundary(conn, job_id):
                conn.execute(
                    """UPDATE chatgpt_jobs
                       SET status='queued', phase=NULL, started_at=NULL, error_json=NULL
                       WHERE job_id=? AND status='running'""",
                    (job_id,),
                )
            conn.execute("COMMIT")

    def _read_gemini_prompt_file(self, prompt_path: str | None) -> str:
        if not prompt_path:
            return "ping"
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(prompt_path, flags)
        with os.fdopen(fd, "rb") as handle:
            return handle.read().decode("utf-8")

    def _run_gemini_operation(
        self,
        row,
        *,
        tenant_id: str,
        principal_id: str,
        requested: str,
        prompt_path: str | None,
    ) -> dict[str, Any]:
        job_id = row["job_id"]
        operation = row["operation"]
        started_mono = time.monotonic()
        requested_provider, routing_policy, _target_channel, _idempotent_ro = (
            self._parse_job_channel_args(row)
        )
        with self._db_lock, self._connect() as conn:
            if (
                self._has_crossed_gemini_post_boundary(conn, job_id)
                or self._has_triggered_gemini_fallback(conn, job_id)
            ):
                raise SessionOpsError(
                    "OUTCOME_UNKNOWN",
                    "Gemini job already crossed POST_STARTED/FALLBACK boundary; refusing duplicate POST",
                )

        def _can_fallback_to_chatgpt() -> bool:
            if routing_policy != "gemini_first":
                return False
            if operation == "session.send":
                # Never cross-channel fallback a Gemini-owned conversation to ChatGPT.
                with self._connect() as conn:
                    owner = conn.execute(
                        "SELECT account FROM chatgpt_session_owners WHERE conversation_id=?",
                        (row["conversation_id"],),
                    ).fetchone()
                if owner is None or owner["account"] == "gemini":
                    return False
            total_budget = float(
                getattr(getattr(self, "_gemini_config", None), "total_timeout_sec", 300.0)
            )
            remaining = total_budget - (time.monotonic() - started_mono)
            return remaining >= MIN_CHATGPT_FALLBACK_BUDGET_SECONDS

        router = getattr(self, "_gemini_router", None)
        if router is None:
            if _can_fallback_to_chatgpt():
                self._insert_channel_receipt(
                    job_id=job_id,
                    attempt_seq=None,
                    tenant_id=tenant_id,
                    principal_id=principal_id,
                    operation=operation,
                    requested_provider=requested_provider,
                    routing_policy=routing_policy,
                    resolved_provider="chatgpt",
                    node_url=None,
                    state="FALLBACK_TRIGGERED",
                    fallback_from_provider="gemini",
                    error_code="GEMINI_ROUTER_DISABLED",
                )
                return self._fallback_gemini_to_chatgpt(
                    row,
                    tenant_id=tenant_id,
                    principal_id=principal_id,
                    requested=requested,
                    prompt_path=prompt_path,
                )
            raise SessionOpsError(
                "DEPENDENCY_UNAVAILABLE",
                "Gemini channel router is not enabled on this worker",
                retryable=False,
            )

        prompt_text = self._read_gemini_prompt_file(prompt_path)

        def _on_prepared(node_url: str, _seq: int) -> str:
            return self._insert_channel_receipt(
                job_id=job_id,
                attempt_seq=None,
                tenant_id=tenant_id,
                principal_id=principal_id,
                operation=operation,
                requested_provider=requested_provider,
                routing_policy=routing_policy,
                resolved_provider="gemini",
                node_url=node_url,
                state="PREPARED",
            )

        def _on_before_post(receipt_id: str) -> None:
            self._update_channel_receipt(receipt_id, state="POST_STARTED")

        def _on_pre_submit_error(receipt_id: str, exc: GeminiBridgeError, latency_ms: int) -> None:
            self._update_channel_receipt(
                receipt_id,
                state="NOT_SUBMITTED",
                pre_submit=True,
                http_status=exc.http_status,
                error_code=exc.error_code,
                latency_ms=latency_ms,
            )

        def _on_outcome_unknown(receipt_id: str, exc: GeminiBridgeError, latency_ms: int) -> None:
            self._update_channel_receipt(
                receipt_id,
                state="OUTCOME_UNKNOWN",
                pre_submit=False,
                http_status=exc.http_status,
                error_code=exc.error_code,
                latency_ms=latency_ms,
            )

        try:
            bridge_result, node_url, receipt_id = router.dispatch(
                prompt=prompt_text,
                routing_policy=routing_policy,
                on_attempt_prepared=_on_prepared,
                on_before_post=_on_before_post,
                on_attempt_pre_submit_error=_on_pre_submit_error,
                on_attempt_outcome_unknown=_on_outcome_unknown,
            )
        except GeminiExhaustedPreSubmit as exc:
            if _can_fallback_to_chatgpt():
                self._insert_channel_receipt(
                    job_id=job_id,
                    attempt_seq=None,
                    tenant_id=tenant_id,
                    principal_id=principal_id,
                    operation=operation,
                    requested_provider=requested_provider,
                    routing_policy=routing_policy,
                    resolved_provider="chatgpt",
                    node_url=None,
                    state="FALLBACK_TRIGGERED",
                    fallback_from_provider="gemini",
                    error_code=exc.error_code,
                )
                return self._fallback_gemini_to_chatgpt(
                    row,
                    tenant_id=tenant_id,
                    principal_id=principal_id,
                    requested=requested,
                    prompt_path=prompt_path,
                )
            raise SessionOpsError(
                "RESOURCE_EXHAUSTED",
                f"Gemini bridge unavailable before submission ({exc.error_code}): {exc}",
                retryable=True,
            ) from exc
        except GeminiBridgeError as exc:
            if exc.interrupted and exc.pre_submit:
                self._requeue_interrupted_pre_submit_job(job_id)
                return {"_requeued_for_shutdown": True}
            if exc.http_status in (400, 401, 403, 404):
                raise SessionOpsError(
                    "INVALID_ARGUMENT" if exc.http_status == 400 else "PERMISSION_DENIED",
                    f"Gemini bridge rejected request ({exc.error_code}): {exc}",
                    retryable=False,
                ) from exc
            raise SessionOpsError(
                "OUTCOME_UNKNOWN",
                f"Gemini bridge post-submit failure ({exc.error_code}): {exc}",
                retryable=False,
            ) from exc

        canonical_cid = (
            row["conversation_id"]
            if (operation == "session.send" and row["conversation_id"])
            else str(uuid.uuid4())
        )
        archive_path, archive_sha256, archive_size = self._write_gemini_archive_atomic(
            job_id, bridge_result.reply_text
        )
        self._persist_gemini_owner_and_snapshot(
            job_id=job_id,
            tenant_id=tenant_id,
            principal_id=principal_id,
            conversation_id=canonical_cid,
            prompt_text=prompt_text,
            reply_text=bridge_result.reply_text,
        )
        if receipt_id is not None:
            self._update_channel_receipt(
                receipt_id,
                state="FINALIZED",
                pre_submit=False,
                http_status=bridge_result.http_status,
                conversation_id=canonical_cid,
                bridge_chat_id=bridge_result.chat_id,
                bridge_chat_url=bridge_result.chat_url,
                archive_path=archive_path,
                archive_sha256=archive_sha256,
                archive_size=archive_size,
                latency_ms=bridge_result.latency_ms,
            )
        return {
            "conversation_id": canonical_cid,
            "account": "gemini",
            "provider": "gemini",
            "resolved_provider": "gemini",
            "routing_policy": routing_policy,
            "node_url": node_url,
            "bridge_chat_id": bridge_result.chat_id,
            "bridge_chat_url": bridge_result.chat_url,
            "archive_path": archive_path,
            "archive_sha256": archive_sha256,
            "archive_size": archive_size,
            "receipt_id": receipt_id,
        }

    def _fallback_gemini_to_chatgpt(
        self,
        row,
        *,
        tenant_id: str,
        principal_id: str,
        requested: str,
        prompt_path: str | None,
    ) -> dict[str, Any]:
        fallback_prompt_path = prompt_path
        temp_prompt_path = None
        try:
            if row["operation"] == "session.create":
                self._validate_create_account(requested)
                raw_prompt = self._read_gemini_prompt_file(prompt_path)
                try:
                    args = json.loads(row["arguments_json"] or "{}")
                except (TypeError, ValueError):
                    args = {}
                prefixed = _prepend_turn1_baseline(raw_prompt, repository=args.get("repository"))
                temp_prompt_path = self._write_prompt(prefixed)
                fallback_prompt_path = temp_prompt_path
                result = self._run_session_create(
                    row,
                    tenant_id=tenant_id,
                    principal_id=principal_id,
                    requested=requested,
                    prompt_path=fallback_prompt_path,
                )
            else:
                result = self._run_session_send(
                    row,
                    tenant_id=tenant_id,
                    principal_id=principal_id,
                    requested=requested,
                    prompt_path=fallback_prompt_path,
                )
            if isinstance(result, dict):
                result.setdefault("resolved_provider", "chatgpt")
                result.setdefault("fallback_from_provider", "gemini")
            return result
        finally:
            if temp_prompt_path:
                self._cleanup_prompt_file(temp_prompt_path)
