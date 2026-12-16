from __future__ import annotations
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
import weakref
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.exceptions import InvalidTag
from src.session_ops.authority import (
    AuthorityError,
    InvalidTransition,
    NotAuthorized,
    UnconfirmedSession,
    validate_conversation_id,
)
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping
from src.session_ops.sqlite_security import prepare_private_sqlite_path, secure_sqlite_artifacts
from src.session_ops.mcp_auth import (
    _PinnedHTTPSHandler,
    _resolve_validated_address,
)
from src.session_ops.event_consumer import (
    DEFAULT_CONSUMER_ID, RECEIPT_TABLE, consume, ensure_receipt_schema,
)

from src.session_ops.events_store.transport_types import (
    _DeliveryBarrier,
    _delivery_lock_for_database,
    _canonical_json,
    _encode_events_cursor,
    _decode_events_cursor,
    _secret_key,
    _signed_headers,
    _post_public_https,
    _KEY_CHECK_CONTEXT,
    CallbackEndpointError,
    EventStoreError,
    assert_terminal_version_monotonic,
    MAX_EVENT_BYTES,
    MAX_CALLBACK_RESPONSE_BYTES,
    DEFAULT_TTL_SECONDS,
    MAX_TTL_SECONDS,
    MAX_DELIVERY_ATTEMPTS,
    EVENT_SCHEMA_VERSION,
    DELIVERY_LEASE_SECONDS,
    SESSION_WAKEUP_PREPARED,
    SESSION_WAKEUP_SENDING,
    SESSION_WAKEUP_ACCEPTED,
    SESSION_WAKEUP_DELIVERED,
    SESSION_WAKEUP_UNCERTAIN,
    SESSION_WAKEUP_DEAD,
    SESSION_FAILURE_STATUS,
)


_DELIVERY_THREAD_LOCAL = threading.local()


class _EventsDeliveryWakeupMixin:
    def get_wakeup_hop(self, hop_id: str) -> dict[str, Any] | None:
        """Return a durable Hop snapshot without treating expired receipts as valid."""
        if type(hop_id) is not str or not hop_id:
            raise ValueError("hop_id is required")
        with self._db() as db:
            row = db.execute("SELECT * FROM so_wakeup_hops WHERE hop_id=?", (hop_id,)).fetchone()
        return dict(row) if row is not None else None

    @staticmethod
    def _research_gate_present_for_planner(gate: dict[str, Any] | None) -> bool:
        if type(gate) is not dict or gate.get("classification") not in {
            "SKIP_RESEARCH", "LIGHT_RESEARCH", "DEEP_RESEARCH"
        }:
            return False
        return not (
            gate.get("classification") == "DEEP_RESEARCH"
            and gate.get("decision_status") != "READY"
        )

    @staticmethod
    def _research_gate_ready_for_implementer(gate: dict[str, Any] | None) -> bool:
        return (
            type(gate) is dict
            and gate.get("classification") in {"SKIP_RESEARCH", "LIGHT_RESEARCH", "DEEP_RESEARCH"}
            and gate.get("decision_status") == "READY"
        )

    def _load_research_gate(self, work_item_id: str, *, conn: sqlite3.Connection | None = None) -> dict[str, Any] | None:
        """Read the authoritative persisted research gate from the WorkItem DB."""
        from src.session_ops.authority import SecureWorkItemStore
        try:
            authority = SecureWorkItemStore(Path(self.database))
            if conn is not None:
                return authority.get_research_gate_for_current_scope_on_connection(conn, work_item_id)
            return authority.get_research_gate_for_current_scope(work_item_id)
        except (sqlite3.OperationalError, AuthorityError, ValueError):
            # An absent gate table or invalid/unknown WorkItem record is
            # equivalent to an absent persisted gate; every protected boundary
            # rejects the Implementer handoff in that case.
            return None

    def _prior_hop_research_gate_valid(self, prior: Mapping[str, Any], now: int, *, conn: sqlite3.Connection | None = None) -> bool:
        from src.session_ops.wakeup import parse_decision_receipt
        gate = self._load_research_gate(prior["work_item_id"], conn=conn)
        if prior["target_role"] == "Implementer" and not self._research_gate_ready_for_implementer(gate):
            return False
        if prior["target_role"] == "Planner" and not self._research_gate_present_for_planner(gate):
            return False
        try:
            parse_decision_receipt(
                prior["receipt_json"], expected_wakeup_id=prior["wakeup_event_id"],
                expected_event_id=prior["event_id"], expected_work_item_id=prior["work_item_id"],
                target_role=prior["target_role"], chain_depth=prior["chain_depth"],
                now=now, expires_at=prior["receipt_expires_at"], research_gate=gate,
            )
            return True
        except (ValueError, TypeError):
            return False

    def get_wakeup_hop_receipt(self, hop_id: str) -> dict[str, Any]:
        """Load a receipt only while its persisted TTL remains valid."""
        row = self.get_wakeup_hop(hop_id)
        if row is None or row["receipt_json"] is None:
            raise ValueError("wakeup Hop has no accepted receipt")
        now = int(self.clock())
        expires = row["receipt_expires_at"]
        if type(expires) is not int or expires <= row["created_at"] or expires <= now:
            raise ValueError("wakeup receipt has expired")
        from src.session_ops.wakeup import parse_decision_receipt
        research_gate = self._load_research_gate(row["work_item_id"])
        if row["target_role"] == "Implementer" and not self._research_gate_ready_for_implementer(research_gate):
            raise ValueError("persisted research gate is missing or not READY; Implementer resume rejected")
        if row["target_role"] == "Planner" and not self._research_gate_present_for_planner(research_gate):
            raise ValueError("persisted ShouldResearch decision is missing; Planner resume rejected")
        return parse_decision_receipt(
            row["receipt_json"], expected_wakeup_id=row["wakeup_event_id"],
            expected_event_id=row["event_id"],
            expected_work_item_id=row["work_item_id"],
            target_role=row["target_role"], chain_depth=row["chain_depth"],
            now=now, expires_at=expires, research_gate=research_gate,
        )

    def reconcile_wakeup_hop(self, hop_id: str, *, runner=subprocess.run) -> dict[str, Any] | None:
        """GET-only recovery of an uncertain original session; never creates a session."""
        from src.session_ops import wakeup

        hop = self.get_wakeup_hop(hop_id)
        if hop is None:
            raise ValueError("unknown wakeup Hop")
        if hop["dispatch_state"] == "SENT" and hop["receipt_json"] is not None:
            try:
                return self.get_wakeup_hop_receipt(hop_id)
            except ValueError:
                return None
        if hop["dispatch_state"] not in ("OUTCOME_UNKNOWN", "SENT_WITH_LINK_ERROR"):
            return None
        session_id = hop["session_id"]
        if not session_id:
            return None
        try:
            validate_conversation_id(session_id)
        except (TypeError, ValueError):
            return None
        root = Path(__file__).resolve().parents[2]
        script = root / "scripts" / "chatgpt_send.py"
        command = [sys.executable, str(script), "--account", hop["account"], "--tail", session_id]
        try:
            completed = runner(command, cwd=str(root), text=True, capture_output=True,
                               timeout=90, check=False)
        except (OSError, subprocess.SubprocessError):
            return None
        if completed.returncode != 0:
            return None
        output = completed.stdout or ""
        if isinstance(output, bytes):
            output = output.decode("utf-8", "replace")
        decoder = json.JSONDecoder()
        candidate = None
        for match in re.finditer(r"\{", output):
            try:
                value, _end = decoder.raw_decode(output[match.start():])
            except (ValueError, json.JSONDecodeError):
                continue
            if isinstance(value, dict) and set(value) == wakeup.RECEIPT_FIELDS:
                candidate = value
                break
        if candidate is None:
            return None
        try:
            research_gate = self._load_research_gate(hop["work_item_id"])
            if hop["target_role"] == "Implementer" and not self._research_gate_ready_for_implementer(research_gate):
                return None
            if hop["target_role"] == "Planner" and not self._research_gate_present_for_planner(research_gate):
                return None
            receipt = wakeup.parse_decision_receipt(
                candidate, expected_wakeup_id=hop["wakeup_event_id"],
                expected_event_id=hop["event_id"], expected_work_item_id=hop["work_item_id"],
                target_role=hop["target_role"], chain_depth=hop["chain_depth"],
                now=int(self.clock()), research_gate=research_gate,
            )
        except (ValueError, TypeError):
            return None
        now = int(self.clock())
        expires_at = now + wakeup.DEFAULT_WAKEUP_RECEIPT_TTL_SECONDS
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("SELECT dispatch_state,session_id FROM so_wakeup_hops WHERE hop_id=?", (hop_id,)).fetchone()
            if current is None or current["session_id"] != session_id or current["dispatch_state"] not in ("OUTCOME_UNKNOWN", "SENT_WITH_LINK_ERROR"):
                return None
            db.execute(
                """UPDATE so_wakeup_hops SET dispatch_state='SENT', session_create_state='RECONCILED',
                   session_send_state='RECONCILED', next_role=?, expected_state=?, result_ref=?,
                   receipt_json=?, receipt_expires_at=?, updated_at=? WHERE hop_id=?""",
                (receipt["next_role"], receipt["expected_state"], receipt["result_ref"],
                 _canonical_json(receipt), expires_at, now, hop_id),
            )
            inflight = db.execute("SELECT event_id,subscription_id FROM session_wakeup_inflight WHERE wakeup_id=?", (hop["wakeup_event_id"],)).fetchone()
            if inflight is not None:
                db.execute("UPDATE session_wakeup_inflight SET state='accepted', updated_at=? WHERE wakeup_id=?", (now, hop["wakeup_event_id"]))
                db.execute("UPDATE event_deliveries SET status='delivered',last_status=200,next_attempt_at=0,lease_until=NULL,lease_token=NULL WHERE event_id=? AND subscription_id=?", (inflight["event_id"], inflight["subscription_id"]))
            db.commit()
        return dict(receipt)

    def _deliver_session_wakeup(
        self, row: Mapping[str, Any], event_data: Mapping[str, Any]
    ) -> bool:
        """Deliver one session wakeup with durable, fail-closed send reconciliation."""
        from src.session_ops import wakeup

        event_id = str(row["event_id"])
        subscription_id = str(row["subscription_id"])
        work_item_id = event_data.get("work_item_id")
        if not isinstance(work_item_id, str) or not work_item_id:
            self._finish_session_delivery(
                row, status="failed", last_status=422, error_code="WORK_ITEM_ID_MISSING"
            )
            return False

        chain_depth = event_data.get("chain_depth", 0)
        if type(chain_depth) is not int or chain_depth >= wakeup.MAX_CHAIN_DEPTH:
            self._finish_session_delivery(
                row, status="dead", last_status=422, error_code="CHAIN_DEPTH_LIMIT"
            )
            return False

        wakeup_id = str(uuid.uuid5(
            uuid.NAMESPACE_URL,
            "session-wakeup:%s:%s" % (event_id, subscription_id),
        ))
        payload = self._build_session_wakeup_payload(
            row, event_data, event_id=event_id, work_item_id=work_item_id,
            chain_depth=chain_depth, wakeup_id=wakeup_id, wakeup=wakeup,
        )
        try:
            payload = wakeup.validate_wakeup_state(payload)
        except (ValueError, TypeError):
            self._finish_session_delivery(row, status="dead", last_status=422, error_code="INVALID_WAKEUP_SCHEMA")
            return False
        now = int(self.clock())
        hop_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "so-wakeup-hop:" + wakeup_id))
        if not self._claim_session_wakeup_hop(
            row, payload, event_id=event_id, subscription_id=subscription_id,
            work_item_id=work_item_id, wakeup_id=wakeup_id, hop_id=hop_id, now=now, wakeup=wakeup,
        ):
            return False
        try:
            receipt = wakeup.send_session_wakeup(
                payload, work_item_id=work_item_id, account=row["target_account"],
                target_role=row["target_role"],
                artifact_dir=Path(self.database).parent / "session-wakeup" / wakeup_id,
                research_gate=self._load_research_gate(work_item_id),
            )
        except wakeup.TransportFailure as exc:
            return self._handle_wakeup_transport_failure(
                row, exc, hop_id=hop_id, event_id=event_id, subscription_id=subscription_id, wakeup=wakeup,
            )
        return self._record_wakeup_delivery_success(
            row, receipt, hop_id=hop_id, event_id=event_id, subscription_id=subscription_id, now=now, wakeup=wakeup,
        )

    def _build_session_wakeup_payload(
        self, row: Mapping[str, Any], event_data: Mapping[str, Any], *,
        event_id: str, work_item_id: str, chain_depth: int, wakeup_id: str, wakeup: Any,
    ) -> dict[str, Any]:
        created_at = datetime.fromtimestamp(
            row["created_at"], timezone.utc
        ).isoformat().replace("+00:00", "Z")
        work_item_context = {"work_item_id": work_item_id}
        if row["name"].startswith("chatgpt.work_item."):
            if event_data.get("status") is not None:
                work_item_context["status"] = event_data["status"]
        if event_data.get("summary") is not None:
            work_item_context["summary"] = event_data["summary"]

        def nested_event_object(name):
            value = event_data.get(name, {})
            if value is None:
                value = {}
            if type(value) is not dict:
                raise ValueError(name + " event context must be an object")
            return {key: item for key, item in value.items() if item is not None}

        execution_context = nested_event_object("execution")
        if event_data.get("job_id") is not None and "job_id" in execution_context and event_data["job_id"] != execution_context["job_id"]:
            raise ValueError("job_id correlation mismatch in wakeup event")
        if event_data.get("job_id") is not None and "job_id" not in execution_context:
            execution_context["job_id"] = event_data["job_id"]
        if row["name"].startswith("chatgpt.job."):
            if event_data.get("status") is not None:
                if event_data["status"] not in {"queued", "running", "succeeded", "failed"}:
                    raise ValueError("job event status is invalid")
                execution_context.setdefault("status", event_data["status"])
        # Optional null-valued fields are omitted, never serialized as a
        # permissive nullable value into the closed nested protocol.
        github_context = nested_event_object("github")
        memory_context = nested_event_object("memory")
        routing_context = nested_event_object("routing")
        return {
            "schema_version": wakeup.SCHEMA_VERSION,
            "wakeup_id": wakeup_id,
            "event_id": event_id,
            "causation_id": event_data.get("causation_id") or event_id,
            "event_type": row["name"],
            "source_event_type": row["name"],
            "created_at": created_at,
            "work_item": work_item_context,
            "execution": execution_context,
            "github": github_context,
            "memory": memory_context,
            "routing": {
                **routing_context,
                "target_role": row["target_role"],
                "chain_depth": chain_depth + 1,
            },
            "decision": nested_event_object("decision"),
        }

    def _is_prior_hop_reconciled(self, db: sqlite3.Connection, prior: Mapping[str, Any], now: int) -> bool:
        required_truthy = ("terminal_reason", "terminal_evidence_json", "objective_digest")
        required_non_null = ("terminal_disposition", "receipt_json", "receipt_expires_at", "expected_work_item_version")
        exact_values = (
            ("session_create_state", "RECONCILED"), ("session_send_state", "RECONCILED"),
            ("so_lease_state", "NO_STALE_WRITER"), ("scheduler_lease_state", "NO_STALE_WRITER"),
            ("work_item_version_verified", 1), ("work_item_eligible", 1),
            ("fresh_authority_available", 1), ("eligibility_hold", 0),
            ("reconciliation_state", "RECONCILED"),
        )
        if any(prior[k] is None for k in required_non_null) or any(not prior[k] for k in required_truthy):
            return False
        if any(prior[k] != expected for k, expected in exact_values):
            return False
        if not (prior["receipt_expires_at"] > prior["created_at"] and prior["receipt_expires_at"] > now):
            return False
        if (
            prior["execution_state"] not in ("COMPLETED", "SAFE_TERMINATED", "NOT_STARTED")
            or prior["publication_state"] not in ("RECONCILED", "NOT_APPLICABLE")
            or prior["ci_state"] not in ("RECONCILED", "NOT_APPLICABLE")
            or prior["github_reconciliation_state"] not in ("RECONCILED", "NOT_APPLICABLE")
        ):
            return False
        if prior["candidate_sha"] is not None and not all(prior[k] for k in (
            "candidate_tree_sha", "changed_path_digest", "evidence_bundle_id",
            "evidence_bundle_digest", "verification_receipt_id", "verification_receipt_digest",
        )):
            return False
        return self._prior_hop_research_gate_valid(prior, now, conn=db)

    def _is_wakeup_quota_blocked(self, db: sqlite3.Connection, work_item_id: str, hop_id: str) -> bool:
        total_hops = db.execute("SELECT count(*) FROM so_wakeup_hops WHERE work_item_id=?", (work_item_id,)).fetchone()[0]
        if total_hops > self.max_hops_per_work_item:
            return True
        nonprogress = {"FAILED_EXECUTION", "EVIDENCE_REJECTED", "MANUAL_REVIEW_REQUIRED", "PUBLICATION_RECONCILIATION_BLOCKED"}
        recent = db.execute(
            "SELECT terminal_disposition FROM so_wakeup_hops WHERE work_item_id=? AND terminal_disposition IS NOT NULL ORDER BY created_at DESC, hop_id DESC LIMIT ?",
            (work_item_id, self.max_consecutive_non_progress_hops),
        ).fetchall()
        if len(recent) == self.max_consecutive_non_progress_hops and all(item["terminal_disposition"] in nonprogress for item in recent):
            return True
        other_inflight = db.execute(
            """SELECT count(*) FROM so_wakeup_hops WHERE work_item_id=? AND hop_id<>?
               AND dispatch_state IN ('ACCEPTED','DISPATCHING','SENT','SENT_WITH_LINK_ERROR','OUTCOME_UNKNOWN','FAILED_FINAL')
               AND terminal_disposition IS NULL""",
            (work_item_id, hop_id),
        ).fetchone()[0]
        return other_inflight >= self.max_inflight_hops_per_work_item

    @staticmethod
    def _defer_wakeup_hop(
        db: sqlite3.Connection, row: Mapping[str, Any], *, created_new_hop: bool, hop_id: str, event_id: str, subscription_id: str, now: int,
    ) -> None:
        if created_new_hop:
            db.execute("DELETE FROM so_wakeup_hops WHERE hop_id=?", (hop_id,))
        db.execute("UPDATE event_deliveries SET status='pending', attempts=MAX(0,attempts-1), last_status=461, next_attempt_at=?, lease_until=NULL, lease_token=NULL WHERE event_id=? AND subscription_id=? AND generation=? AND lease_token=?", (now + 3600, event_id, subscription_id, row["generation"], row["lease_token"]))
        db.commit()

    def _claim_session_wakeup_hop(
        self, row: Mapping[str, Any], payload: Mapping[str, Any], *,
        event_id: str, subscription_id: str, work_item_id: str, wakeup_id: str, hop_id: str, now: int, wakeup: Any,
    ) -> bool:
        delivery_id = event_id + ":" + subscription_id
        execution = payload.get("execution") or {}
        source_job_id = execution.get("job_id") if isinstance(execution, Mapping) else None
        source_execution_attempt_id = execution.get("execution_attempt_id") if isinstance(execution, Mapping) else None
        if source_job_id is not None and (type(source_job_id) is not str or not source_job_id.strip()):
            raise ValueError("job_id correlation must be a non-empty string")
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """INSERT INTO session_wakeup_inflight
                   (event_id, subscription_id, wakeup_id, state, created_at, updated_at)
                   VALUES (?, ?, ?, 'prepared', ?, ?)
                   ON CONFLICT(event_id, subscription_id) DO NOTHING""",
                (event_id, subscription_id, wakeup_id, now, now),
            )
            inflight = db.execute(
                """SELECT wakeup_id, state FROM session_wakeup_inflight
                   WHERE event_id=? AND subscription_id=?""",
                (event_id, subscription_id),
            ).fetchone()
            if inflight is None or inflight["wakeup_id"] != wakeup_id:
                raise RuntimeError("session wakeup intent identity mismatch")
            hop_insert = db.execute(
                """INSERT INTO so_wakeup_hops
                   (hop_id, wakeup_event_id, event_id, causation_id, idempotency_key,
                    work_item_id, delivery_id, target_role, chain_depth, execution_attempt_id, job_id, account,
                    dispatch_state, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'ACCEPTED', ?, ?)
                   ON CONFLICT(wakeup_event_id) DO NOTHING""",
                (hop_id, wakeup_id, event_id, payload["causation_id"],
                 wakeup.idempotency_key("session", wakeup_id, work_item_id, row["name"]),
                 work_item_id, delivery_id, row["target_role"], payload["routing"]["chain_depth"],
                 source_execution_attempt_id, source_job_id, row["target_account"], now, now),
            )
            created_new_hop = hop_insert.rowcount == 1
            hop = db.execute(
                "SELECT * FROM so_wakeup_hops WHERE wakeup_event_id=?", (wakeup_id,)
            ).fetchone()
            if hop is None or hop["hop_id"] != hop_id or hop["work_item_id"] != work_item_id:
                raise RuntimeError("durable Hop identity mismatch")
            prior = db.execute(
                "SELECT * FROM so_wakeup_hops WHERE work_item_id=? AND hop_id<>? ORDER BY created_at DESC, hop_id DESC LIMIT 1",
                (work_item_id, hop_id),
            ).fetchone()
            if prior is not None and not self._is_prior_hop_reconciled(db, prior, now):
                self._defer_wakeup_hop(db, row, created_new_hop=created_new_hop, hop_id=hop_id, event_id=event_id, subscription_id=subscription_id, now=now)
                return False
            if hop["dispatch_state"] in ("OUTCOME_UNKNOWN", "SENT", "SENT_WITH_LINK_ERROR", "FAILED_FINAL"):
                return False
            if hop["dispatch_state"] == "DISPATCHING":
                db.execute("UPDATE so_wakeup_hops SET dispatch_state='OUTCOME_UNKNOWN', updated_at=? WHERE hop_id=?", (now, hop_id))
                db.execute("UPDATE session_wakeup_inflight SET state='uncertain', updated_at=? WHERE wakeup_id=?", (now, wakeup_id))
                return False
            if int(hop["attempt_count"]) >= wakeup.MAX_ATTEMPTS:
                db.execute("UPDATE so_wakeup_hops SET dispatch_state='FAILED_FINAL', updated_at=? WHERE hop_id=?", (now, hop_id))
                return False
            if self._is_wakeup_quota_blocked(db, work_item_id, hop_id):
                self._defer_wakeup_hop(db, row, created_new_hop=created_new_hop, hop_id=hop_id, event_id=event_id, subscription_id=subscription_id, now=now)
                return False
            db.execute(
                "UPDATE so_wakeup_hops SET dispatch_state='DISPATCHING', attempt_count=attempt_count+1, updated_at=? WHERE hop_id=?",
                (now, hop_id),
            )
            db.execute(
                """UPDATE session_wakeup_inflight SET state='sending', updated_at=?
                   WHERE event_id=? AND subscription_id=? AND state='prepared'""",
                (now, event_id, subscription_id),
            )
            db.commit()
        return True

    @staticmethod
    def _classify_wakeup_transport_failure(exc: Any, wakeup: Any) -> tuple[str, int]:
        code = exc.code
        if code in (wakeup.FAIL_AUTH_INVALID, wakeup.FAIL_ARCHIVE_MISSING):
            return ("dead" if not exc.retryable else "pending"), 401
        if code == wakeup.FAIL_CONTENT_TOO_LARGE:
            return "dead", 413
        if (code == wakeup.FAIL_NOT_SENT and exc.retryable) or (
            exc.delivery_status == "CONFIRMED_NOT_SENT" and exc.retryable
        ):
            # A retry is permitted only after positive non-delivery evidence.
            return "pending", 599
        if code in (
            wakeup.FAIL_TIMEOUT, wakeup.FAIL_IN_FLIGHT,
            wakeup.FAIL_TRUNCATED, wakeup.FAIL_OUTCOME_UNKNOWN,
        ):
            return "uncertain", 599
        if code == wakeup.FAIL_SENT_LINK_ERROR:
            # The remote message exists; missing local correlation/reply
            # evidence must never create another session.
            return "dead", 502
        if not exc.retryable:
            return "dead", 422
        # Unknown failure classes are ambiguous by default. Do not
        # convert them into permission for a second --new POST.
        return "uncertain", 599

    def _record_wakeup_rate_limit_failure(
        self, row: Mapping[str, Any], *, code: str, failure_time: int, hop_id: str, event_id: str, subscription_id: str,
    ) -> None:
        # Explicit rate-limit rejection proves no POST acceptance.
        exhausted = int(row["attempts"]) >= MAX_DELIVERY_ATTEMPTS
        with self._db() as db:
            db.execute(
                "UPDATE so_wakeup_hops SET dispatch_state=?, updated_at=? WHERE hop_id=?",
                ("FAILED_FINAL" if exhausted else "CONFIRMED_NOT_SENT", failure_time, hop_id),
            )
            db.execute(
                "UPDATE session_wakeup_inflight SET state='prepared', last_error=?, updated_at=? WHERE event_id=? AND subscription_id=?",
                (code, failure_time, event_id, subscription_id),
            )
            db.execute(
                "UPDATE event_deliveries SET status=?, last_status=429, next_attempt_at=?, lease_until=NULL, lease_token=NULL "
                "WHERE event_id=? AND subscription_id=? AND generation=? AND status='sending' AND lease_token=?",
                ("failed" if exhausted else "pending", 0 if exhausted else failure_time + 3600,
                 event_id, subscription_id, row["generation"], row["lease_token"]),
            )

    def _handle_wakeup_transport_failure(
        self, row: Mapping[str, Any], exc: Any, *, hop_id: str, event_id: str, subscription_id: str, wakeup: Any,
    ) -> bool:
        code = exc.code
        failure_time = int(self.clock())
        if code == wakeup.FAIL_RATE_LIMIT:
            self._record_wakeup_rate_limit_failure(row, code=code, failure_time=failure_time, hop_id=hop_id, event_id=event_id, subscription_id=subscription_id)
            return False
        state, status_code = self._classify_wakeup_transport_failure(exc, wakeup)
        attempts = int(row["attempts"])
        exhausted = attempts >= MAX_DELIVERY_ATTEMPTS
        hop_state = (
            "OUTCOME_UNKNOWN" if state == "uncertain" else
            "SENT_WITH_LINK_ERROR" if exc.delivery_status == "SENT_WITH_LINK_ERROR" or code == wakeup.FAIL_SENT_LINK_ERROR else
            "FAILED_FINAL" if exhausted and state == "pending" else
            "CONFIRMED_NOT_SENT" if state == "pending" else "FAILED_FINAL"
        )
        delivery_state = (
            "dead" if state == "dead" else
            "failed" if state == "uncertain" or (exhausted and state == "pending") else
            "pending"
        )
        backoff = wakeup.RETRY_BACKOFF_SECONDS[min(max(attempts - 1, 0), len(wakeup.RETRY_BACKOFF_SECONDS) - 1)]
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "UPDATE so_wakeup_hops SET dispatch_state=?, session_id=COALESCE(?, session_id), updated_at=? WHERE hop_id=?",
                (hop_state, getattr(exc, "session_id", None), failure_time, hop_id),
            )
            db.execute(
                "UPDATE session_wakeup_inflight SET state=?, last_error=?, updated_at=? WHERE event_id=? AND subscription_id=?",
                (state if state in ("dead", "uncertain") else "prepared", code, failure_time, event_id, subscription_id),
            )
            db.execute(
                "UPDATE event_deliveries SET status=?, last_status=?, next_attempt_at=?, lease_until=?, lease_token=? "
                "WHERE event_id=? AND subscription_id=? AND generation=? AND status='sending' AND lease_token=?",
                (
                    delivery_state, status_code, failure_time + backoff if delivery_state == "pending" else 0,
                    row["lease_until"] if delivery_state == "sending" else None,
                    row["lease_token"] if delivery_state == "sending" else None,
                    event_id, subscription_id, row["generation"], row["lease_token"],
                ),
            )
        return False

    def _record_wakeup_delivery_success(
        self, row: Mapping[str, Any], receipt: Any, *, hop_id: str, event_id: str, subscription_id: str, now: int, wakeup: Any,
    ) -> bool:
        accepted_at = int(self.clock())
        receipt_json = _canonical_json(dict(receipt))
        receipt_expires_at = accepted_at + wakeup.DEFAULT_WAKEUP_RECEIPT_TTL_SECONDS
        if receipt_expires_at <= now:
            raise RuntimeError("wakeup receipt expiry must follow Hop creation")
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """UPDATE so_wakeup_hops SET dispatch_state='SENT', session_id=?,
                   session_create_state='RECONCILED', session_send_state='RECONCILED',
                   next_role=?, expected_state=?, result_ref=?, receipt_json=?,
                   receipt_expires_at=?, updated_at=? WHERE hop_id=?""",
                (getattr(receipt, "session_id", None), receipt.get("next_role"),
                 receipt.get("expected_state"), receipt.get("result_ref"),
                 receipt_json, receipt_expires_at, accepted_at, hop_id),
            )
            db.execute(
                """UPDATE session_wakeup_inflight SET state='accepted', updated_at=?
                   WHERE event_id=? AND subscription_id=?""",
                (accepted_at, event_id, subscription_id),
            )
            updated = db.execute(
                """UPDATE event_deliveries
                   SET status='delivered', last_status=200, next_attempt_at=0,
                       lease_until=NULL, lease_token=NULL
                   WHERE event_id=? AND subscription_id=? AND generation=?
                     AND status='sending' AND lease_token=?""",
                (event_id, subscription_id, row["generation"], row["lease_token"]),
            )
        return updated.rowcount == 1

    def _finish_session_delivery(
        self, row: Mapping[str, Any], *, status: str,
        last_status: int, error_code: str,
    ) -> None:
        with self._db() as db:
            db.execute(
                """UPDATE event_deliveries
                   SET status=?, last_status=?, next_attempt_at=0,
                       lease_until=NULL, lease_token=NULL
                   WHERE event_id=? AND subscription_id=? AND generation=?
                     AND status='sending' AND lease_token=?""",
                (status, last_status, row["event_id"], row["subscription_id"],
                 row["generation"], row["lease_token"]),
            )
            db.execute(
                """UPDATE session_wakeup_inflight
                   SET state='dead', last_error=?, updated_at=?
                   WHERE event_id=? AND subscription_id=?""",
                (error_code, int(self.clock()), row["event_id"], row["subscription_id"]),
            )

    def last_delivery_claimed_count(self) -> int | None:
        """Consume and return the claimed-row count from this thread's last delivery call."""
        claimed_map = getattr(_DELIVERY_THREAD_LOCAL, "claimed_by_store", None)
        if not isinstance(claimed_map, dict):
            return None
        return claimed_map.pop(id(self), None)

    @staticmethod
    def _is_sqlite_busy_error(exc: BaseException) -> bool:
        if not isinstance(exc, sqlite3.OperationalError):
            return False
        msg = str(exc).lower()
        return "locked" in msg or "busy" in msg

    def _run_with_sqlite_busy_retry(
        self,
        operation: Callable[[], Any],
        *,
        max_attempts: int = 3,
        base_backoff_seconds: float = 0.05,
    ) -> Any:
        for attempt in range(1, max_attempts + 1):
            try:
                return operation()
            except sqlite3.OperationalError as exc:
                if not self._is_sqlite_busy_error(exc) or attempt >= max_attempts:
                    raise
                time.sleep(base_backoff_seconds * attempt)
        raise RuntimeError("unreachable")

    def _deliver_pending_locked(self, *, limit: int = 100, authorize: Any = None) -> int:
        """Deliver bounded work with generation-fenced leases."""
        claimed_map = getattr(_DELIVERY_THREAD_LOCAL, "claimed_by_store", None)
        if not isinstance(claimed_map, dict):
            claimed_map = {}
            _DELIVERY_THREAD_LOCAL.claimed_by_store = claimed_map
        claimed_map.pop(id(self), None)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 128:
            raise ValueError("limit must be in 1..128")
        # Bound the sequential batch to the 30s lease / 10s callback budget.
        now = int(self.clock())
        claim_lock = getattr(self, "_claim_lock", None) or nullcontext()

        def _claim_batch() -> list[dict[str, Any]]:
            batch: list[dict[str, Any]] = []
            with self._db() as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    """UPDATE event_deliveries
                       SET status=CASE WHEN attempts>=? THEN 'failed' ELSE 'pending' END,
                           last_status=CASE WHEN attempts>=? THEN 599 ELSE last_status END,
                           next_attempt_at=0, lease_until=NULL, lease_token=NULL
                       WHERE status='sending' AND lease_until<=?""",
                    (MAX_DELIVERY_ATTEMPTS, MAX_DELIVERY_ATTEMPTS, now),
                )
                db.execute(
                    """UPDATE event_deliveries
                       SET status='failed', last_status=599,
                           next_attempt_at=0, lease_until=NULL, lease_token=NULL
                       WHERE status='pending' AND attempts>=?""",
                    (MAX_DELIVERY_ATTEMPTS,),
                )
                db.execute(
                    """UPDATE event_deliveries SET status='failed', last_status=410,
                           next_attempt_at=0, lease_until=NULL, lease_token=NULL
                       WHERE status='pending' AND EXISTS (
                           SELECT 1 FROM event_subscriptions s WHERE s.id=event_deliveries.subscription_id
                             AND (s.active=0 OR s.generation!=event_deliveries.generation
                                  OR (s.expires_at IS NOT NULL AND s.expires_at<=?)))""",
                    (now,),
                )
                # Expired webhook leases may be retried. Session deliveries are
                # recovered only while their durable intent is still "prepared".
                # A possibly submitted session send is deliberately never replayed.
                db.execute(
                    """UPDATE event_deliveries
                       SET status=CASE WHEN attempts>=? THEN 'failed' ELSE 'pending' END,
                           last_status=CASE WHEN attempts>=? THEN 599 ELSE last_status END,
                           next_attempt_at=0, lease_until=NULL, lease_token=NULL
                       WHERE status='sending' AND lease_until<=?
                         AND NOT EXISTS (
                             SELECT 1 FROM session_wakeup_inflight i
                             WHERE i.event_id=event_deliveries.event_id
                               AND i.subscription_id=event_deliveries.subscription_id
                               AND i.state IN ('sending','accepted','uncertain')
                         )""",
                    (MAX_DELIVERY_ATTEMPTS, MAX_DELIVERY_ATTEMPTS, now),
                )
                rows = db.execute(
                    """WITH candidates AS (
                         SELECT d.event_id, d.subscription_id, d.attempts, d.generation,
                                s.callback_url, s.secret_enc, s.secret_prev_enc, s.secret_prev_until,
                                s.target_kind, s.target_account, s.target_role,
                                e.name, e.data_json, e.created_at, e.tenant_id, e.principal_id,
                                e.rowid AS outbox_rowid,
                                ROW_NUMBER() OVER (PARTITION BY d.subscription_id ORDER BY e.rowid) AS subscriber_rank,
                                (SELECT COUNT(*) FROM event_deliveries inflight
                                 WHERE inflight.subscription_id=d.subscription_id
                                   AND inflight.status='sending') AS in_flight
                         FROM event_deliveries d JOIN event_subscriptions s ON s.id=d.subscription_id
                         JOIN event_outbox e ON e.event_id=d.event_id
                         WHERE d.status='pending' AND d.next_attempt_at<=? AND s.active=1
                           AND d.generation=s.generation AND d.attempts<?
                           AND (s.expires_at IS NULL OR s.expires_at>?)
                           AND NOT EXISTS (
                               SELECT 1 FROM session_wakeup_inflight i
                               WHERE i.event_id=d.event_id
                                 AND i.subscription_id=d.subscription_id
                                 AND i.state IN ('sending','accepted','uncertain')
                           )
                           AND NOT EXISTS (
                               SELECT 1 FROM event_deliveries earlier
                               JOIN event_outbox earlier_event ON earlier_event.event_id=earlier.event_id
                               WHERE earlier.subscription_id=d.subscription_id
                                 AND earlier.status IN ('pending','sending')
                                 AND earlier_event.rowid<e.rowid
                                 AND COALESCE(json_extract(earlier_event.data_json,'$.job_id'),
                                              json_extract(earlier_event.data_json,'$.work_item_id'),
                                              earlier.event_id)
                                     = COALESCE(json_extract(e.data_json,'$.job_id'),
                                                json_extract(e.data_json,'$.work_item_id'),d.event_id)
                           )
                       )
                       SELECT * FROM candidates WHERE subscriber_rank <= 2-in_flight
                       ORDER BY outbox_rowid, subscription_id LIMIT ?""",
                    (now, MAX_DELIVERY_ATTEMPTS, now, limit),
                ).fetchall()
                for row in rows:
                    token = uuid.uuid4().hex
                    attempts = int(row["attempts"]) + 1
                    cur = db.execute(
                        """UPDATE event_deliveries SET status='sending', attempts=?, lease_until=?, lease_token=?
                           WHERE event_id=? AND subscription_id=? AND generation=? AND status='pending'""",
                        (attempts, now + DELIVERY_LEASE_SECONDS, token, row["event_id"], row["subscription_id"], row["generation"]),
                    )
                    if cur.rowcount == 1:
                        item = dict(row)
                        item["attempts"] = attempts
                        item["lease_token"] = token
                        batch.append(item)
            return batch

        with claim_lock:
            claimed = self._run_with_sqlite_busy_retry(_claim_batch)

        claimed_map[id(self)] = len(claimed)
        delivered = 0
        for row in claimed:
            event_data = json.loads(row["data_json"])
            if row["target_kind"] == "session":
                if self._deliver_session_wakeup(row, event_data):
                    delivered += 1
                continue

            status = 599
            # The ChatGPT-provided callback URL routes this event to the
            # subscribed Work chat. Payload fields are data, never routing.
            event = {
                "eventId": row["event_id"], "name": row["name"],
                "timestamp": datetime.fromtimestamp(row["created_at"], timezone.utc).isoformat().replace("+00:00", "Z"),
                "data": event_data, "cursor": None,
            }
            body = _canonical_json(event).encode("utf-8")
            if len(body) > MAX_EVENT_BYTES:
                status = 413
            else:
                try:
                    if authorize is not None and authorize(
                        tenant_id=row["tenant_id"], principal_id=row["principal_id"],
                        event_name=row["name"],
                        job_id=event["data"].get("job_id"),
                        work_item_id=event["data"].get("work_item_id"),
                        event_data=event["data"],
                    ) is not True:
                        raise PermissionError("event resource is no longer accessible")
                    current_time = int(self.clock())
                    with self._db() as db:
                        # Validate and renew in one conditional write. A
                        # SELECT followed by UPDATE leaves a race where a
                        # second worker can reclaim the expired lease between
                        # those statements while this worker still proceeds
                        # to external callback I/O using its stale snapshot.
                        renewed = db.execute(
                            """UPDATE event_deliveries SET lease_until=?
                               WHERE event_id=? AND subscription_id=? AND generation=?
                                 AND status='sending' AND lease_token=? AND lease_until>?
                                 AND EXISTS (
                                     SELECT 1 FROM event_subscriptions s
                                      WHERE s.id=event_deliveries.subscription_id
                                        AND s.active=1 AND s.generation=event_deliveries.generation
                                        AND (s.expires_at IS NULL OR s.expires_at>?)
                                 )""",
                            (current_time + DELIVERY_LEASE_SECONDS, row["event_id"],
                             row["subscription_id"], row["generation"], row["lease_token"],
                             current_time, current_time),
                        )
                        valid = renewed.rowcount == 1
                    if not valid:
                        # If this exact lease is still ours but the subscription
                        # expired during authorization, terminalize it. A lease
                        # stolen or invalidated by another lifecycle is untouched.
                        with self._db() as db:
                            db.execute(
                                """UPDATE event_deliveries SET status='failed', last_status=410,
                                          lease_until=NULL, lease_token=NULL
                                   WHERE event_id=? AND subscription_id=? AND generation=?
                                     AND status='sending' AND lease_token=?
                                     AND EXISTS (SELECT 1 FROM event_subscriptions s
                                                 WHERE s.id=? AND s.active=1
                                                   AND s.generation=? AND s.expires_at<=?)""",
                                (row["event_id"], row["subscription_id"], row["generation"],
                                 row["lease_token"], row["subscription_id"], row["generation"], current_time),
                            )
                        continue
                    try:
                        secret = self._decrypt_secret(row["subscription_id"], row["secret_enc"])
                        previous = None
                        if row["secret_prev_enc"] is not None and row["secret_prev_until"] is not None and row["secret_prev_until"] > current_time:
                            previous = self._decrypt_secret(row["subscription_id"], row["secret_prev_enc"])
                    except (InvalidTag, ValueError, UnicodeDecodeError):
                        self._increment_metric("secret_decryption_failures")
                        raise
                    headers = _signed_headers(row["subscription_id"], secret, row["event_id"], body, previous_secret=previous)
                    status, _ = self._post_with_metrics(row["callback_url"], body, headers)
                except PermissionError:
                    status = 403
                except Exception:
                    status = 599

            retryable = status not in (403, 410, 413) and (status == 599 or status in (408, 429) or status >= 500)
            attempts = int(row["attempts"])
            state = "delivered" if 200 <= status < 300 else (
                "pending" if retryable and attempts < MAX_DELIVERY_ATTEMPTS else "failed"
            )
            failure_time = int(self.clock())
            next_attempt = failure_time + min(3600, 2 ** attempts) if state == "pending" else 0
            def _finalize_delivery() -> None:
                with self._db() as db:
                    updated = db.execute(
                        """UPDATE event_deliveries SET status=?, next_attempt_at=?, last_status=?,
                                  lease_until=NULL, lease_token=NULL
                           WHERE event_id=? AND subscription_id=? AND generation=?
                             AND status='sending' AND lease_token=?""",
                        (state, next_attempt, status, row["event_id"], row["subscription_id"], row["generation"], row["lease_token"]),
                    )
                    if status == 410 and updated.rowcount == 1:
                        invalidated = db.execute(
                            """UPDATE event_subscriptions SET active=0, generation=generation+1
                               WHERE id=? AND active=1 AND generation=?""",
                            (row["subscription_id"], row["generation"]),
                        )
                        if invalidated.rowcount == 1:
                            db.execute(
                                """UPDATE event_deliveries SET status='failed', next_attempt_at=0, last_status=410,
                                          lease_until=NULL, lease_token=NULL
                                   WHERE subscription_id=? AND generation=? AND status IN ('pending','sending')""",
                                (row["subscription_id"], row["generation"]),
                            )

            self._run_with_sqlite_busy_retry(_finalize_delivery)
            if state == "delivered":
                delivered += 1
        return delivered
