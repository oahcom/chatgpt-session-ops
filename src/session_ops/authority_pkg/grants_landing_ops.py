"""Extracted GrantsLandingOpsMixin implementation."""

from __future__ import annotations

from .models_authz import *


class GrantsLandingOpsMixin:
    def grant(
        self,
        principal: Principal,
        work_item_id: str,
        target_principal_id: str,
        scope: Scope,
        request_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        validate_work_item_id(work_item_id)
        _validate_scope(scope)
        arguments = {
            "work_item_id": work_item_id,
            "target_principal_id": target_principal_id,
            "scope": scope,
        }
        operation_id = idempotency_key if idempotency_key is not None else request_id
        try:
            self._resolve_grant_target(principal, target_principal_id)
        except (InvalidPrincipal, PrincipalDirectoryUnavailable):
            # Replay a committed grant even if the principal directory is now
            # unavailable or the target was subsequently disabled.
            if operation_id is not None:
                replay_conn = self._connect()
                try:
                    replay_conn.execute("BEGIN IMMEDIATE")
                    self._require_owner(replay_conn, principal, work_item_id)
                    replay = self._operation_begin(
                        replay_conn, principal, "work_item.grant", operation_id, arguments
                    )
                    if replay is not _NO_OPERATION_RECEIPT:
                        replay_conn.execute("COMMIT")
                        return replay
                    replay_conn.execute("ROLLBACK")
                except BaseException:
                    if replay_conn.in_transaction:
                        replay_conn.execute("ROLLBACK")
                    raise
                finally:
                    replay_conn.close()
            raise
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._require_owner(conn, principal, work_item_id)
            replay = self._operation_begin(
                conn, principal, "work_item.grant", operation_id, arguments
            )
            if replay is not _NO_OPERATION_RECEIPT:
                conn.execute("COMMIT")
                return replay
            conn.execute(
                "INSERT INTO work_item_grants"
                "(work_item_id, principal_id, scope, granted_at) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(work_item_id, principal_id, scope) DO NOTHING",
                (work_item_id, target_principal_id, scope, _utc_now()),
            )
            self._audit(
                conn, principal, "work_item.grant", work_item_id=work_item_id,
                target_principal_id=target_principal_id, scope=scope,
                request_id=request_id,
            )
            result = {
                "work_item_id": work_item_id,
                "target_principal_id": target_principal_id,
                "scope": scope,
                "granted": True,
            }
            self._operation_complete(
                conn, principal, "work_item.grant", operation_id, result
            )
            conn.execute("COMMIT")
            return result
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


    def revoke(
        self,
        principal: Principal,
        work_item_id: str,
        target_principal_id: str,
        scope: Scope,
        request_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        validate_work_item_id(work_item_id)
        _validate_scope(scope)
        _validate_principal_id(target_principal_id, "target_principal_id")
        arguments = {
            "work_item_id": work_item_id,
            "target_principal_id": target_principal_id,
            "scope": scope,
        }
        operation_id = idempotency_key if idempotency_key is not None else request_id
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._require_owner(conn, principal, work_item_id)
            replay = self._operation_begin(
                conn, principal, "work_item.revoke", operation_id, arguments
            )
            if replay is not _NO_OPERATION_RECEIPT:
                conn.execute("COMMIT")
                return replay
            conn.execute(
                "DELETE FROM work_item_grants "
                "WHERE work_item_id = ? AND principal_id = ? AND scope = ?",
                (work_item_id, target_principal_id, scope),
            )
            self._audit(
                conn, principal, "work_item.revoke", work_item_id=work_item_id,
                target_principal_id=target_principal_id, scope=scope,
                request_id=request_id,
            )
            result = {
                "work_item_id": work_item_id,
                "target_principal_id": target_principal_id,
                "scope": scope,
                "revoked": True,
            }
            self._operation_complete(
                conn, principal, "work_item.revoke", operation_id, result
            )
            conn.execute("COMMIT")
            return result
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


    def finalize_work_item_submit(self, principal: Principal, job_id: str, attempt_id: str, *, pre_commit_guard=None) -> Dict[str, Any]:
        """Atomically finalize a send against its existing WorkItem SessionLink.

        session.send Attempts never create or replace SessionLinks; provisioning
        is the sole path allowed to create a link.
        """
        if not isinstance(job_id, str) or not job_id.startswith("cgj_"):
            raise AuthorityError("invalid WorkItem submit Job id")
        if not isinstance(attempt_id, str) or not re.fullmatch(
            r"att_[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}",
            attempt_id,
        ):
            raise AuthorityError("invalid WorkItem submit Attempt id")

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if pre_commit_guard is not None and not pre_commit_guard():
                raise InvalidTransition("stale reconciliation fencing token before WorkItem finalization")
            row = conn.execute(
                "SELECT j.*,a.attempt_id,a.work_item_id,a.tenant_id AS attempt_tenant_id,"
                "a.principal_id AS attempt_principal_id,a.account AS attempt_account,"
                "a.conversation_id AS attempt_conversation_id,a.operation AS attempt_operation,"
                "a.request_digest AS attempt_request_digest,"
                "r.state AS receipt_state,r.evidence_json,r.evidence_sha256,r.archive_path,"
                "r.archive_sha256,r.archive_size,r.work_item_id AS receipt_work_item_id,"
                "r.tenant_id AS receipt_tenant_id,r.principal_id AS receipt_principal_id,"
                "r.account AS receipt_account,r.conversation_id AS receipt_conversation_id,"
                "r.session_link_id AS receipt_session_link_id "
                "FROM chatgpt_jobs j "
                "JOIN chatgpt_work_item_attempts a ON a.job_id=j.job_id "
                "JOIN chatgpt_work_item_submit_receipts r ON r.job_id=j.job_id AND r.attempt_id=a.attempt_id "
                "WHERE j.job_id=? AND a.attempt_id=?",
                (job_id, attempt_id),
            ).fetchone()
            self._verify_submit_row_identity(principal, row)
            if row["receipt_state"] in ("FINALIZED", "REJECTED"):
                return self._finalize_terminal_submit_receipt(conn, row, job_id)
            evidence = self._verify_submit_evidence_and_authority(
                conn, principal, row, attempt_id
            )

            now = _utc_now()
            bound_link = conn.execute(
                "SELECT link_id,session_id,work_item_id FROM session_links WHERE link_id=?",
                (row["receipt_session_link_id"],),
            ).fetchone()
            if (
                bound_link is None
                or bound_link["session_id"] != row["attempt_conversation_id"]
                or bound_link["work_item_id"] != row["work_item_id"]
            ):
                return self._reject_missing_submit_link(
                    conn, principal, row, job_id, attempt_id, now, pre_commit_guard
                )
            link_id = self._consume_submit_landing_event(conn, row, attempt_id, now)
            result = {
                "job_id": job_id,
                "attempt_id": attempt_id,
                "work_item_id": row["work_item_id"],
                "conversation_id": row["attempt_conversation_id"],
                "account": row["attempt_account"],
                "link_id": link_id,
                "evidence_sha256": row["evidence_sha256"],
                "archive_sha256": row["archive_sha256"],
                "reply_sha256": evidence["reply_sha256"],
                "reply_chars": evidence["reply_chars"],
                "reply_state": "captured",
                "receipt_durable": True,
            }
            self._audit(
                conn, principal, "work_item.submit", work_item_id=row["work_item_id"],
                session_id=row["attempt_conversation_id"], link_id=link_id, request_id=job_id,
            )
            receipt_changed = conn.execute(
                "UPDATE chatgpt_work_item_submit_receipts SET state='FINALIZED',finalized_at=? "
                "WHERE job_id=? AND attempt_id=? AND state='EVIDENCE_DURABLE'",
                (now, job_id, attempt_id),
            ).rowcount
            job_changed = conn.execute(
                "UPDATE chatgpt_jobs SET status='succeeded',conversation_id=?,resolved_account=?,"
                "result_json=?,error_json=NULL,outcome_unknown=0,completed_at=? "
                "WHERE job_id=? AND tenant_id=? AND principal_id=? AND status IN ('running','failed')",
                (row["attempt_conversation_id"], row["attempt_account"],
                 json.dumps(result, ensure_ascii=False, sort_keys=True), now,
                 job_id, principal.tenant_id, principal.principal_id),
            ).rowcount
            if receipt_changed != 1 or job_changed != 1:
                raise AuthorityError("WorkItem submit finalization lost its state transition")
            if pre_commit_guard is not None and not pre_commit_guard():
                raise InvalidTransition("stale reconciliation fencing token before WorkItem commit")
            conn.execute("COMMIT")
            return result
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


    def _record_trusted_landing(
        self,
        session_id: str,
        match: str,
        evidence_complete: bool,
        work_item_id: str,
        attempt_id: str,
        *,
        tenant_id: Optional[str] = None,
        principal_id: Optional[str] = None,
        assignment_id: Optional[str] = None,
        assignment_generation: Optional[int] = None,
    ) -> str:
        """Record immutable landing evidence for a WorkItem send attempt."""
        v2_values = (
            tenant_id,
            principal_id,
            assignment_id,
            assignment_generation,
        )
        is_v2 = self._validate_trusted_landing_args(
            session_id, match, evidence_complete, work_item_id, attempt_id, v2_values
        )
        v2_cols = v2_values if is_v2 else (None, None, None, None)

        proposed_event_id = "le_" + str(uuid.uuid4())
        created_at = _utc_now()

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")

            if is_v2:
                assignment = conn.execute(
                    """
                    SELECT assignment_id, session_id
                    FROM session_assignments
                    WHERE assignment_id = ?
                      AND work_item_id = ?
                      AND tenant_id = ?
                      AND assignee_principal_id = ?
                      AND generation = ?
                      AND status = 'active'
                    """,
                    (
                        assignment_id,
                        work_item_id,
                        tenant_id,
                        principal_id,
                        assignment_generation,
                    ),
                ).fetchone()
                if assignment is None:
                    raise QuarantineNotCleared(
                        "active Assignment does not match this landing receipt"
                    )
                if (
                    assignment["session_id"] is not None
                    and assignment["session_id"] != session_id
                ):
                    raise QuarantineNotCleared(
                        "Assignment is already bound to a different Session"
                    )

            conn.execute(
                """
                INSERT INTO authority_landing_events (
                    event_id,
                    session_id,
                    match,
                    evidence_complete,
                    created_at,
                    consumed_at,
                    work_item_id,
                    attempt_id,
                    link_id,
                    rejected_at,
                    rejection_reason,
                    tenant_id,
                    principal_id,
                    assignment_id,
                    assignment_generation
                )
                VALUES (?, ?, ?, ?, ?, NULL, ?, ?, NULL, NULL, NULL,
                        ?, ?, ?, ?)
                ON CONFLICT DO NOTHING
                """,
                (
                    proposed_event_id,
                    session_id,
                    match,
                    int(evidence_complete),
                    created_at,
                    work_item_id,
                    attempt_id,
                    *v2_cols,
                ),
            )

            receipt = conn.execute(
                """
                SELECT
                    event_id,
                    session_id,
                    work_item_id,
                    attempt_id,
                    match,
                    evidence_complete,
                    tenant_id,
                    principal_id,
                    assignment_id,
                    assignment_generation
                FROM authority_landing_events
                WHERE work_item_id = ? AND attempt_id = ?
                """,
                (work_item_id, attempt_id),
            ).fetchone()
            if receipt is None:
                raise AuthorityError(
                    "landing receipt insert conflicted without an Attempt receipt"
                )

            self._verify_landing_receipt_match(
                receipt,
                session_id=session_id,
                match=match,
                evidence_complete=evidence_complete,
                v2_cols=v2_cols,
            )

            event_id = receipt["event_id"]
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

        return event_id

    @staticmethod
    def _verify_submit_row_identity(principal: Principal, row: Any) -> None:
        if row is None:
            raise NotAuthorized()
        if row["tenant_id"] != principal.tenant_id or row["principal_id"] != principal.principal_id:
            raise NotAuthorized()
        identity = (
            row["operation"] == "work_item.submit.v1"
            and row["attempt_operation"] == "work_item.submit.v1"
            and row["tenant_id"] == row["attempt_tenant_id"] == row["receipt_tenant_id"]
            and row["principal_id"] == row["attempt_principal_id"] == row["receipt_principal_id"]
            and row["work_item_id"] == row["receipt_work_item_id"]
            and row["attempt_account"] == row["receipt_account"]
            and row["conversation_id"] == row["attempt_conversation_id"] == row["receipt_conversation_id"]
            and row["requested_account"] == row["attempt_account"]
            and row["payload_hash"] == row["attempt_request_digest"]
            and bool(row["receipt_session_link_id"])
        )
        if not identity:
            raise AuthorityError("WorkItem submit Job/Attempt/receipt identity mismatch")

    @staticmethod
    def _finalize_terminal_submit_receipt(conn: Any, row: Any, job_id: str) -> Dict[str, Any]:
        encoded = row["evidence_json"]
        if not isinstance(encoded, str) or hashlib.sha256(encoded.encode("utf-8")).hexdigest() != row["evidence_sha256"]:
            raise AuthorityError("terminal WorkItem submit evidence digest mismatch")
        if row["receipt_state"] == "FINALIZED" and row["status"] == "succeeded":
            result = json.loads(row["result_json"] or "{}")
            conn.execute("COMMIT")
            return result
        if row["receipt_state"] == "REJECTED" and row["status"] == "failed":
            error = json.loads(row["error_json"] or "{}")
            conn.execute("COMMIT")
            return {"status": "rejected", "job_id": job_id, "error": error}
        raise InvalidTransition("terminal WorkItem submit receipt and Job status disagree")

    def _verify_submit_evidence_and_authority(
        self, conn: Any, principal: Principal, row: Any, attempt_id: str
    ) -> Dict[str, Any]:
        if row["receipt_state"] != "EVIDENCE_DURABLE":
            raise QuarantineNotCleared("WorkItem submit evidence is not durably verified")
        if row["status"] not in ("running", "failed"):
            raise InvalidTransition("WorkItem submit Job is not eligible for finalization")
        if row["status"] == "failed":
            prior_error = json.loads(row["error_json"] or "{}")
            if prior_error.get("code") != "FINALIZATION_PENDING":
                raise InvalidTransition("failed WorkItem submit Job is not awaiting finalization")
        encoded = row["evidence_json"]
        if not isinstance(encoded, str) or hashlib.sha256(encoded.encode("utf-8")).hexdigest() != row["evidence_sha256"]:
            raise AuthorityError("WorkItem submit evidence digest mismatch")
        evidence = json.loads(encoded)
        expected = {
            "evidence_version": 1,
            "attempt_operation": "work_item.submit.v1",
            "remote_operation": "session.send",
            "attempt_id": attempt_id,
            "work_item_id": row["work_item_id"],
            "target_conversation_id": row["attempt_conversation_id"],
            "conversation_id": row["attempt_conversation_id"],
            "session_link_id": row["receipt_session_link_id"],
            "account": row["attempt_account"],
            "http_status": 200,
            "send_certainty": "SUBMITTED",
            "reply_complete": True,
            "reply_state": "captured",
            "archive_path": row["archive_path"],
            "archive_sha256": row["archive_sha256"],
            "archive_size": row["archive_size"],
        }
        if not isinstance(evidence, dict) or any(evidence.get(key) != value for key, value in expected.items()):
            raise AuthorityError("WorkItem submit evidence does not match its durable receipt")
        self._require_owner(conn, principal, row["work_item_id"])
        item = conn.execute(
            "SELECT status FROM work_items WHERE work_item_id=?",
            (row["work_item_id"],),
        ).fetchone()
        if item is None or item["status"] != "active":
            raise InvalidTransition("WorkItem must remain active during submit finalization")
        owner = conn.execute(
            "SELECT tenant_id,principal_id,account FROM chatgpt_session_owners WHERE conversation_id=?",
            (row["attempt_conversation_id"],),
        ).fetchone()
        if (
            owner is None
            or owner["tenant_id"] != principal.tenant_id
            or owner["principal_id"] != principal.principal_id
            or owner["account"] != row["attempt_account"]
        ):
            raise AuthorityError("WorkItem submit conversation owner/account binding mismatch")
        return evidence

    def _reject_missing_submit_link(
        self, conn: Any, principal: Principal, row: Any, job_id: str, attempt_id: str, now: str, pre_commit_guard: Any
    ) -> Dict[str, Any]:
        error = {"code": "SESSION_LINK_REQUIRED", "retryable": False}
        conn.execute(
            "UPDATE chatgpt_work_item_submit_receipts SET state='REJECTED' "
            "WHERE job_id=? AND attempt_id=? AND state='EVIDENCE_DURABLE'",
            (job_id, attempt_id),
        )
        conn.execute(
            "UPDATE chatgpt_jobs SET status='failed',error_json=?,outcome_unknown=0,completed_at=? "
            "WHERE job_id=? AND status IN ('running','failed')",
            (json.dumps(error), now, job_id),
        )
        self._audit(
            conn, principal, "work_item.submit_rejected", work_item_id=row["work_item_id"],
            session_id=row["attempt_conversation_id"], request_id=job_id,
        )
        if pre_commit_guard is not None and not pre_commit_guard():
            raise InvalidTransition("stale reconciliation fencing token before WorkItem rejection")
        conn.execute("COMMIT")
        return {"status": "rejected", "job_id": job_id, "error": error}

    @staticmethod
    def _consume_submit_landing_event(conn: Any, row: Any, attempt_id: str, now: str) -> str:
        landing = conn.execute(
            "SELECT event_id,session_id,match,evidence_complete,consumed_at,rejected_at,link_id "
            "FROM authority_landing_events WHERE work_item_id=? AND attempt_id=?",
            (row["work_item_id"], attempt_id),
        ).fetchone()
        if landing is None:
            event_id = "le_" + str(uuid.uuid4())
            conn.execute(
                "INSERT INTO authority_landing_events "
                "(event_id,session_id,work_item_id,attempt_id,link_id,match,evidence_complete,created_at,consumed_at,rejected_at,rejection_reason) "
                "VALUES(?,?,?,?,NULL,'confirmed',1,?,NULL,NULL,NULL)",
                (event_id, row["attempt_conversation_id"], row["work_item_id"], attempt_id, now),
            )
        else:
            event_id = landing["event_id"]
            if (
                landing["session_id"] != row["attempt_conversation_id"]
                or landing["match"] != "confirmed"
                or not landing["evidence_complete"]
                or landing["consumed_at"] is not None
                or landing["rejected_at"] is not None
                or landing["link_id"] is not None
            ):
                raise QuarantineNotCleared("WorkItem Attempt landing event conflicts with durable evidence")
        # Bind this submit to the exact SessionLink captured at admission.
        # Do not reactivate or replace a historical link during finalization.
        link_id = row["receipt_session_link_id"]
        consumed = conn.execute(
            "UPDATE authority_landing_events SET consumed_at=?,link_id=? "
            "WHERE event_id=? AND session_id=? AND work_item_id=? AND attempt_id=? "
            "AND match='confirmed' AND evidence_complete=1 AND consumed_at IS NULL "
            "AND rejected_at IS NULL AND link_id IS NULL",
            (now, link_id, event_id, row["attempt_conversation_id"], row["work_item_id"], attempt_id),
        ).rowcount
        if consumed != 1:
            raise QuarantineNotCleared("WorkItem Attempt landing evidence was consumed concurrently")
        return link_id

    @staticmethod
    def _validate_trusted_landing_args(
        session_id: str,
        match: str,
        evidence_complete: bool,
        work_item_id: str,
        attempt_id: str,
        v2_values: tuple,
    ) -> bool:
        validate_conversation_id(session_id)
        validate_work_item_id(work_item_id)
        if match not in ("confirmed", "mismatch", "ambiguous"):
            raise QuarantineNotCleared("unknown landing match result")
        if not isinstance(evidence_complete, bool):
            raise QuarantineNotCleared("evidence_complete must be boolean")
        if not isinstance(attempt_id, str) or not attempt_id.startswith("att_"):
            raise QuarantineNotCleared("attempt_id must use the att_ prefix")
        attempt_suffix = attempt_id[4:]
        try:
            parsed_attempt = uuid.UUID(attempt_suffix)
        except (ValueError, TypeError, AttributeError) as exc:
            raise QuarantineNotCleared(
                "attempt_id must contain a UUIDv4"
            ) from exc
        if (
            parsed_attempt.version != 4
            or str(parsed_attempt) != attempt_suffix
            or len(attempt_id) != 40
        ):
            raise QuarantineNotCleared(
                "attempt_id must be att_ followed by a canonical lowercase UUIDv4"
            )
        is_v2 = any(value is not None for value in v2_values)
        if is_v2:
            if any(value is None for value in v2_values):
                raise QuarantineNotCleared(
                    "Assignment-bound landing evidence requires all four v2 fields"
                )
            tenant_id, principal_id, assignment_id, assignment_generation = v2_values
            # Principal validates tenant_id and principal_id together.
            Principal(tenant_id, principal_id)
            validate_assignment_id(assignment_id)
            validate_assignment_generation(assignment_generation)
        return is_v2

    @staticmethod
    def _verify_landing_receipt_match(
        receipt: Any,
        *,
        session_id: str,
        match: str,
        evidence_complete: bool,
        v2_cols: tuple,
    ) -> None:
        receipt_v2 = (
            receipt["tenant_id"],
            receipt["principal_id"],
            receipt["assignment_id"],
            receipt["assignment_generation"],
        )
        if (
            receipt["session_id"] != session_id
            or receipt["match"] != match
            or bool(receipt["evidence_complete"]) != evidence_complete
            or receipt_v2 != v2_cols
        ):
            raise QuarantineNotCleared(
                "this WorkItem Attempt already has a different immutable landing receipt"
            )
