"""Track B2a: durable Gemini dispatch, receipts, and safe ChatGPT fallback."""

from __future__ import annotations

from .common import *  # noqa: F401,F403
from .gemini_config import (
    GeminiConfigError, GeminiRuntimeConfig, load_gemini_config_from_env,
    resolve_routing_policy,
)
from .gemini_bridge_runner import GeminiBridgeError, GeminiChannelRouter


class GeminiDispatchMixin:
    def _init_gemini_routing(self):
        cfg = load_gemini_config_from_env(chatgpt_workers=getattr(self, "max_workers", 1))
        self._gemini_config = cfg
        self._gemini_bridge_router = GeminiChannelRouter(cfg) if cfg.enabled else None
        self._gemini_router = None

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
            "WHERE receipt_id=? AND state='POST_STARTED'",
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

    def _maybe_dispatch_gemini(self, row):
        cfg = getattr(self, "_gemini_config", None)
        if cfg is None or row["operation"] != "session.create":
            return None
        args = self._gemini_parse_args(row)
        if not cfg.enabled and not args.get("provider") and not args.get("routing_policy"):
            return None

        policy, _target_channel = resolve_routing_policy(
            provider=args.get("provider"),
            routing_policy=args.get("routing_policy"),
            default_routing_policy=cfg.default_routing_policy,
        )
        raw_provider = args.get("provider")
        requested = raw_provider if raw_provider in ("chatgpt", "gemini", "auto") else "auto"
        if policy == "chatgpt_only":
            return None

        router = getattr(self, "_gemini_bridge_router", None)
        if router is None:
            if policy == "gemini_first":
                return None
            raise SessionOpsError("DEPENDENCY_UNAVAILABLE", "Gemini routing is disabled")

        prompt, conversation_id = self._gemini_resolve_prompt_and_conv(row, args)
        receipt, sequence = [None], [None]

        def before_send(node_url):
            self._gemini_before_send(
                row, requested, policy, receipt, sequence, node_url
            )

        try:
            res = router.send(prompt, new_chat=True, conv=None, on_before_send=before_send)
        except GeminiBridgeError as exc:
            return self._gemini_handle_bridge_error(
                exc, row, requested, policy, receipt, sequence
            )
        return self._gemini_finalize_success(
            res, row, prompt, conversation_id, receipt
        )
