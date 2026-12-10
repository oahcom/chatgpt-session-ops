"""Domain mixin: work_item_submit."""

from __future__ import annotations

import inspect

from .common import *  # noqa: F401,F403


class WorkItemSubmitMixin:
    def _run_work_item_submit(self, row):
        """Private Attempt-aware worker: CLI → durable receipt → atomic finalization.

        It is reachable only through internal WorkItem worker dispatch after
        the public MCP tool has authenticated and persisted the Attempt/Job.
        """
        context = row.get("_work_item_attempt") if isinstance(row, dict) else None
        if not isinstance(context, dict):
            raise SessionOpsError("CONFLICT", "claimed WorkItem Attempt context is missing")
        api = self._cli.ChatGPTAPI(account=context["account"])
        try:
            try:
                evidence = self._execute_or_reconcile_work_item_submit(
                    api, context, row
                )
                if isinstance(evidence, dict) and evidence.get("_reconcile_pending"):
                    return evidence
            except Exception as exc:
                if (
                    isinstance(exc, SessionOpsError)
                    and context["submitted_at"] is None
                    and exc.code == "RESOURCE_EXHAUSTED"
                ):
                    raise
                self._handle_work_item_submit_error(api, context, exc)

            # The CLI has returned verified SUBMITTED evidence. From this
            # point onward, *any* local validation/archive/SQLite failure is
            # ambiguous with respect to the remote side effect. Never let a
            # local CONFLICT downgrade POST_STARTED to NOT_SUBMITTED.
            try:
                self.persist_work_item_submit_evidence(
                    row["job_id"], context["attempt_id"], api, evidence
                )
            except Exception as exc:
                raise SessionOpsError(
                    "OUTCOME_UNKNOWN",
                    "remote WorkItem send returned evidence but local evidence persistence failed",
                ) from exc
            finalized = self._finalize_work_item_job(row["job_id"])
            if finalized is None:
                raise SessionOpsError(
                    "FINALIZATION_PENDING",
                    "verified WorkItem evidence is durable; only local finalization may be retried",
                    retryable=True,
                )
            return finalized
        finally:
            self._close_work_item_api_session(api)

    def _execute_or_reconcile_work_item_submit(self, api, context, row):
        if context["submitted_at"] is not None:
            if context["http_status"] != 200 or not context["user_message_id"]:
                raise SessionOpsError(
                    "OUTCOME_UNKNOWN",
                    "accepted WorkItem checkpoint is incomplete; refusing another POST",
                )
            cd = self._get_harvest_cooldown_until(context["account"])
            if cd > time.time():
                return self._defer_work_item_reconciliation(
                    row, context, next_probe_at=cd
                )
            return self._reconcile_work_item_submit_get(api, context, row)
        if self._get_submit_cooldown_until(context["account"]) > time.time():
            raise SessionOpsError(
                "RESOURCE_EXHAUSTED",
                "pinned account is in submit cooldown; conversation POST was not attempted",
                retryable=True,
            )
        # Allocate the stable message identity before invoking the
        # callback. Modern CLI passes it to before_post(user_id);
        # legacy/test adapters may invoke before_post() without an
        # argument, but must still commit the same POST_STARTED id.
        if not context.get("user_message_id"):
            context["user_message_id"] = str(uuid.uuid4())
        api.last_user_message_id = context["user_message_id"]
        try:
            return self._cli.execute_work_item_submit(
                api,
                context["attempt_id"],
                context["work_item_id"],
                context["conversation_id"],
                context["session_link_id"],
                row["prompt_path"],
                context["_prompt_text"],
                before_post=lambda user_message_id=None: self.mark_work_item_submit_post_started(
                    row["job_id"],
                    context["attempt_id"],
                    user_message_id or context["user_message_id"],
                ),
                on_submitted=lambda user_message_id, status, _headers: self.mark_work_item_submit_submitted(
                    row["job_id"],
                    context["attempt_id"],
                    user_message_id,
                    status,
                ),
                return_after_submitted=True,
            )
        except Exception:
            # A transport/SSE failure after the HTTP 200 callback is
            # not a reason to abandon collection or ever POST again.
            # Re-read the durable checkpoint and switch to GET-only
            # reconciliation in this same collector if acceptance
            # was committed before the failure.
            with self._connect() as conn:
                accepted = conn.execute(
                    "SELECT user_message_id,submitted_at,http_status "
                    "FROM chatgpt_work_item_submit_receipts "
                    "WHERE job_id=? AND attempt_id=? "
                    "AND state IN ('POST_STARTED','OUTCOME_UNKNOWN')",
                    (row["job_id"], context["attempt_id"]),
                ).fetchone()
            if not accepted or not accepted["submitted_at"]:
                raise
            context["user_message_id"] = accepted["user_message_id"]
            context["submitted_at"] = accepted["submitted_at"]
            context["http_status"] = accepted["http_status"]
            # Collector-error recovery is another GET-only entrypoint.
            if context["http_status"] != 200 or not context["user_message_id"]:
                raise SessionOpsError(
                    "OUTCOME_UNKNOWN", "incomplete WorkItem checkpoint"
                )
            cd = self._get_harvest_cooldown_until(context["account"])
            if cd > time.time():
                return self._defer_work_item_reconciliation(
                    row, context, next_probe_at=cd
                )
            return self._reconcile_work_item_submit_get(api, context, row)

    def _resolve_429_cooldown_seconds(self, api) -> float:
        retry_after = getattr(api, "_retry_after", None)
        try:
            cooldown_seconds = (
                retry_after(60, getattr(api, "last_body", None))
                if callable(retry_after)
                else self._cli.COOLDOWN_429
            )
        except Exception:
            # A malformed/missing Retry-After must never prevent
            # the authoritative 429 from cooling the pinned account.
            cooldown_seconds = self._cli.COOLDOWN_429
        try:
            cooldown_seconds = float(cooldown_seconds)
        except (TypeError, ValueError, OverflowError):
            cooldown_seconds = float(self._cli.COOLDOWN_429)
        return max(5.0, min(cooldown_seconds, 3600.0))

    def _handle_work_item_submit_error(self, api, context, exc) -> None:
        if getattr(exc, "status", None) == 401:
            self._mark_account_auth_unavailable(
                context["account"],
                "WorkItem upstream HTTP 401; credentials rejected",
            )
        if context["submitted_at"] is not None:
            if getattr(exc, "status", None) == 429:
                cooldown_seconds = self._resolve_429_cooldown_seconds(api)
                # This only cools the pinned account; accepted recovery
                # remains GET-only and never falls back to a new POST.
                cooldown_persisted = self._cooldown_bound_account_after_429(
                    context["account"],
                    cooldown_seconds=cooldown_seconds,
                )
                if not cooldown_persisted:
                    raise SessionOpsError(
                        "COOLDOWN_PERSISTENCE_FAILED",
                        "Reconciliation GET returned HTTP 429; pinned-account cooldown persistence failed and the account was quarantined; accepted POST remains unreconciled and must not be resent",
                        retryable=False,
                    ) from exc
                raise SessionOpsError(
                    "OUTCOME_UNKNOWN",
                    "Reconciliation GET returned HTTP 429; pinned-account cooldown was recorded; accepted POST remains unreconciled and must not be resent",
                    retryable=False,
                ) from exc
            raise SessionOpsError(
                "OUTCOME_UNKNOWN",
                "ChatGPT accepted this WorkItem POST, but read-only reconciliation did not complete; no resend was attempted",
            ) from exc
        code = getattr(exc, "code", None)
        if getattr(exc, "status", None) == 429:
            cooldown_seconds = self._resolve_429_cooldown_seconds(api)
            cooldown_persisted = self._cooldown_bound_account_after_429(
                context["account"],
                cooldown_seconds=cooldown_seconds,
                scope="submit",
            )
            detail = (
                "WorkItem HTTP 429; pinned account cooldown recorded"
                if cooldown_persisted
                else "WorkItem HTTP 429; submit cooldown is active in this process but durable persistence failed"
            )
            if code == "NOT_SUBMITTED":
                raise SessionOpsError(
                    "RESOURCE_EXHAUSTED",
                    detail,
                    retryable=cooldown_persisted,
                ) from exc
            raise SessionOpsError(
                "OUTCOME_UNKNOWN",
                detail + "; conversation POST may have been accepted",
            ) from exc
        if code == "NOT_SUBMITTED" and getattr(exc, "status", None) in (0, 502, 503, 504):
            raise SessionOpsError(
                "DEPENDENCY_UNAVAILABLE",
                "WorkItem requirements/proxy preflight failed before conversation POST",
                retryable=True,
            ) from exc
        if code not in ("NOT_SUBMITTED", "OUTCOME_UNKNOWN"):
            code = "OUTCOME_UNKNOWN"
        raise SessionOpsError(
            code,
            "WorkItem CLI submission did not produce verified evidence",
        ) from exc

    @staticmethod
    def _close_work_item_api_session(api) -> None:
        session = getattr(api, "session", None)
        close = getattr(session, "close", None)
        if callable(close):
            try:
                close()
            except Exception as cleanup_exc:
                # Cleanup must not replace a primary failure.
                print(
                    "WARNING: WorkItem API session cleanup failed: %s: %s"
                    % (type(cleanup_exc).__name__, cleanup_exc),
                    file=sys.stderr,
                    flush=True,
                )

    @staticmethod
    def _is_known_not_submitted(api, status):
        certainty = getattr(api, "last_send_certainty", None)
        if certainty == "NOT_SUBMITTED":
            return True
        # Compatibility with adapters predating certainty tracking.
        return certainty is None and status in (400, 401, 403, 404, 413, 422, 429)

    @staticmethod
    def _known_send_failure(api, status):
        stage = getattr(api, "last_send_stage", None)
        if stage == "requirements":
            return ChatGPTDirectClient._requirements_failure(api)
        if status == 413:
            return SessionOpsError("RESOURCE_EXHAUSTED", "ChatGPT rejected the conversation POST with HTTP 413; no conversation was created")
        if status == 429:
            return SessionOpsError("RESOURCE_EXHAUSTED", "ChatGPT rate-limited the conversation POST before accepting it", retryable=True)
        if status == 401:
            return SessionOpsError("UNAUTHENTICATED", "ChatGPT rejected the conversation POST authentication")
        if status == 403:
            return SessionOpsError("PERMISSION_DENIED", "ChatGPT rejected the conversation POST")
        if status in (400, 422):
            return SessionOpsError("INVALID_ARGUMENT", "ChatGPT rejected the conversation payload with HTTP %s" % status)
        if status == 404:
            return SessionOpsError("NOT_FOUND", "ChatGPT conversation endpoint returned HTTP 404")
        return SessionOpsError("DEPENDENCY_UNAVAILABLE", "ChatGPT request failed before submission at stage %s" % (stage or "unknown"), retryable=True)

    @staticmethod
    def _requirements_failure(api):
        # The WorkItem preflight adapter normalizes malformed 200-without-token
        # responses to last_failure_status=502 while retaining last_status for
        # the raw upstream response. Prefer the durable classified status.
        status = getattr(api, "last_failure_status", None)
        if not isinstance(status, int) or isinstance(status, bool):
            status = getattr(api, "last_status", 0)
        if status == 429:
            return SessionOpsError(
                "RESOURCE_EXHAUSTED",
                "ChatGPT requirements endpoint rate-limited before conversation POST; request was not submitted",
                retryable=True,
            )
        if status == 401:
            return SessionOpsError(
                "UNAUTHENTICATED",
                "ChatGPT authentication failed before conversation POST; request was not submitted",
            )
        if status == 403:
            return SessionOpsError(
                "PERMISSION_DENIED",
                "ChatGPT requirements endpoint denied permission before conversation POST; request was not submitted",
                retryable=False,
            )
        return SessionOpsError(
            "DEPENDENCY_UNAVAILABLE",
            "ChatGPT requirements token unavailable before conversation POST; request was not submitted",
            retryable=True,
        )

    @staticmethod
    def _parse_auto_link_work_item_id(
        current_job: Any,
    ) -> tuple[str | None, dict[str, Any] | None]:
        try:
            arguments = json.loads(current_job["arguments_json"])
        except (TypeError, ValueError):
            return None, {"linked": False, "reason": "invalid_work_item_arguments"}
        if not isinstance(arguments, dict):
            return None, {"linked": False, "reason": "invalid_work_item_arguments"}
        work_item_id = arguments.get("work_item_id")
        if work_item_id is None:
            return None, None
        if not isinstance(work_item_id, str) or re.fullmatch(
            r"wi_[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}",
            work_item_id,
        ) is None:
            return None, {
                "linked": False,
                "work_item_id": work_item_id,
                "reason": "invalid_work_item_arguments",
            }
        return work_item_id, None

    def _auto_link_work_item_locked(
        self,
        conn: sqlite3.Connection,
        *,
        current_job: Any,
        conversation_id: str,
        linked_at: str,
    ) -> dict[str, Any] | None:
        work_item_id, parse_result = self._parse_auto_link_work_item_id(current_job)
        if work_item_id is None:
            return parse_result

        required_tables = {
            row["name"]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if not {
            "work_items",
            "work_item_owners",
            "work_item_grants",
            "session_links",
            "session_retirements",
        }.issubset(required_tables):
            return {
                "linked": False,
                "work_item_id": work_item_id,
                "reason": "authority_schema_unavailable",
            }

        work_item = conn.execute(
            "SELECT o.tenant_id, o.owner_principal_id, w.status "
            "FROM work_item_owners AS o "
            "JOIN work_items AS w ON w.work_item_id = o.work_item_id "
            "WHERE o.work_item_id = ?",
            (work_item_id,),
        ).fetchone()
        if (
            work_item is None
            or work_item["tenant_id"] != current_job["tenant_id"]
        ):
            return {
                "linked": False,
                "work_item_id": work_item_id,
                "reason": "not_authorized",
            }
        is_owner = (
            work_item["owner_principal_id"] == current_job["principal_id"]
        )
        has_write_grant = conn.execute(
            "SELECT 1 FROM work_item_grants "
            "WHERE work_item_id=? AND principal_id=? AND scope='write' LIMIT 1",
            (work_item_id, current_job["principal_id"]),
        ).fetchone() is not None
        if not is_owner and not has_write_grant:
            return {
                "linked": False,
                "work_item_id": work_item_id,
                "reason": "not_authorized",
            }
        if work_item["status"] in ("completed", "cancelled"):
            return {
                "linked": False,
                "work_item_id": work_item_id,
                "reason": "work_item_terminal",
            }

        retired = conn.execute(
            "SELECT 1 FROM session_retirements "
            "WHERE session_id=? LIMIT 1",
            (conversation_id,),
        ).fetchone()
        if retired is not None:
            return {
                "linked": False,
                "work_item_id": work_item_id,
                "reason": "session_retired",
            }

        session_rows = conn.execute(
            "SELECT link_id, work_item_id FROM session_links "
            "WHERE session_id=? AND unlinked_at IS NULL",
            (conversation_id,),
        ).fetchall()
        work_item_rows = conn.execute(
            "SELECT link_id, session_id FROM session_links "
            "WHERE work_item_id=? AND unlinked_at IS NULL",
            (work_item_id,),
        ).fetchall()
        if len(session_rows) == 1 and len(work_item_rows) == 1:
            if (
                session_rows[0]["work_item_id"] == work_item_id
                and work_item_rows[0]["session_id"] == conversation_id
                and session_rows[0]["link_id"] == work_item_rows[0]["link_id"]
            ):
                return {
                    "linked": True,
                    "reused": True,
                    "work_item_id": work_item_id,
                    "link_id": session_rows[0]["link_id"],
                }
        if session_rows:
            return {
                "linked": False,
                "work_item_id": work_item_id,
                "reason": "session_already_linked",
            }
        if work_item_rows:
            return {
                "linked": False,
                "work_item_id": work_item_id,
                "reason": "work_item_already_linked",
            }

        link_id = "sl_" + str(uuid.uuid4())
        conn.execute(
            "INSERT INTO session_links "
            "(link_id, session_id, work_item_id, linked_at, unlinked_at) "
            "VALUES (?, ?, ?, ?, NULL)",
            (link_id, conversation_id, work_item_id, linked_at),
        )
        return {
            "linked": True,
            "reused": False,
            "work_item_id": work_item_id,
            "link_id": link_id,
        }

    def _reconcile_work_item_submit_get(self, api, context, row, *, skip_submit_lock=False, account_lock_held=False, lease_guard=None):
        """Run accepted WorkItem GET reconciliation; skips submit flock when fenced by reconcile lease."""
        account = context["account"]
        with (nullcontext() if (skip_submit_lock or account_lock_held) else self._get_account_submit_lock(account)):
            # Accepted work is pinned to its original account. Preserve
            # operator-disable and health checks before read-only GET
            # reconciliation without letting POST submit cooldown block GET.
            validate_fn = self._validate_create_account
            if "check_submit_cooldown" in inspect.signature(validate_fn).parameters:
                validate_fn(account, check_submit_cooldown=False)
            else:
                validate_fn(account)
            if lease_guard is not None and not lease_guard():
                raise SessionOpsError("OUTCOME_UNKNOWN", "stale reconciliation fencing token before WorkItem GET")
            return self._cli.reconcile_work_item_submit(
                api,
                context["attempt_id"],
                context["work_item_id"],
                context["conversation_id"],
                context["session_link_id"],
                row["prompt_path"],
                context["_prompt_text"],
                context["user_message_id"],
                context["http_status"],
            )

    def _defer_work_item_reconciliation(self, row, ctx, *, next_probe_at):
        jid, now_ts = row["job_id"], _now()
        probe_at = self._format_harvest_after(max(float(next_probe_at), time.time() + 5.0))
        with self._db_lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            job = conn.execute("SELECT status FROM chatgpt_jobs WHERE job_id=?", (jid,)).fetchone()
            rec = conn.execute("SELECT state FROM chatgpt_job_reconciliations WHERE job_id=?", (jid,)).fetchone()
            if not job or job["status"] != "running" or (rec and rec["state"] in ("completed", "outcome_unknown")):
                conn.execute("ROLLBACK")
                raise SessionOpsError("OUTCOME_UNKNOWN", "cannot defer WorkItem reconciliation", retryable=False)
            conn.execute("UPDATE chatgpt_jobs SET phase='RECONCILE_PENDING',resolved_account=? WHERE job_id=? AND status='running'", (ctx["account"], jid))
            conn.execute("INSERT OR IGNORE INTO chatgpt_job_reconciliations(job_id,account_id,user_message_id,submitted_at,http_status,state,next_probe_at,updated_at) VALUES(?,?,?,?,200,'pending',?,?)", (jid, ctx["account"], ctx["user_message_id"], ctx["submitted_at"], probe_at, now_ts))
            conn.execute("UPDATE chatgpt_job_reconciliations SET next_probe_at=MAX(next_probe_at,?),updated_at=? WHERE job_id=? AND state='pending'", (probe_at, now_ts, jid))
            conn.execute("COMMIT")
        self._harvest_wakeup.set()
        return {"_reconcile_pending": True, "account": ctx["account"], "conversation_id": ctx["conversation_id"]}
