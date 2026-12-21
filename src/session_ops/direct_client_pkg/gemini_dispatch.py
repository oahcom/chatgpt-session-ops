"""Track B2a: durable Gemini dispatch, receipts, and safe ChatGPT fallback."""

from __future__ import annotations

from .common import *  # noqa: F401,F403
from .gemini_config import (
    GeminiConfigError, GeminiRuntimeConfig, load_gemini_config_from_env,
    resolve_routing_policy,
)
from .gemini_bridge_runner import (
    GeminiBridgeError,
    GeminiChannelRouter,
    GeminiDispatchResult,
)


class GeminiDispatchMixin:
    def _init_gemini_routing(self):
        cfg = load_gemini_config_from_env(chatgpt_workers=getattr(self, "max_workers", 1))
        self._gemini_config = cfg
        self._gemini_bridge_router = GeminiChannelRouter(cfg) if cfg.enabled else None
        self._gemini_router = self._gemini_bridge_router

    def _stop_gemini_routing(self):
        router = getattr(self, "_gemini_bridge_router", None)
        if router is not None:
            router.close()

    def _gemini_receipt_write(self, sql, params):
        with self._db_lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute(sql, params)
                if cur.rowcount != 1:
                    raise SessionOpsError("CONFLICT", "receipt transition conflict")
                conn.execute("COMMIT")
                return cur.rowcount
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    def _gemini_next_attempt(self, conn, job_id):
        return conn.execute(
            "SELECT COALESCE(MAX(attempt_seq),0)+1 AS n FROM channel_dispatch_receipts WHERE job_id=?",
            (job_id,),
        ).fetchone()["n"]

    def _gemini_insert_receipt(
        self, row, requested, policy, resolved, state, *,
        node_url=None, pre_submit=None, fallback=None, attempt_seq=None,
    ):
        rid, now = "gdr_" + uuid.uuid4().hex, _now()
        with self._db_lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                seq = attempt_seq or self._gemini_next_attempt(conn, row["job_id"])
                conn.execute(
                    "INSERT INTO channel_dispatch_receipts "
                    "(receipt_id,job_id,attempt_seq,tenant_id,principal_id,operation,"
                    "requested_provider,routing_policy,resolved_provider,node_url,state,"
                    "pre_submit,fallback_from_provider,created_at,updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (rid, row["job_id"], seq, row["tenant_id"], row["principal_id"],
                     row["operation"], requested, policy, resolved, node_url, state,
                     pre_submit, fallback, now, now),
                )
                conn.execute("COMMIT")
                return rid, seq
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    def _gemini_archive(self, rid, row, conversation_id, prompt, res):
        directory = Path(self.runtime_dir) / "gemini_archives"
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(directory, 0o700)
        archive_path = directory / f"{rid}.json"
        raw = json.dumps({
            "receipt_id": rid, "job_id": row["job_id"],
            "conversation_id": conversation_id, "operation": row["operation"],
            "prompt": prompt, "reply": res.reply, "node_url": res.node_url,
            "bridge_chat_id": res.bridge_chat_id,
            "bridge_chat_url": res.bridge_chat_url, "created_at": _now(),
        }, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        temp = directory / ("." + rid + "." + uuid.uuid4().hex + ".tmp")
        try:
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
                os.chmod(temp, 0o600)
            os.replace(temp, archive_path)
            dfd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        finally:
            if temp.exists():
                temp.unlink()
        return archive_path, hashlib.sha256(raw).hexdigest(), len(raw)

    def _gemini_resolve_prompt_and_conv(self, row, args):
        path = row["prompt_path"]
        prompt = Path(path).read_text(encoding="utf-8") if path and Path(path).is_file() else args.get("prompt") or ""
        return prompt, row["conversation_id"] or args.get("conversation_id")

    def _gemini_handle_bridge_error(self, exc, row, requested, policy, receipt, sequence):
        if exc.pre_submit:
            if receipt[0] is None:
                receipt[0], sequence[0] = self._gemini_insert_receipt(
                    row, requested, policy, "gemini", "NOT_SUBMITTED",
                    node_url=exc.node_url, pre_submit=1,
                )
            else:
                self._gemini_receipt_write(
                    "UPDATE channel_dispatch_receipts SET state='NOT_SUBMITTED',"
                    "pre_submit=1,http_status=?,error_code=?,updated_at=? "
                    "WHERE receipt_id=? AND state='POST_STARTED'",
                    (exc.http_status, exc.code, _now(), receipt[0]),
                )
            if policy == "gemini_first":
                self._gemini_receipt_write(
                    "UPDATE channel_dispatch_receipts SET state='FALLBACK_TRIGGERED',"
                    "updated_at=? WHERE receipt_id=? AND state='NOT_SUBMITTED'",
                    (_now(), receipt[0]),
                )
                self._gemini_insert_receipt(
                    row, requested, policy, "chatgpt", "PREPARED",
                    fallback="gemini", attempt_seq=sequence[0] + 1,
                )
                return None
            raise SessionOpsError(
                "DEPENDENCY_UNAVAILABLE", exc.message, retryable=exc.retryable
            ) from exc

        if receipt[0] is None:
            receipt[0], sequence[0] = self._gemini_insert_receipt(
                row, requested, policy, "gemini", "OUTCOME_UNKNOWN",
                node_url=exc.node_url, pre_submit=0,
            )
        else:
            self._gemini_receipt_write(
                "UPDATE channel_dispatch_receipts SET state='OUTCOME_UNKNOWN',"
                "pre_submit=0,http_status=?,error_code=?,updated_at=? "
                "WHERE receipt_id=? AND state='POST_STARTED'",
                (exc.http_status, exc.code, _now(), receipt[0]),
            )
        raise SessionOpsError("OUTCOME_UNKNOWN", exc.message, retryable=False) from exc

    def _gemini_finalize_success(self, res, row, prompt, conversation_id, receipt):
        if receipt[0] is None:
            raise SessionOpsError(
                "DEPENDENCY_UNAVAILABLE",
                "Gemini bridge completed without a dispatch receipt",
            )
        if not conversation_id:
            conversation_id = f"gemini:{res.bridge_chat_id}" if res.bridge_chat_id else f"gemini:{uuid.uuid4().hex}"

        self._gemini_receipt_write(
            "UPDATE channel_dispatch_receipts SET state='SUBMITTED',conversation_id=?,"
            "bridge_chat_id=?,bridge_chat_url=?,http_status=?,latency_ms=?,updated_at=? "
            "WHERE receipt_id=? AND state IN ('POST_STARTED','SUBMITTED')",
            (conversation_id, res.bridge_chat_id, res.bridge_chat_url,
             res.http_status, res.latency_ms, _now(), receipt[0]),
        )
        archive_path, digest, size = self._gemini_archive(
            receipt[0], row, conversation_id, prompt, res
        )
        self._gemini_receipt_write(
            "UPDATE channel_dispatch_receipts SET state='FINALIZED',conversation_id=?,"
            "archive_path=?,archive_sha256=?,archive_size=?,updated_at=? "
            "WHERE receipt_id=? AND state='SUBMITTED'",
            (conversation_id, str(archive_path), digest, size, _now(), receipt[0]),
        )
        self._store_owner(conversation_id, row["tenant_id"], row["principal_id"], "gemini")
        return {
            "conversation_id": conversation_id, "reply": res.reply,
            "provider": "gemini", "account": "gemini", "node_url": res.node_url,
            "bridge_chat_id": res.bridge_chat_id, "bridge_chat_url": res.bridge_chat_url,
            "archive_path": str(archive_path), "archive_sha256": digest,
            "archive_size": size, "receipt_id": receipt[0],
        }

    def _gemini_parse_args(self, row):
        if "arguments_json" not in row.keys():
            return {}
        try:
            args = json.loads(row["arguments_json"])
        except (TypeError, ValueError) as exc:
            raise SessionOpsError(
                "INVALID_ARGUMENT", "arguments_json must be a JSON object"
            ) from exc
        if not isinstance(args, dict):
            raise SessionOpsError("INVALID_ARGUMENT", "arguments_json must be a JSON object")
        return args

    def _gemini_before_send(self, row, requested, policy, receipt, sequence, node_url):
        if receipt[0] is not None:
            self._gemini_receipt_write(
                "UPDATE channel_dispatch_receipts SET state='NOT_SUBMITTED',"
                "pre_submit=1,updated_at=? WHERE receipt_id=? AND state='POST_STARTED'",
                (_now(), receipt[0]),
            )
        receipt[0], sequence[0] = self._gemini_insert_receipt(
            row, requested, policy, "gemini", "POST_STARTED",
            node_url=node_url, pre_submit=0,
        )

    @property
    def supports_gemini_routing(self) -> bool:
        return getattr(self, "_gemini_router", None) is not None

    def _gemini_resolve_target_channel(self, operation, args, *, tenant_id, principal_id) -> str:
        if operation == "session.send":
            with self._connect() as c:
                r = c.execute("SELECT account FROM chatgpt_session_owners WHERE conversation_id=? AND tenant_id=? AND principal_id=?",
                              (args["conversation_id"], tenant_id, principal_id)).fetchone()
            return "gemini" if r and r["account"] == "gemini" else "chatgpt"
        if operation == "session.create":
            c = getattr(self, "_gemini_config", None)
            return resolve_routing_policy(
                provider=args.get("provider"), routing_policy=args.get("routing_policy"),
                default_routing_policy=c.default_routing_policy if c and c.enabled else "chatgpt_only",
            )[1]
        return "chatgpt"

    def _gemini_allow_enqueue_without_chatgpt_account(
        self, operation, args, *, tenant_id, principal_id, requested_account
    ) -> bool:
        if operation == "session.create":
            return (requested_account in ("auto", "gemini") and self.supports_gemini_routing
                    and self._gemini_resolve_target_channel(
                        operation, args, tenant_id=tenant_id, principal_id=principal_id
                    ) in ("gemini", "gemini_first"))
        if operation == "session.send":
            owner = self._owner(args["conversation_id"], tenant_id, principal_id)
            if owner["account"] != "gemini":
                return False
            if requested_account not in ("auto", "gemini"):
                raise SessionOpsError("CONFLICT", "requested account does not match the recorded session owner")
            if not self.supports_gemini_routing:
                raise SessionOpsError("DEPENDENCY_UNAVAILABLE", "Gemini routing is disabled")
            return True
        return False

    def _gemini_lookup_send_conv(self, row, args, policy):
        cid = row["conversation_id"] or args.get("conversation_id")
        if not cid:
            if policy == "gemini_only":
                raise SessionOpsError("INVALID_ARGUMENT", "conversation_id is required")
            return None, None, False
        tenant, principal = row["tenant_id"], row["principal_id"]
        with self._connect() as c:
            p = (cid, tenant, principal)
            receipt = c.execute(
                "SELECT bridge_chat_id FROM channel_dispatch_receipts WHERE conversation_id=? AND tenant_id=? AND principal_id=? AND resolved_provider='gemini' AND bridge_chat_id IS NOT NULL ORDER BY created_at DESC, attempt_seq DESC LIMIT 1", p
            ).fetchone()
            own = c.execute(
                "SELECT account FROM chatgpt_session_owners WHERE conversation_id=? AND tenant_id=? AND principal_id=?", p
            ).fetchone()
        if receipt:
            return cid, receipt["bridge_chat_id"], True
        if (own and own["account"] == "gemini") or (isinstance(cid, str) and cid.startswith("gemini:")):
            raise SessionOpsError("NOT_FOUND", "Gemini conversation missing bridge handle")
        if policy == "gemini_only":
            raise SessionOpsError("INVALID_ARGUMENT", "conversation is not a Gemini session")
        return None, None, False

    def _gemini_resolve_dispatch_target(self, row):
        cfg = getattr(self, "_gemini_config", None)
        op = row["operation"]
        if cfg is None or op not in ("session.create", "session.send"):
            return None
        args = self._gemini_parse_args(row)
        policy, _ = resolve_routing_policy(
            provider=args.get("provider"), routing_policy=args.get("routing_policy"),
            default_routing_policy=("chatgpt_only" if (op == "session.send" or not cfg.enabled) else cfg.default_routing_policy),
        )
        raw_provider = args.get("provider")
        requested = raw_provider if raw_provider in ("chatgpt", "gemini", "auto") else "auto"
        if op == "session.send":
            cid, bridge_id, strict = self._gemini_lookup_send_conv(row, args, policy)
            if not strict:
                return None
            if args.get("provider") == "chatgpt" or args.get("routing_policy") == "chatgpt_only":
                raise SessionOpsError("CONFLICT", "cannot route Gemini session to ChatGPT")
            if not cfg.enabled:
                raise SessionOpsError("DEPENDENCY_UNAVAILABLE", "Gemini routing is disabled")
            return requested, policy, "gemini_only", cid, bridge_id, True
        if not cfg.enabled and not args.get("provider") and not args.get("routing_policy"):
            return None
        if policy == "chatgpt_only":
            return None
        return requested, policy, policy, None, None, False

    def _maybe_dispatch_gemini(self, row):
        target = self._gemini_resolve_dispatch_target(row)
        if target is None:
            return None
        requested, policy, effective_policy, cid, bridge_id, strict = target
        cfg = getattr(self, "_gemini_config", None)
        if not getattr(cfg, "enabled", False):
            if strict or effective_policy == "gemini_only":
                raise SessionOpsError("DEPENDENCY_UNAVAILABLE", "Gemini routing is disabled")
            return None
        router = getattr(self, "_gemini_router", None) or getattr(self, "_gemini_bridge_router", None)
        if router is None:
            if strict or effective_policy == "gemini_only":
                raise SessionOpsError("DEPENDENCY_UNAVAILABLE", "Gemini routing is disabled")
            return None
        op = row["operation"]
        args = self._gemini_parse_args(row)
        prompt, conversation_id = self._gemini_resolve_prompt_and_conv(row, args)
        existing_sub = self._gemini_find_submitted_receipt(row["job_id"])
        if existing_sub is not None:
            resumed_cid = existing_sub["conversation_id"] or (cid if strict else None)
            prior_count, prior_text = self._gemini_prior_turn_baseline(
                resumed_cid, row["tenant_id"], row["principal_id"]
            )
            return self._gemini_poll_until_complete(
                router,
                node_url=existing_sub["node_url"],
                bridge_chat_id=existing_sub["bridge_chat_id"],
                bridge_chat_url=existing_sub["bridge_chat_url"],
                row=row,
                prompt=prompt,
                conversation_id=resumed_cid,
                receipt_id=existing_sub["receipt_id"],
                http_status=int(existing_sub["http_status"] or 200),
                prev_model_count=prior_count,
                prev_model_text=prior_text,
                created_at_iso=existing_sub["created_at"],
            )
        receipt, sequence = [None], [None]

        def before_send(node_url):
            self._gemini_before_send(row, requested, effective_policy, receipt, sequence, node_url)

        if not hasattr(router, "submit"):
            try:
                res = router.send(
                    prompt, new_chat=op == "session.create",
                    conv=bridge_id, on_before_send=before_send,
                )
            except GeminiBridgeError as exc:
                return self._gemini_handle_bridge_error(
                    exc, row, requested, effective_policy, receipt, sequence
                )
            return self._gemini_finalize_success(res, row, prompt, cid if strict else None, receipt)

        started = time.monotonic()
        try:
            sub = router.submit(
                prompt, new_chat=op == "session.create",
                conv=bridge_id, on_before_send=before_send,
            )
        except GeminiBridgeError as exc:
            return self._gemini_handle_bridge_error(
                exc, row, requested, effective_policy, receipt, sequence
            )
        if sub.status == "complete" and isinstance(sub.reply, str) and sub.reply.strip():
            res = GeminiDispatchResult(
                node_url=sub.node_url, reply=sub.reply,
                bridge_chat_id=sub.bridge_chat_id, bridge_chat_url=sub.bridge_chat_url,
                http_status=sub.http_status, latency_ms=sub.latency_ms,
            )
            return self._gemini_finalize_success(res, row, prompt, cid if strict else None, receipt)

        resolved_cid = (cid if strict else None) or f"gemini:{sub.bridge_chat_id}"
        self._gemini_receipt_write(
            "UPDATE channel_dispatch_receipts SET state='SUBMITTED',conversation_id=?,"
            "bridge_chat_id=?,bridge_chat_url=?,http_status=?,updated_at=? "
            "WHERE receipt_id=? AND state='POST_STARTED'",
            (resolved_cid, sub.bridge_chat_id, sub.bridge_chat_url,
             sub.http_status, _now(), receipt[0]),
        )
        prior_count, prior_text = self._gemini_prior_turn_baseline(
            resolved_cid, row["tenant_id"], row["principal_id"]
        )
        return self._gemini_poll_until_complete(
            router,
            node_url=sub.node_url,
            bridge_chat_id=sub.bridge_chat_id,
            bridge_chat_url=sub.bridge_chat_url,
            row=row,
            prompt=prompt,
            conversation_id=resolved_cid,
            receipt_id=receipt[0],
            http_status=sub.http_status,
            prev_model_count=max(int(sub.prev_model_count or 0), prior_count),
            prev_model_text=prior_text,
            started=started,
        )

    def _read_gemini_session(
        self, *, conversation_id, tenant_id, principal_id,
        after_message_id=None, limit=20, content_offset=0, message_id=None,
    ):
        import hashlib, json
        from pathlib import Path

        with self._connect() as c:
            rows = c.execute(
                "SELECT receipt_id,archive_path,archive_size,archive_sha256,created_at "
                "FROM channel_dispatch_receipts WHERE conversation_id=? AND tenant_id=? AND principal_id=? "
                "AND resolved_provider='gemini' AND state='FINALIZED' ORDER BY created_at ASC,attempt_seq ASC",
                (conversation_id, tenant_id, principal_id),
            ).fetchall()
        msgs = []
        for r in rows:
            try:
                raw = Path(r["archive_path"]).read_bytes()
                if len(raw) != int(r["archive_size"]) or hashlib.sha256(raw).hexdigest() != r["archive_sha256"]:
                    raise ValueError("archive integrity failure")
                a = json.loads(raw)
                rid, created = r["receipt_id"], r["created_at"]
                msgs.extend((
                    {"message_id": f"{rid}:u", "role": "user", "content": a["prompt"], "created_at": created},
                    {"message_id": f"{rid}:a", "role": "assistant", "content": a["reply"], "created_at": created},
                ))
            except (OSError, ValueError, TypeError, KeyError) as exc:
                raise SessionOpsError("INTERNAL_ERROR", "corrupted or missing Gemini archive") from exc
        return self._paginate_normalized_messages(
            conversation_id=conversation_id, raw_messages=msgs, complete=True,
            after_message_id=after_message_id, limit=limit,
            content_offset=content_offset, message_id=message_id,
        )

    def _gemini_find_submitted_receipt(self, job_id: str):
        with self._connect() as c:
            return c.execute(
                "SELECT receipt_id,conversation_id,node_url,bridge_chat_id,bridge_chat_url,http_status,created_at "
                "FROM channel_dispatch_receipts "
                "WHERE job_id=? AND resolved_provider='gemini' AND state='SUBMITTED' "
                "AND bridge_chat_id IS NOT NULL AND node_url IS NOT NULL "
                "ORDER BY attempt_seq DESC LIMIT 1",
                (job_id,),
            ).fetchone()

    def _gemini_prior_turn_baseline(
        self, conversation_id: str | None, tenant_id: str, principal_id: str
    ) -> tuple[int, str]:
        if not conversation_id:
            return 0, ""
        with self._connect() as c:
            rows = c.execute(
                "SELECT archive_path FROM channel_dispatch_receipts "
                "WHERE conversation_id=? AND tenant_id=? AND principal_id=? "
                "AND resolved_provider='gemini' AND state='FINALIZED' "
                "ORDER BY created_at ASC, attempt_seq ASC",
                (conversation_id, tenant_id, principal_id),
            ).fetchall()
        if not rows:
            return 0, ""
        last_reply = ""
        try:
            raw = Path(rows[-1]["archive_path"]).read_bytes()
            parsed = json.loads(raw)
            if isinstance(parsed, dict) and isinstance(parsed.get("reply"), str):
                last_reply = parsed["reply"]
        except (OSError, ValueError, TypeError, KeyError) as exc:
            logger.warning(
                "gemini_prior_turn_archive_unreadable conv_id=%s err=%s",
                conversation_id, exc,
            )
            last_reply = ""
        return len(rows), last_reply

    def _gemini_poll_until_complete(
        self, router, *, node_url: str, bridge_chat_id: str,
        bridge_chat_url: str | None, row, prompt: str,
        conversation_id: str | None, receipt_id: str,
        http_status: int = 200, prev_model_count: int = 0,
        prev_model_text: str = "", started: float | None = None,
        created_at_iso: str | None = None,
    ):
        cfg = getattr(self, "_gemini_config", None)
        total_timeout = float(getattr(cfg, "total_timeout_sec", 300.0) or 300.0)
        base_interval = float(getattr(cfg, "probe_interval_sec", 12.0) or 12.0)
        if started is not None:
            started_at = started
        elif created_at_iso:
            try:
                created_dt = datetime.fromisoformat(created_at_iso.replace("Z", "+00:00"))
                elapsed = max(0.0, (datetime.now(timezone.utc) - created_dt).total_seconds())
                started_at = time.monotonic() - elapsed
            except ValueError:
                started_at = time.monotonic()
        else:
            started_at = time.monotonic()
        deadline = started_at + total_timeout
        stop_event = getattr(router, "_stop_event", None)
        consecutive_errors = 0

        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._gemini_receipt_write(
                    "UPDATE channel_dispatch_receipts SET state='OUTCOME_UNKNOWN',"
                    "error_code='PROBE_TIMEOUT',updated_at=? "
                    "WHERE receipt_id=? AND state='SUBMITTED'",
                    (_now(), receipt_id),
                )
                raise SessionOpsError(
                    "OUTCOME_UNKNOWN",
                    f"Gemini reply not ready after {int(total_timeout)}s (conv={bridge_chat_id})",
                    retryable=False,
                )
            if stop_event is not None and stop_event.is_set():
                raise SessionOpsError(
                    "SERVICE_UNAVAILABLE",
                    "Gemini worker shutting down; submitted job preserved for recovery",
                    retryable=True,
                )
            try:
                data = router.probe(
                    node_url,
                    bridge_chat_id,
                    prev_model_count=prev_model_count,
                    prev_model_text=prev_model_text,
                )
                consecutive_errors = 0
            except GeminiBridgeError as exc:
                if not exc.retryable:
                    self._gemini_receipt_write(
                        "UPDATE channel_dispatch_receipts SET state='OUTCOME_UNKNOWN',"
                        "http_status=?,error_code=?,updated_at=? "
                        "WHERE receipt_id=? AND state='SUBMITTED'",
                        (exc.http_status, exc.code, _now(), receipt_id),
                    )
                    raise SessionOpsError("OUTCOME_UNKNOWN", exc.message, retryable=False) from exc
                consecutive_errors += 1
                logger.warning(
                    "gemini_probe_transient_error job_id=%s conv=%s attempt=%d err=%s",
                    row["job_id"], bridge_chat_id, consecutive_errors, exc,
                )
                wait_s = min(remaining, max(base_interval, min(30.0, base_interval * consecutive_errors)))
                if stop_event is not None:
                    if stop_event.wait(wait_s):
                        raise SessionOpsError(
                            "SERVICE_UNAVAILABLE",
                            "Gemini worker shutting down; submitted job preserved for recovery",
                            retryable=True,
                        )
                else:
                    time.sleep(wait_s)
                continue
            except Exception as exc:
                consecutive_errors += 1
                logger.warning(
                    "gemini_probe_transient_error job_id=%s conv=%s attempt=%d err=%s",
                    row["job_id"], bridge_chat_id, consecutive_errors, exc,
                )
                wait_s = min(remaining, max(base_interval, min(30.0, base_interval * consecutive_errors)))
                if stop_event is not None:
                    if stop_event.wait(wait_s):
                        raise SessionOpsError(
                            "SERVICE_UNAVAILABLE",
                            "Gemini worker shutting down; submitted job preserved for recovery",
                            retryable=True,
                        )
                else:
                    time.sleep(wait_s)
                continue

            status = data.get("status")
            reply = data.get("reply")
            if status == "complete" and isinstance(reply, str) and reply.strip():
                res = GeminiDispatchResult(
                    node_url=node_url,
                    reply=reply,
                    bridge_chat_id=data.get("conv") or data.get("chatId") or bridge_chat_id,
                    bridge_chat_url=data.get("url") or bridge_chat_url,
                    http_status=http_status,
                    latency_ms=int((time.monotonic() - started_at) * 1000),
                )
                return self._gemini_finalize_success(res, row, prompt, conversation_id, [receipt_id])
            if status == "error":
                err_msg = str(data.get("error") or "Gemini cloud task returned error")
                self._gemini_receipt_write(
                    "UPDATE channel_dispatch_receipts SET state='OUTCOME_UNKNOWN',"
                    "error_code='GEMINI_CLOUD_ERROR',updated_at=? "
                    "WHERE receipt_id=? AND state='SUBMITTED'",
                    (_now(), receipt_id),
                )
                raise SessionOpsError("OUTCOME_UNKNOWN", err_msg, retryable=False)

            wait_s = min(remaining, base_interval)
            if stop_event is not None:
                if stop_event.wait(wait_s):
                    raise SessionOpsError(
                        "SERVICE_UNAVAILABLE",
                        "Gemini worker shutting down; submitted job preserved for recovery",
                        retryable=True,
                    )
            else:
                time.sleep(wait_s)

    @staticmethod
    def _gemini_fail_closed_running_jobs(conn) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        # Recoverable SUBMITTED Gemini jobs (already have durable bridge_chat_id + node_url):
        # re-queue for /probe harvest without re-POSTing.
        conn.execute(
            "UPDATE chatgpt_jobs "
            "SET status='queued', started_at=NULL, completed_at=NULL, "
            "outcome_unknown=0, error_json=NULL "
            "WHERE status='running' "
            "AND EXISTS ("
            "SELECT 1 FROM channel_dispatch_receipts r "
            "WHERE r.job_id=chatgpt_jobs.job_id "
            "AND r.resolved_provider='gemini' "
            "AND r.state='SUBMITTED' "
            "AND r.bridge_chat_id IS NOT NULL "
            "AND r.node_url IS NOT NULL"
            ") "
            "AND NOT EXISTS ("
            "SELECT 1 FROM channel_dispatch_receipts r2 "
            "WHERE r2.job_id=chatgpt_jobs.job_id "
            "AND r2.state IN ('POST_STARTED','OUTCOME_UNKNOWN')"
            ")",
        )
        # Non-recoverable POST_STARTED (or SUBMITTED missing handle) must still fail closed.
        conn.execute(
            "UPDATE channel_dispatch_receipts "
            "SET state='OUTCOME_UNKNOWN', updated_at=? "
            "WHERE (state='POST_STARTED' OR (state='SUBMITTED' AND (bridge_chat_id IS NULL OR node_url IS NULL))) "
            "AND EXISTS ("
            "SELECT 1 FROM chatgpt_jobs j "
            "WHERE j.job_id=channel_dispatch_receipts.job_id "
            "AND j.status='running'"
            ")",
            (now_iso,),
        )
        conn.execute(
            "UPDATE chatgpt_jobs "
            "SET status='failed', completed_at=?, outcome_unknown=1, error_json=? "
            "WHERE status='running' "
            "AND EXISTS ("
            "SELECT 1 FROM channel_dispatch_receipts r "
            "WHERE r.job_id=chatgpt_jobs.job_id "
            "AND (r.state IN ('POST_STARTED','OUTCOME_UNKNOWN') "
            "     OR (r.state='SUBMITTED' AND (r.bridge_chat_id IS NULL OR r.node_url IS NULL)))"
            ")",
            (
                now_iso,
                json.dumps({"code": "OUTCOME_UNKNOWN", "retryable": False}),
            ),
        )

    @staticmethod
    def _gemini_is_recovery_blocked(conn, job_id: str) -> bool:
        return conn.execute(
            "SELECT 1 FROM channel_dispatch_receipts "
            "WHERE job_id=? "
            "AND (state IN ('POST_STARTED','OUTCOME_UNKNOWN') "
            "     OR (state='SUBMITTED' AND (bridge_chat_id IS NULL OR node_url IS NULL))) "
            "LIMIT 1",
            (job_id,),
        ).fetchone() is not None
