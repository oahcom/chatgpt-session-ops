"""Domain mixin: snapshot_session_storage."""

from __future__ import annotations

from .common import *  # noqa: F401,F403


class SnapshotSessionStorageMixin:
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

    def _read_fresh_snapshot_messages(
        self, conn, *, conversation_id: str, tenant_id: str, principal_id: str, account: str
    ) -> tuple[list[dict[str, Any]], bool] | None:
        """Load and validate cached snapshot messages if fresh for the given owner."""
        snap_row = conn.execute(
            "SELECT * FROM chatgpt_conversation_snapshots WHERE conversation_id=?",
            (conversation_id,),
        ).fetchone()
        if not self._is_snapshot_fresh(
            conn,
            snap_row,
            conversation_id=conversation_id,
            tenant_id=tenant_id,
            principal_id=principal_id,
            account=account,
        ):
            return None
        try:
            messages = json.loads(snap_row["messages_json"])
        except Exception:
            return None
        if not isinstance(messages, list):
            return None
        return messages, bool(snap_row["complete"])

    @staticmethod
    def _is_upstream_read_timeout(status: int, upstream_error: Any) -> bool:
        """Return True when an upstream conversation read status/error indicates a timeout."""
        return status in (408, 504) or (
            status == 0
            and any(tok in str(upstream_error).lower() for tok in ("timeout", "timed out"))
        )

    def _write_reply_archive(self, job_id: str, reply: str) -> tuple[str | None, str]:
        """Durably write raw assistant reply bytes to a private, symlink-safe, create-once file."""
        raw = reply.encode("utf-8")
        digest = hashlib.sha256(raw).hexdigest()
        runtime_dir = getattr(self, "runtime_dir", None)
        if not runtime_dir or not job_id:
            return None, digest
        safe_id = re.sub(r"[^A-Za-z0-9._-]", "_", str(job_id)).strip(".")
        if not safe_id:
            return None, digest
        archive_dir = Path(runtime_dir) / "reply_archives"
        created_dir = not archive_dir.exists()
        archive_dir.mkdir(parents=True, exist_ok=True)
        dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        if created_dir:
            parent_fd = os.open(str(archive_dir.parent), dir_flags)
            try:
                os.fsync(parent_fd)
            finally:
                os.close(parent_fd)
        dir_fd = os.open(str(archive_dir), dir_flags)
        try:
            st = os.fstat(dir_fd)
            if not stat.S_ISDIR(st.st_mode):
                raise SessionOpsError("DEPENDENCY_UNAVAILABLE", "reply_archives path is not a directory")
            os.fchmod(dir_fd, 0o700)
            tmp_name = f".{safe_id}.{uuid.uuid4().hex}.tmp"
            final_name = f"{safe_id}.txt"
            flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(tmp_name, flags, 0o600, dir_fd=dir_fd)
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "wb") as fh:
                    fd = None
                    fh.write(raw)
                    fh.flush()
                    os.fsync(fh.fileno())
                try:
                    os.link(tmp_name, final_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
                    os.fsync(dir_fd)
                except FileExistsError:
                    ro_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                    efd = os.open(final_name, ro_flags, dir_fd=dir_fd)
                    try:
                        est = os.fstat(efd)
                        if not stat.S_ISREG(est.st_mode):
                            raise SessionOpsError("CONFLICT", f"existing reply archive is not a regular file: {safe_id}")
                        with os.fdopen(efd, "rb") as efh:
                            efd = None
                            existing_digest = hashlib.sha256(efh.read()).hexdigest()
                            os.fsync(efh.fileno())
                    finally:
                        if efd is not None:
                            os.close(efd)
                    if existing_digest != digest:
                        raise SessionOpsError("CONFLICT", f"immutable reply archive digest mismatch for job {safe_id}")
                    os.fsync(dir_fd)
            finally:
                if fd is not None:
                    os.close(fd)
                try:
                    os.unlink(tmp_name, dir_fd=dir_fd)
                except FileNotFoundError:
                    pass
                except OSError:
                    pass
        finally:
            os.close(dir_fd)
        return str(archive_dir / final_name), digest
