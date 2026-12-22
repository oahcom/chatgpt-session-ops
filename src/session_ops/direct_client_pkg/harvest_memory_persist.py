"""Persistence and capability verification helpers for HarvestMemoryMixin."""

from __future__ import annotations

from .common import *  # noqa: F401,F403


class HarvestMemoryPersistMixin:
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
