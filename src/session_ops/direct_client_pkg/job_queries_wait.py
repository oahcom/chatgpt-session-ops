"""Domain mixin: job_queries_wait."""

from __future__ import annotations

from .common import *  # noqa: F401,F403


class JobQueriesWaitMixin:
    def get_job(self, *, principal_id, tenant_id, job_id):
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM chatgpt_jobs WHERE job_id=?", (job_id,)).fetchone()
        if not row or row["tenant_id"] != tenant_id or row["principal_id"] != principal_id:
            raise SessionOpsError("NOT_FOUND", "job not found")
        return self._job_payload_with_diagnostics(row)

    def list_activity_jobs(
        self,
        tenant_id,
        principal_id,
        *,
        recent_window_days=7,
        max_conversations=20,
        max_jobs_per_conversation=3,
    ):
        """Read local Job activity only; this method never contacts ChatGPT."""
        for name, value, maximum in (
            ("recent_window_days", recent_window_days, 30),
            ("max_conversations", max_conversations, 50),
            ("max_jobs_per_conversation", max_jobs_per_conversation, 10),
        ):
            if type(value) is not int or not 1 <= value <= maximum:
                raise SessionOpsError(
                    "INVALID_ARGUMENT", "%s is outside its allowed range" % name
                )
        if not isinstance(tenant_id, str) or not tenant_id:
            raise SessionOpsError("INVALID_ARGUMENT", "tenant_id is required")
        if not isinstance(principal_id, str) or not principal_id:
            raise SessionOpsError("INVALID_ARGUMENT", "principal_id is required")

        generated = datetime.now(timezone.utc)
        cutoff = (
            generated.timestamp() - recent_window_days * 86400
        )
        cutoff_text = datetime.fromtimestamp(
            cutoff, timezone.utc
        ).isoformat().replace("+00:00", "Z")
        as_of = generated.isoformat().replace("+00:00", "Z")
        where = """
            tenant_id = ? AND principal_id = ?
            AND (
                status IN ('queued', 'running')
                OR outcome_unknown = 1
                OR created_at >= ?
            )
        """
        identity = (tenant_id, principal_id, cutoff_text)
        queued_threshold, running_threshold = self._stall_thresholds()

        def project(row):
            created = datetime.fromisoformat(
                row["created_at"].replace("Z", "+00:00")
            )
            age = max(0, int((generated - created).total_seconds()))
            status = row["status"]
            stale = (
                (status == "queued" and age > queued_threshold)
                or (status == "running" and age > running_threshold)
            )
            return {
                "job_id": row["job_id"],
                "operation": row["operation"],
                "status": status,
                "created_at": row["created_at"],
                "started_at": row["started_at"],
                "completed_at": row["completed_at"],
                "outcome_unknown": bool(row["outcome_unknown"]),
                "age_seconds": age,
                "stale_hint": stale,
            }

        with self._connect() as conn:
            total_conversations, total_conversation_jobs = conn.execute(
                """
                SELECT COUNT(DISTINCT conversation_id), COUNT(*)
                FROM chatgpt_jobs
                WHERE """ + where + """
                  AND conversation_id IS NOT NULL
                """,
                identity,
            ).fetchone()
            conversation_rows = conn.execute(
                """
                SELECT conversation_id,
                       MAX(created_at) AS last_job_at,
                       COUNT(*) AS total_job_count,
                       SUM(CASE WHEN status IN ('queued','running')
                                      OR outcome_unknown = 1
                                THEN 1 ELSE 0 END) AS unresolved_job_count
                FROM chatgpt_jobs
                WHERE """ + where + """
                  AND conversation_id IS NOT NULL
                GROUP BY conversation_id
                ORDER BY last_job_at DESC, conversation_id DESC
                LIMIT ?
                """,
                (*identity, max_conversations),
            ).fetchall()
            conversations = []
            jobs_by_conversation: dict[str, list[Any]] = {}
            if conversation_rows:
                conv_ids = [group["conversation_id"] for group in conversation_rows]
                placeholders = ",".join("?" for _ in conv_ids)
                ranked_rows = conn.execute(
                    """
                    SELECT conversation_id, job_id, operation, status, created_at,
                           started_at, completed_at, outcome_unknown
                    FROM (
                        SELECT conversation_id, job_id, operation, status, created_at,
                               started_at, completed_at, outcome_unknown,
                               ROW_NUMBER() OVER (
                                   PARTITION BY conversation_id
                                   ORDER BY CASE
                                                WHEN status IN ('queued','running')
                                                     OR outcome_unknown = 1 THEN 0
                                                ELSE 1
                                            END ASC,
                                            created_at DESC, job_id DESC
                               ) AS rn
                        FROM chatgpt_jobs
                        WHERE """ + where + f"""
                          AND conversation_id IN ({placeholders})
                    )
                    WHERE rn <= ?
                    ORDER BY conversation_id, rn ASC
                    """,
                    (*identity, *conv_ids, max_jobs_per_conversation),
                ).fetchall()
                for row in ranked_rows:
                    jobs_by_conversation.setdefault(row["conversation_id"], []).append(row)
            for group in conversation_rows:
                rows = jobs_by_conversation.get(group["conversation_id"], ())
                conversations.append({
                    "conversation_id": group["conversation_id"],
                    "last_job_at": group["last_job_at"],
                    "total_job_count": int(group["total_job_count"]),
                    "unresolved_job_count": int(
                        group["unresolved_job_count"] or 0
                    ),
                    "jobs": [project(row) for row in rows],
                })

            pending_total = conn.execute(
                "SELECT COUNT(*) FROM chatgpt_jobs WHERE " + where
                + " AND conversation_id IS NULL",
                identity,
            ).fetchone()[0]
            pending_rows = conn.execute(
                """
                SELECT job_id, operation, status, created_at,
                       started_at, completed_at, outcome_unknown
                FROM chatgpt_jobs
                WHERE """ + where + """
                  AND conversation_id IS NULL
                ORDER BY CASE
                             WHEN status IN ('queued','running')
                                  OR outcome_unknown = 1 THEN 0
                             ELSE 1
                         END ASC,
                         created_at DESC, job_id DESC
                LIMIT ?
                """,
                (*identity, max_jobs_per_conversation),
            ).fetchall()

        omitted_conversations = max(0, int(total_conversations) - len(conversation_rows))
        omitted_jobs = (
            int(total_conversation_jobs)
            - sum(len(conversation["jobs"]) for conversation in conversations)
            + int(pending_total)
            - len(pending_rows)
        )
        return {
            "conversations": conversations,
            "pending_conversation_jobs": [project(row) for row in pending_rows],
            "omitted_counts": {
                "conversations": omitted_conversations,
                "jobs": omitted_jobs,
            },
            "truncated": bool(omitted_conversations or omitted_jobs),
            "as_of": as_of,
        }

    def wait_jobs(
        self,
        *,
        principal_id,
        tenant_id,
        job_ids,
        timeout_seconds=180,
        wait_mode="all",
        include_reply=True,
        wait_cursor=None,
    ):
        import base64
        import binascii

        started = time.monotonic()
        if (
            isinstance(job_ids, (str, bytes))
            or not isinstance(job_ids, (list, tuple))
            or not 1 <= len(job_ids) <= 16
        ):
            raise SessionOpsError("INVALID_ARGUMENT", "job_ids must contain between 1 and 16 job IDs")
        job_id_pattern = r"cgj_[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
        if any(not isinstance(jid, str) or re.fullmatch(job_id_pattern, jid) is None for jid in job_ids):
            raise SessionOpsError("INVALID_ARGUMENT", "job_ids contains an invalid job ID")
        if len(set(job_ids)) != len(job_ids):
            raise SessionOpsError("INVALID_ARGUMENT", "job_ids must contain unique job IDs")
        if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, int) or not 1 <= timeout_seconds <= 240:
            raise SessionOpsError("INVALID_ARGUMENT", "timeout_seconds must be an integer between 1 and 240")
        if wait_mode not in ("all", "any"):
            raise SessionOpsError("INVALID_ARGUMENT", "wait_mode must be all or any")
        if not isinstance(include_reply, bool):
            raise SessionOpsError("INVALID_ARGUMENT", "include_reply must be a boolean")

        canonical_job_ids = sorted(job_ids)
        cursor_versions = None
        if wait_cursor is not None:
            try:
                if (
                    not isinstance(wait_cursor, str)
                    or not 1 <= len(wait_cursor) <= 4096
                    or re.fullmatch(r"[A-Za-z0-9_-]+", wait_cursor) is None
                ):
                    raise ValueError("invalid cursor encoding")
                padded = wait_cursor + ("=" * ((4 - len(wait_cursor) % 4) % 4))
                decoded = base64.b64decode(
                    padded.encode("ascii"),
                    altchars=b"-_",
                    validate=True,
                )
                cursor_payload = json.loads(decoded.decode("utf-8"))
                if (
                    not isinstance(cursor_payload, dict)
                    or set(cursor_payload) != {
                        "v",
                        "tenant_id",
                        "principal_id",
                        "job_ids",
                        "terminal_versions",
                    }
                    or cursor_payload["v"] != 1
                    or isinstance(cursor_payload["v"], bool)
                    or cursor_payload["tenant_id"] != tenant_id
                    or cursor_payload["principal_id"] != principal_id
                    or cursor_payload["job_ids"] != canonical_job_ids
                    or not isinstance(cursor_payload["terminal_versions"], dict)
                    or set(cursor_payload["terminal_versions"]) != set(canonical_job_ids)
                ):
                    raise ValueError("cursor identity or job set mismatch")
                cursor_versions = cursor_payload["terminal_versions"]
                if any(
                    isinstance(version, bool)
                    or not isinstance(version, int)
                    or version < 0
                    for version in cursor_versions.values()
                ):
                    raise ValueError("invalid terminal version watermark")
            except (ValueError, TypeError, KeyError, UnicodeError, binascii.Error):
                raise SessionOpsError("INVALID_ARGUMENT", "wait_cursor is invalid or does not match this caller and job set")

        initial_snapshots = [
            self.get_job(principal_id=principal_id, tenant_id=tenant_id, job_id=jid)
            for jid in job_ids
        ]
        if cursor_versions is not None:
            for job in initial_snapshots:
                current_version = job.get("terminal_version")
                if (
                    isinstance(current_version, bool)
                    or not isinstance(current_version, int)
                    or current_version < cursor_versions[job["job_id"]]
                ):
                    raise SessionOpsError("INVALID_ARGUMENT", "wait_cursor terminal version watermark is ahead of the current job")

        deadline = started + timeout_seconds
        terminal_states = frozenset(("succeeded", "failed"))
        timed_out = False

        with self._job_waiters:
            while True:
                snapshots = [
                    self.get_job(principal_id=principal_id, tenant_id=tenant_id, job_id=jid)
                    for jid in job_ids
                ]
                terminal_count = sum(1 for j in snapshots if j["status"] in terminal_states)
                completed = (terminal_count >= 1) if wait_mode == "any" else (terminal_count == len(job_ids))
                if completed:
                    break
                if self._closed:
                    timed_out = True
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                self._job_waiters.wait(timeout=min(remaining, 1.0))

        if include_reply and not timed_out:
            reply_jobs = [
                job for job in snapshots
                if job["status"] == "succeeded" and job.get("conversation_id")
            ]
            total_budget = (
                24576 if len(reply_jobs) == 1 else 32768
            )
            reply_budget = (
                total_budget // len(reply_jobs) if reply_jobs else 0
            )
            for job in reply_jobs:
                if time.monotonic() - started >= 245.0:
                    break
                if reply_budget < 256:
                    job["latest_reply"] = ""
                    job["reply_truncated"] = True
                    job["latest_reply_truncated"] = True
                    continue
                try:
                    remaining_reply_budget = max(
                        1.0, min(10.0, 245.0 - (time.monotonic() - started))
                    )
                    conversation = self.read_session(
                        principal_id=principal_id,
                        tenant_id=tenant_id,
                        conversation_id=job["conversation_id"],
                        limit=50,
                        _refresh_timeout_seconds=remaining_reply_budget,
                    )
                    messages = conversation.get("messages", [])
                    if not isinstance(messages, list):
                        continue
                    latest_reply = None
                    upstream_truncated = False
                    for message in reversed(messages):
                        if (
                            isinstance(message, dict)
                            and message.get("role") == "assistant"
                            and isinstance(message.get("content"), str)
                        ):
                            latest_reply = message["content"]
                            upstream_truncated = bool(message.get("content_truncated", False))
                            break
                    if latest_reply is None:
                        continue
                    reply, _chars, truncated, _raw_bytes, _json_bytes = (
                        _utf8_prefix_by_budget(latest_reply, reply_budget)
                    )
                    final_truncated = upstream_truncated or truncated
                    job["latest_reply"] = reply
                    job["reply_truncated"] = final_truncated
                    job["latest_reply_truncated"] = final_truncated
                except Exception:
                    continue

        terminal_versions = {}
        for job in snapshots:
            version = job.get("terminal_version")
            if isinstance(version, bool) or not isinstance(version, int) or version < 0:
                raise SessionOpsError("DEPENDENCY_UNAVAILABLE", "job terminal_version is malformed")
            terminal_versions[job["job_id"]] = version

        cursor_payload = {
            "v": 1,
            "tenant_id": tenant_id,
            "principal_id": principal_id,
            "job_ids": canonical_job_ids,
            "terminal_versions": {
                job_id: terminal_versions[job_id]
                for job_id in canonical_job_ids
            },
        }
        cursor_bytes = json.dumps(
            cursor_payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        next_cursor = base64.urlsafe_b64encode(cursor_bytes).decode("ascii").rstrip("=")

        elapsed = time.monotonic() - started
        return {
            "timed_out": timed_out,
            "wait_mode": wait_mode,
            "elapsed_seconds": round(elapsed, 3),
            "jobs": snapshots,
            "wait_cursor": next_cursor,
            "next_poll_after_ms": 1000 if timed_out else 0,
        }

    @staticmethod
    def _job_payload(row):
        result = dict(row)
        return {
            "job_id": result["job_id"],
            "operation": result["operation"],
            "status": result["status"],
            "terminal_version": int(result["terminal_version"]),
            "conversation_id": result["conversation_id"],
            "created_at": result["created_at"],
            "started_at": result["started_at"],
            "completed_at": result["completed_at"],
            "result": json.loads(result["result_json"]) if result["result_json"] else None,
            "error": json.loads(result["error_json"]) if result["error_json"] else None,
            "outcome_unknown": bool(result["outcome_unknown"]),
        }

    @staticmethod
    def _stall_thresholds() -> tuple[int, int]:
        try:
            queued = int(
                os.getenv(
                    "SO_MCP_STALL_QUEUED_SECONDS",
                    str(CHATGPT_STALL_QUEUED_THRESHOLD_SECONDS),
                )
            )
        except (TypeError, ValueError):
            queued = CHATGPT_STALL_QUEUED_THRESHOLD_SECONDS
        try:
            running = int(
                os.getenv(
                    "SO_MCP_STALL_RUNNING_SECONDS",
                    str(CHATGPT_STALL_RUNNING_THRESHOLD_SECONDS),
                )
            )
        except (TypeError, ValueError):
            running = CHATGPT_STALL_RUNNING_THRESHOLD_SECONDS
        return max(1, queued), max(1, running)

    @staticmethod
    def _parse_iso_utc(raw_ts: str | None) -> datetime | None:
        if not raw_ts or not isinstance(raw_ts, str):
            return None
        try:
            dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except (TypeError, ValueError, OverflowError):
            return None

    def _job_payload_with_diagnostics(self, row) -> dict[str, Any]:
        payload = self._job_payload(row)
        row_dict = dict(row)
        status = payload["status"]
        now_dt = datetime.now(timezone.utc)
        created_dt = self._parse_iso_utc(payload.get("created_at"))
        started_dt = self._parse_iso_utc(payload.get("started_at"))
        completed_dt = self._parse_iso_utc(payload.get("completed_at"))
        if status in ("succeeded", "failed"):
            ref_start = created_dt
            ref_end = completed_dt or now_dt
        elif status == "running":
            ref_start = started_dt or created_dt
            ref_end = now_dt
        else:
            ref_start = created_dt
            ref_end = now_dt
        elapsed_seconds = (
            max(0, int((ref_end - ref_start).total_seconds()))
            if ref_start is not None
            else None
        )
        age_seconds = (
            max(0, int((ref_end - created_dt).total_seconds()))
            if created_dt is not None
            else elapsed_seconds
        )
        phase = row_dict.get("phase")
        harvest_attempts = int(row_dict.get("harvest_attempts") or 0)
        next_harvest_at = row_dict.get("harvest_after")
        account = row_dict.get("resolved_account") or row_dict.get("requested_account")
        if account == "auto":
            account = None

        worker_heartbeat_stale: bool | None = None
        account_cooldown_remaining: float | None = None
        stall_warning = False
        stall_reason: str | None = None

        if status in ("queued", "running"):
            hb = self.worker_heartbeat_snapshot()
            if self.execution_mode == "gateway":
                worker_heartbeat_stale = bool(not hb.get("present") or hb.get("stale"))
            elif hb.get("present"):
                worker_heartbeat_stale = bool(hb.get("stale"))
            else:
                worker_heartbeat_stale = False
            account_cooldown_remaining = self._read_account_cooldown_remaining_seconds(
                account, worker_stale=bool(worker_heartbeat_stale)
            )
            if (
                self.execution_mode != "gateway"
                and account
                and (account_cooldown_remaining is None or account_cooldown_remaining <= 0.0)
            ):
                mem_until = self._get_harvest_cooldown_until(account)
                if mem_until > time.time():
                    account_cooldown_remaining = round(mem_until - time.time(), 1)
            queued_threshold, running_threshold = self._stall_thresholds()
            if worker_heartbeat_stale:
                stall_warning = True
                stall_reason = "worker_heartbeat_stale"
            elif account_cooldown_remaining is not None and account_cooldown_remaining > 0.0:
                stall_warning = True
                stall_reason = "account_cooldown"
            elif status == "queued" and elapsed_seconds is not None and elapsed_seconds > queued_threshold:
                stall_warning = True
                stall_reason = "queued_exceeded_threshold"
            elif (
                status == "running"
                and (
                    (elapsed_seconds is not None and elapsed_seconds > running_threshold)
                    or (age_seconds is not None and age_seconds > running_threshold)
                )
            ):
                stall_warning = True
                stall_reason = "running_exceeded_threshold"

        payload["phase"] = phase if isinstance(phase, str) else None
        payload["elapsed_seconds"] = elapsed_seconds
        payload["age_seconds"] = age_seconds
        payload["harvest_attempts"] = harvest_attempts
        payload["rate_limit_deferrals"] = int(row_dict.get("rate_limit_deferrals") or 0)
        payload["next_harvest_at"] = next_harvest_at if isinstance(next_harvest_at, str) else None
        payload["worker_heartbeat_stale"] = worker_heartbeat_stale
        payload["account_cooldown_remaining_seconds"] = account_cooldown_remaining
        payload["stall_warning"] = stall_warning
        payload["stall_reason"] = stall_reason
        return payload
