"""Track B2a: durable Gemini dispatch, receipts, and safe ChatGPT fallback."""

from __future__ import annotations

from ..sqlite_security import with_immediate_tx
from .common import *  # noqa: F401,F403
from .gemini_config import (
    GeminiConfigError, GeminiRuntimeConfig, load_gemini_config_from_env,
    resolve_routing_policy,
)
from .gemini_bridge_runner import GeminiBridgeError, GeminiChannelRouter


def sync_chatgpt_fallback_receipt(
    conn, job_id: str, *, status: str, outcome_unknown: bool = False,
    conversation_id: str | None = None, result: dict | None = None,
    archive_path: str | None = None, archive_sha256: str | None = None,
    archive_size: int | None = None, updated_at: str | None = None,
) -> int:
    """Close gemini_first -> chatgpt fallback receipts in the job terminal tx."""
    t = "channel_dispatch_receipts"
    if not conn.execute(f"SELECT 1 FROM sqlite_master WHERE type='table' AND name='{t}'").fetchone():
        return 0
    scope = "job_id=? AND resolved_provider='chatgpt' AND fallback_from_provider='gemini'"
    if not conn.execute(f"SELECT 1 FROM {t} WHERE {scope} AND state IN ('PREPARED','POST_STARTED','SUBMITTED') LIMIT 1", (job_id,)).fetchone():
        return 0
    ts = updated_at or _now()
    if status == "succeeded":
        r = result if isinstance(result, dict) else {}
        archive_path = archive_path if archive_path is not None else r.get("archive_path")
        archive_sha256 = archive_sha256 if archive_sha256 is not None else r.get("archive_sha256")
        archive_size = archive_size if archive_size is not None else r.get("archive_size")
        cid = conversation_id.strip() if isinstance(conversation_id, str) and conversation_id.strip() else None
        apath = archive_path.strip() if isinstance(archive_path, str) and archive_path.strip() else None
        asha = archive_sha256.strip() if isinstance(archive_sha256, str) and archive_sha256.strip() else None
        asize = archive_size if type(archive_size) is int and archive_size > 0 else None
        conn.execute(f"UPDATE {t} SET state='POST_STARTED',updated_at=? WHERE {scope} AND state='PREPARED'", (ts, job_id))
        if cid and apath and asha and asize is not None:
            return conn.execute(f"UPDATE {t} SET state='FINALIZED',conversation_id=?,archive_path=?,archive_sha256=?,archive_size=?,updated_at=? WHERE {scope} AND state IN ('POST_STARTED','SUBMITTED')", (cid, apath, asha, asize, ts, job_id)).rowcount
        logger.warning("chatgpt_fallback_receipt_missing_finalized_evidence job_id=%s has_conv=%s has_archive=%s", job_id, bool(cid), bool(apath and asha and asize is not None))
        return conn.execute(f"UPDATE {t} SET state='SUBMITTED',conversation_id=COALESCE(?,conversation_id),updated_at=? WHERE {scope} AND state='POST_STARTED'", (cid, ts, job_id)).rowcount if cid else 0
    if status == "failed":
        if outcome_unknown:
            return conn.execute(f"UPDATE {t} SET state='OUTCOME_UNKNOWN',updated_at=? WHERE {scope} AND state IN ('PREPARED','POST_STARTED','SUBMITTED')", (ts, job_id)).rowcount
        n = conn.execute(f"UPDATE {t} SET state='NOT_SUBMITTED',pre_submit=1,updated_at=? WHERE {scope} AND state='PREPARED'", (ts, job_id)).rowcount
        return n + conn.execute(f"UPDATE {t} SET state='OUTCOME_UNKNOWN',updated_at=? WHERE {scope} AND state IN ('POST_STARTED','SUBMITTED')", (ts, job_id)).rowcount
    return 0


class GeminiDispatchMixin:
    _sync_chatgpt_fallback_receipt = staticmethod(sync_chatgpt_fallback_receipt)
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
        def _body(conn):
            cur = conn.execute(sql, params)
            if cur.rowcount != 1:
                raise SessionOpsError("CONFLICT", "receipt transition conflict")
            return cur.rowcount

        return with_immediate_tx(self._connect, _body, db_lock=self._db_lock)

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

        def _body(conn):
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
            return rid, seq

        return with_immediate_tx(self._connect, _body, db_lock=self._db_lock)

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
            with_immediate_tx(
                self._connect,
                lambda c: self._gemini_sync_send_attempt(
                    c, row, "NOT_SUBMITTED", ("DISPATCH_ARMED",), _now(), rearm_prepared=(policy == "gemini_first")
                ),
                db_lock=self._db_lock,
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
        with_immediate_tx(
            self._connect,
            lambda c: self._gemini_sync_send_attempt(
                c, row, "OUTCOME_UNKNOWN", ("DISPATCH_ARMED", "SUBMITTED"), _now()
            ),
            db_lock=self._db_lock,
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

    def _gemini_iso_at(self, ep):
        return datetime.fromtimestamp(ep, tz=timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")

    def _gemini_probe_tx(self, row, rec_sql, rec_params, job_set, job_params, att_state, cid=None):
        now_ts = _now()
        def _body(conn):
            if rec_sql and conn.execute(rec_sql, (now_ts, *rec_params)).rowcount != 1 and att_state == "FINALIZED":
                raise SessionOpsError("CONFLICT", "receipt transition conflict")
            cj = conn.execute(
                f"UPDATE chatgpt_jobs SET phase='completed',completed_at=?,prompt_path=NULL,{job_set} "
                "WHERE job_id=? AND status='running'", (now_ts, *job_params, row["job_id"]))
            if cj.rowcount == 1 and row["operation"] == "session.send":
                conn.execute(
                    "UPDATE chatgpt_session_send_attempts SET state=?,updated_at=? "
                    "WHERE job_id=? AND state IN ('DISPATCH_ARMED','SUBMITTED')",
                    (att_state, now_ts, row["job_id"]))
            return cj.rowcount == 1
        if not with_immediate_tx(self._connect, _body, db_lock=self._db_lock):
            return
        if att_state == "FINALIZED" and cid:
            self._store_owner(cid, row["tenant_id"], row["principal_id"], "gemini")
        p = row["prompt_path"]
        if p:
            cleaner = getattr(self, "_cleanup_prompt_file", None)
            try:
                cleaner(p) if callable(cleaner) else Path(p).unlink(missing_ok=True)
            except OSError:
                pass
        wake = cid or row["conversation_id"]
        if row["operation"] == "session.send" and wake:
            fn = getattr(self, "_dispatch_next_queued_session_send", None)
            if callable(fn):
                fn(wake)
        for name in ("_notify_events_dispatcher", "_notify_job_waiters"):
            fn = getattr(self, name, None)
            if callable(fn):
                try:
                    fn()
                except Exception:
                    logger.exception("gemini_notify_error fn=%s", name)

    def _gemini_mark_submitted(self, res, row, conversation_id, receipt):
        if receipt[0] is None:
            raise SessionOpsError("DEPENDENCY_UNAVAILABLE", "Gemini bridge submitted without a dispatch receipt")
        if not res.bridge_chat_id:
            raise SessionOpsError("OUTCOME_UNKNOWN", "Gemini bridge running response missing chat id", retryable=False)
        cid = conversation_id or f"gemini:{res.bridge_chat_id}"
        interval = float(getattr(getattr(self, "_gemini_config", None), "probe_interval_sec", 12.0))
        self._gemini_receipt_write(
            "UPDATE channel_dispatch_receipts SET state='SUBMITTED',conversation_id=?,bridge_chat_id=?,"
            "bridge_chat_url=?,prev_model_count=?,http_status=?,latency_ms=?,updated_at=? "
            "WHERE receipt_id=? AND state='POST_STARTED'",
            (cid, res.bridge_chat_id, res.bridge_chat_url, max(0, int(res.prev_model_count)),
             res.http_status, res.latency_ms, _now(), receipt[0]))
        return {"_harvest_pending": True, "conversation_id": cid, "account": "gemini",
                "_harvest_after": self._gemini_iso_at(time.time() + interval)}

    def _gemini_probe_reschedule(self, job_id, delay, *, bump_attempts):
        col = ",harvest_attempts=COALESCE(harvest_attempts,0)+1" if bump_attempts else ""
        with_immediate_tx(self._connect, lambda c: c.execute(
            f"UPDATE chatgpt_jobs SET harvest_after=?{col} WHERE job_id=? AND status='running'",
            (self._gemini_iso_at(time.time() + delay), job_id)), db_lock=self._db_lock)

    def _gemini_probe_fail_unknown(self, row, receipt_id, code, message, *, http_status=None):
        err = json.dumps({"code": code, "message": str(message)[:240], "retryable": False})
        self._gemini_probe_tx(
            row,
            "UPDATE channel_dispatch_receipts SET updated_at=?,state='OUTCOME_UNKNOWN',error_code=?,"
            "http_status=COALESCE(?,http_status) WHERE receipt_id=? AND state='SUBMITTED'"
            if receipt_id is not None else None,
            (code, http_status, receipt_id),
            "status='failed',outcome_unknown=1,error_json=?", (err,), "OUTCOME_UNKNOWN")

    def _gemini_probe_finalize(self, row, rec, data):
        from types import SimpleNamespace
        rid = rec["receipt_id"]
        cid = rec["conversation_id"] or row["conversation_id"] or f"gemini:{rec['bridge_chat_id']}"
        prompt, _ = self._gemini_resolve_prompt_and_conv(row, self._gemini_parse_args(row))
        res = SimpleNamespace(reply=data["reply"], node_url=rec["node_url"],
            bridge_chat_id=rec["bridge_chat_id"], bridge_chat_url=data.get("url") or rec["bridge_chat_url"])
        apath, digest, size = self._gemini_archive(rid, row, cid, prompt, res)
        payload = json.dumps({"conversation_id": cid, "reply": res.reply, "provider": "gemini",
            "account": "gemini", "node_url": res.node_url, "bridge_chat_id": res.bridge_chat_id,
            "bridge_chat_url": res.bridge_chat_url, "archive_path": str(apath),
            "archive_sha256": digest, "archive_size": size, "receipt_id": rid})
        self._gemini_probe_tx(
            row,
            "UPDATE channel_dispatch_receipts SET updated_at=?,state='FINALIZED',conversation_id=?,"
            "bridge_chat_url=COALESCE(?,bridge_chat_url),archive_path=?,archive_sha256=?,"
            "archive_size=? WHERE receipt_id=? AND state='SUBMITTED'",
            (cid, res.bridge_chat_url, str(apath), digest, size, rid),
            "status='succeeded',conversation_id=?,resolved_account='gemini',result_json=?",
            (cid, payload), "FINALIZED", cid)

    def _gemini_probe_one(self, row):
        import urllib.error
        job_id, cfg = row["job_id"], getattr(self, "_gemini_config", None)
        interval = float(getattr(cfg, "probe_interval_sec", 12.0))
        timeout = float(getattr(cfg, "total_timeout_sec", 300.0))
        with self._connect() as conn:
            rec = conn.execute(
                "SELECT receipt_id,node_url,bridge_chat_id,bridge_chat_url,conversation_id,prev_model_count "
                "FROM channel_dispatch_receipts WHERE job_id=? AND resolved_provider='gemini' "
                "AND state='SUBMITTED' ORDER BY attempt_seq DESC LIMIT 1", (job_id,)).fetchone()
        router = getattr(self, "_gemini_router", None) or getattr(self, "_gemini_bridge_router", None)
        if not rec or not (rec["node_url"] or "").strip() or not (rec["bridge_chat_id"] or "").strip() or not router:
            return self._gemini_probe_fail_unknown(row, rec["receipt_id"] if rec else None, "OUTCOME_UNKNOWN", "missing gemini probe handle")
        rid, now_ep = rec["receipt_id"], time.time()
        try:
            dt = datetime.fromisoformat(str(row["submitted_at"] or row["created_at"]).replace("Z", "+00:00"))
            base_ep = (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).timestamp()
        except (TypeError, ValueError, OverflowError):
            base_ep = now_ep
        deadline = base_ep + timeout
        if now_ep >= deadline:
            return self._gemini_probe_fail_unknown(row, rid, "PROBE_TIMEOUT", "gemini probe deadline exceeded")
        try:
            data = router.probe(rec["node_url"], rec["bridge_chat_id"], prev_model_count=int(rec["prev_model_count"] or 0))
        except (GeminiBridgeError, OSError, TimeoutError, urllib.error.URLError) as exc:
            is_be = isinstance(exc, GeminiBridgeError)
            msg, hstat = (exc.message, exc.http_status) if is_be else (str(exc), None)
            if is_be and not exc.retryable:
                return self._gemini_probe_fail_unknown(row, rid, exc.code, msg, http_status=hstat)
            delay = min(60.0, interval * (2 ** min(int(row["harvest_attempts"] or 0), 3)))
            if now_ep + delay >= deadline:
                return self._gemini_probe_fail_unknown(row, rid, "PROBE_TIMEOUT", msg, http_status=hstat)
            return self._gemini_probe_reschedule(job_id, delay, bump_attempts=True)
        status, reply = (data.get("status"), data.get("reply")) if isinstance(data, dict) else (None, None)
        if status == "running":
            return self._gemini_probe_reschedule(job_id, interval, bump_attempts=False)
        if status == "complete" and data.get("ok") is not False and isinstance(reply, str) and reply.strip():
            return self._gemini_probe_finalize(row, rec, data)
        err = data.get("error") if isinstance(data, dict) and isinstance(data.get("error"), str) else None
        self._gemini_probe_fail_unknown(row, rid, "PROBE_REMOTE_ERROR", err or "invalid probe status")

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

    @staticmethod
    def _gemini_sync_send_attempt(conn, row, to_state, from_states, now, *, rearm_prepared=False):
        if row["operation"] != "session.send":
            return
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='chatgpt_session_send_attempts'").fetchone():
            return
        ph = ",".join("?" for _ in from_states)
        conn.execute(
            f"UPDATE chatgpt_session_send_attempts SET state=?,updated_at=? WHERE job_id=? AND state IN ({ph})",
            (to_state, now, row["job_id"], *from_states),
        )
        if rearm_prepared:
            conn.execute(
                "UPDATE chatgpt_session_send_attempts SET state='PREPARED',updated_at=? WHERE job_id=? AND state='NOT_SUBMITTED'",
                (now, row["job_id"]),
            )

    def _gemini_before_send(self, row, requested, policy, receipt, sequence, node_url):
        rid, now = "gdr_" + uuid.uuid4().hex, _now()

        def _body(conn):
            if receipt[0] is not None:
                cur = conn.execute(
                    "UPDATE channel_dispatch_receipts SET state='NOT_SUBMITTED',"
                    "pre_submit=1,updated_at=? WHERE receipt_id=? AND state='POST_STARTED'",
                    (now, receipt[0]),
                )
                if cur.rowcount != 1:
                    raise SessionOpsError("CONFLICT", "receipt transition conflict")
            seq = self._gemini_next_attempt(conn, row["job_id"])
            conn.execute(
                "INSERT INTO channel_dispatch_receipts "
                "(receipt_id,job_id,attempt_seq,tenant_id,principal_id,operation,"
                "requested_provider,routing_policy,resolved_provider,node_url,state,"
                "pre_submit,fallback_from_provider,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (rid, row["job_id"], seq, row["tenant_id"], row["principal_id"],
                 row["operation"], requested, policy, "gemini", node_url, "POST_STARTED",
                 0, None, now, now),
            )
            self._gemini_sync_send_attempt(conn, row, "DISPATCH_ARMED", ("PREPARED",), now)
            return rid, seq

        receipt[0], sequence[0] = with_immediate_tx(self._connect, _body, db_lock=self._db_lock)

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
        receipt, sequence = [None], [None]

        def before_send(node_url):
            self._gemini_before_send(row, requested, effective_policy, receipt, sequence, node_url)

        try:
            res = router.submit(
                prompt, new_chat=op == "session.create",
                conv=bridge_id, on_before_send=before_send,
            )
        except GeminiBridgeError as exc:
            return self._gemini_handle_bridge_error(
                exc, row, requested, effective_policy, receipt, sequence
            )
        if res.status == "running":
            return self._gemini_mark_submitted(res, row, cid if strict else None, receipt)
        return self._gemini_finalize_success(res, row, prompt, cid if strict else None, receipt)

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

    @staticmethod
    def _gemini_fail_closed_running_jobs(conn) -> None:
        now = _now()
        ok_r = "r.resolved_provider='gemini' AND r.state='SUBMITTED' AND r.bridge_chat_id IS NOT NULL AND length(trim(r.bridge_chat_id))>0 AND r.node_url IS NOT NULL AND length(trim(r.node_url))>0"
        valid_sub = f"EXISTS (SELECT 1 FROM channel_dispatch_receipts r WHERE r.job_id=chatgpt_jobs.job_id AND {ok_r})"
        sub_col = lambda col: f"(SELECT r.{col} FROM channel_dispatch_receipts r WHERE r.job_id=chatgpt_jobs.job_id AND r.resolved_provider='gemini' AND r.state='SUBMITTED' ORDER BY r.attempt_seq DESC LIMIT 1)"
        conn.execute(
            f"UPDATE chatgpt_jobs SET phase='harvesting',resolved_account='gemini',"
            f"conversation_id=COALESCE(conversation_id,{sub_col('conversation_id')}),"
            f"submitted_at=COALESCE(submitted_at,{sub_col('updated_at')}),harvest_after=? "
            f"WHERE status='running' AND (phase IS NULL OR phase!='harvesting') AND {valid_sub}", (now,))
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='chatgpt_session_send_attempts'").fetchone():
            conn.execute(
                f"UPDATE chatgpt_session_send_attempts SET state='SUBMITTED',updated_at=? WHERE state='DISPATCH_ARMED' "
                f"AND EXISTS (SELECT 1 FROM chatgpt_jobs j JOIN channel_dispatch_receipts r ON r.job_id=j.job_id "
                f"WHERE j.job_id=chatgpt_session_send_attempts.job_id AND j.operation='session.send' AND j.status='running' AND {ok_r})", (now,))
        conn.execute(
            "UPDATE channel_dispatch_receipts SET state='OUTCOME_UNKNOWN',updated_at=? "
            "WHERE resolved_provider='gemini' "
            "AND (state='POST_STARTED' OR (state='SUBMITTED' AND (bridge_chat_id IS NULL OR length(trim(bridge_chat_id))=0 OR node_url IS NULL OR length(trim(node_url))=0))) "
            "AND EXISTS (SELECT 1 FROM chatgpt_jobs j WHERE j.job_id=channel_dispatch_receipts.job_id AND j.status='running')", (now,))
        conn.execute(
            "UPDATE chatgpt_jobs SET status='failed',phase='completed',completed_at=?,outcome_unknown=1,error_json=? "
            f"WHERE status='running' AND (phase IS NULL OR phase!='harvesting' OR NOT {valid_sub}) "
            "AND EXISTS (SELECT 1 FROM channel_dispatch_receipts r WHERE r.job_id=chatgpt_jobs.job_id AND r.resolved_provider='gemini' AND r.state IN ('POST_STARTED','SUBMITTED','OUTCOME_UNKNOWN'))",
            (now, json.dumps({"code": "OUTCOME_UNKNOWN", "retryable": False})))

    @staticmethod
    def _gemini_is_recovery_blocked(conn, job_id: str) -> bool:
        return conn.execute(
            "SELECT 1 FROM channel_dispatch_receipts "
            "WHERE job_id=? AND resolved_provider='gemini' "
            "AND state IN ('POST_STARTED','SUBMITTED','OUTCOME_UNKNOWN') "
            "LIMIT 1",
            (job_id,),
        ).fetchone() is not None
