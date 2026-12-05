"""Extracted AssignmentsOpsMixin implementation."""

from __future__ import annotations

from .models_authz import *


class AssignmentsOpsMixin:
    def _has_active_coordinator_assignment(
        self,
        conn: sqlite3.Connection,
        principal: Principal,
        work_item_id: str,
    ) -> bool:
        """Return whether principal has an active coordinator assignment."""
        row = conn.execute(
            """
            SELECT 1
            FROM session_assignments
            WHERE tenant_id = ?
              AND work_item_id = ?
              AND assignee_principal_id = ?
              AND role = 'coordinator'
              AND status = 'active'
            LIMIT 1
            """,
            (
                principal.tenant_id,
                work_item_id,
                principal.principal_id,
            ),
        ).fetchone()
        return row is not None


    def _active_assignment_for_session(
        self,
        conn: sqlite3.Connection,
        principal: Principal,
        session_id: str,
        link_id: str,
        work_item_id: Optional[str] = None,
        role: Optional[str] = None,
    ) -> Optional[sqlite3.Row]:
        """Find this principal's exact active assignment-bound SessionLink."""
        validate_conversation_id(session_id)
        validate_link_id(link_id)
        if work_item_id is not None:
            validate_work_item_id(work_item_id)
        if role is not None:
            _validate_assignment_role(role)

        sql = (
            "SELECT assignment_id, tenant_id, work_item_id, "
            "assignee_principal_id, role, generation, status, created_at, "
            "revoked_at, session_id, link_id "
            "FROM session_assignments "
            "WHERE tenant_id = ? "
            "AND assignee_principal_id = ? "
            "AND status = 'active' "
            "AND session_id = ? "
            "AND link_id = ?"
        )
        params: List[Any] = [
            principal.tenant_id,
            principal.principal_id,
            session_id,
            link_id,
        ]
        if work_item_id is not None:
            sql += " AND work_item_id = ?"
            params.append(work_item_id)
        if role is not None:
            sql += " AND role = ?"
            params.append(role)

        return conn.execute(sql + " LIMIT 1", params).fetchone()


    def create_assignment(
        self,
        principal: Principal,
        work_item_id: str,
        assignee_principal_id: str,
        role: str,
        *,
        session_id: Optional[str] = None,
        request_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> SessionAssignment:
        """Create or replace an assignment slot. Only the WorkItem Owner may do so."""
        validate_work_item_id(work_item_id)
        _validate_principal_id(assignee_principal_id, "assignee_principal_id")
        _validate_assignment_role(role)

        if session_id is not None:
            validate_conversation_id(session_id)

        operation_id = (
            idempotency_key if idempotency_key is not None else request_id
        )
        arguments = {
            "work_item_id": work_item_id,
            "assignee_principal_id": assignee_principal_id,
            "role": role,
            "session_id": session_id,
        }

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._require_owner(conn, principal, work_item_id)

            owner = conn.execute(
                "SELECT tenant_id, owner_principal_id "
                "FROM work_item_owners WHERE work_item_id = ?",
                (work_item_id,),
            ).fetchone()
            if owner is None or owner["tenant_id"] != principal.tenant_id:
                raise NotAuthorized()

            # The immutable WorkItem Owner is already tenant-authorized by
            # the ownership row. Every other assignee must be resolved through
            # the trusted directory.
            if assignee_principal_id != owner["owner_principal_id"]:
                self._resolve_grant_target(principal, assignee_principal_id)

            replay = self._operation_begin(
                conn,
                principal,
                "session.assignment.create",
                operation_id,
                arguments,
            )
            if replay is not _NO_OPERATION_RECEIPT:
                conn.execute("COMMIT")
                return SessionAssignment(**replay)

            item = conn.execute(
                "SELECT status FROM work_items WHERE work_item_id = ?",
                (work_item_id,),
            ).fetchone()
            if item is None:
                raise NotAuthorized()
            if item["status"] in TERMINAL_STATUSES:
                raise InvalidTransition(
                    "terminal WorkItem cannot receive a Session Assignment"
                )

            active = conn.execute(
                """
                SELECT assignment_id
                FROM session_assignments
                WHERE work_item_id = ?
                  AND assignee_principal_id = ?
                  AND role = ?
                  AND status = 'active'
                """,
                (work_item_id, assignee_principal_id, role),
            ).fetchone()

            if active is not None:
                changed = conn.execute(
                    """
                    UPDATE session_assignments
                    SET status = 'superseded'
                    WHERE assignment_id = ?
                      AND status = 'active'
                    """,
                    (active["assignment_id"],),
                ).rowcount
                if changed != 1:
                    raise AuthorityError(
                        "active assignment changed during replacement"
                    )

            generation_row = conn.execute(
                """
                SELECT COALESCE(MAX(generation), 0) + 1 AS next_generation
                FROM session_assignments
                WHERE work_item_id = ?
                  AND assignee_principal_id = ?
                  AND role = ?
                """,
                (work_item_id, assignee_principal_id, role),
            ).fetchone()
            generation = validate_assignment_generation(
                generation_row["next_generation"]
            )

            assignment = SessionAssignment(
                assignment_id="asg_" + str(uuid.uuid4()),
                tenant_id=principal.tenant_id,
                work_item_id=work_item_id,
                assignee_principal_id=assignee_principal_id,
                role=role,
                generation=generation,
                status="active",
                created_at=_utc_now(),
                revoked_at=None,
                session_id=None,
                link_id=None,
            )

            conn.execute(
                """
                INSERT INTO session_assignments (
                    assignment_id,
                    tenant_id,
                    work_item_id,
                    assignee_principal_id,
                    role,
                    generation,
                    status,
                    created_at,
                    revoked_at,
                    session_id,
                    link_id
                )
                VALUES (?, ?, ?, ?, ?, ?, 'active', ?, NULL, NULL, NULL)
                """,
                (
                    assignment.assignment_id,
                    assignment.tenant_id,
                    assignment.work_item_id,
                    assignment.assignee_principal_id,
                    assignment.role,
                    assignment.generation,
                    assignment.created_at,
                ),
            )

            self._audit(
                conn,
                principal,
                "session.assignment.create",
                work_item_id=work_item_id,
                session_id=session_id,
                target_principal_id=assignee_principal_id,
                scope=role,
                request_id=request_id,
            )

            result = {
                "assignment_id": assignment.assignment_id,
                "tenant_id": assignment.tenant_id,
                "work_item_id": assignment.work_item_id,
                "assignee_principal_id": assignment.assignee_principal_id,
                "role": assignment.role,
                "generation": assignment.generation,
                "status": assignment.status,
                "created_at": assignment.created_at,
                "revoked_at": assignment.revoked_at,
                "session_id": assignment.session_id,
                "link_id": assignment.link_id,
            }
            self._operation_complete(
                conn,
                principal,
                "session.assignment.create",
                operation_id,
                result,
            )
            conn.execute("COMMIT")
            return assignment
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


    def revoke_assignment(
        self,
        principal: Principal,
        assignment_id: str,
        *,
        request_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> SessionAssignment:
        """Revoke an assignment. Only its WorkItem Owner may do so."""
        validate_assignment_id(assignment_id)

        operation_id = (
            idempotency_key if idempotency_key is not None else request_id
        )
        arguments = {"assignment_id": assignment_id}

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """
                SELECT assignment_id, tenant_id, work_item_id,
                       assignee_principal_id, role, generation, status,
                       created_at, revoked_at, session_id, link_id
                FROM session_assignments
                WHERE assignment_id = ?
                """,
                (assignment_id,),
            ).fetchone()
            if row is None:
                raise NotAuthorized()

            self._require_owner(conn, principal, row["work_item_id"])
            if row["tenant_id"] != principal.tenant_id:
                raise NotAuthorized()

            replay = self._operation_begin(
                conn,
                principal,
                "session.assignment.revoke",
                operation_id,
                arguments,
            )
            if replay is not _NO_OPERATION_RECEIPT:
                conn.execute("COMMIT")
                return SessionAssignment(**replay)

            if row["status"] == "active":
                revoked_at = _utc_now()
                changed = conn.execute(
                    """
                    UPDATE session_assignments
                    SET status = 'revoked', revoked_at = ?
                    WHERE assignment_id = ?
                      AND status = 'active'
                    """,
                    (revoked_at, assignment_id),
                ).rowcount
                if changed != 1:
                    raise AuthorityError(
                        "active assignment changed during revocation"
                    )
            elif row["status"] == "revoked":
                revoked_at = row["revoked_at"]
            else:
                raise AuthorityError(
                    "only an active assignment can be revoked"
                )

            self._audit(
                conn,
                principal,
                "session.assignment.revoke",
                work_item_id=row["work_item_id"],
                session_id=row["session_id"],
                link_id=row["link_id"],
                target_principal_id=row["assignee_principal_id"],
                scope=row["role"],
                request_id=request_id,
            )

            result = {
                "assignment_id": row["assignment_id"],
                "tenant_id": row["tenant_id"],
                "work_item_id": row["work_item_id"],
                "assignee_principal_id": row["assignee_principal_id"],
                "role": row["role"],
                "generation": row["generation"],
                "status": "revoked",
                "created_at": row["created_at"],
                "revoked_at": revoked_at,
                "session_id": row["session_id"],
                "link_id": row["link_id"],
            }
            self._operation_complete(
                conn,
                principal,
                "session.assignment.revoke",
                operation_id,
                result,
            )
            conn.execute("COMMIT")
            return SessionAssignment(**result)
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


    def get_assignment(
        self,
        principal: Principal,
        assignment_id: str,
    ) -> SessionAssignment:
        """Get an assignment as its Owner, active Coordinator, or assignee."""
        validate_assignment_id(assignment_id)
        conn = self._connect()
        try:
            conn.execute("BEGIN")
            row = conn.execute(
                """
                SELECT assignment_id, tenant_id, work_item_id,
                       assignee_principal_id, role, generation, status,
                       created_at, revoked_at, session_id, link_id
                FROM session_assignments
                WHERE assignment_id = ?
                """,
                (assignment_id,),
            ).fetchone()
            if row is None or row["tenant_id"] != principal.tenant_id:
                raise NotAuthorized()

            is_assignee = (
                row["assignee_principal_id"] == principal.principal_id
            )
            is_owner = False
            try:
                self._require_owner(conn, principal, row["work_item_id"])
                is_owner = True
            except NotAuthorized:
                pass

            is_coordinator = self._has_active_coordinator_assignment(
                conn, principal, row["work_item_id"]
            )

            if not (is_assignee or is_owner or is_coordinator):
                raise NotAuthorized()

            result = _row_to_assignment(row)
            conn.execute("COMMIT")
            return result
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


    def list_assignments(
        self,
        principal: Principal,
        work_item_id: str,
        *,
        include_inactive: bool = False,
    ) -> List[SessionAssignment]:
        """List assignments as Owner/Coordinator, or only the caller's own."""
        validate_work_item_id(work_item_id)
        conn = self._connect()
        try:
            conn.execute("BEGIN")

            owner = False
            try:
                self._require_owner(conn, principal, work_item_id)
                owner = True
            except NotAuthorized:
                pass

            coordinator = self._has_active_coordinator_assignment(
                conn, principal, work_item_id
            )

            assignee = conn.execute(
                """
                SELECT 1
                FROM session_assignments
                WHERE tenant_id = ?
                  AND work_item_id = ?
                  AND assignee_principal_id = ?
                LIMIT 1
                """,
                (
                    principal.tenant_id,
                    work_item_id,
                    principal.principal_id,
                ),
            ).fetchone() is not None

            if not (owner or coordinator or assignee):
                raise NotAuthorized()

            sql = (
                "SELECT assignment_id, tenant_id, work_item_id, "
                "assignee_principal_id, role, generation, status, "
                "created_at, revoked_at, session_id, link_id "
                "FROM session_assignments "
                "WHERE tenant_id = ? AND work_item_id = ?"
            )
            params: List[Any] = [principal.tenant_id, work_item_id]

            if not include_inactive:
                sql += " AND status = 'active'"

            if not (owner or coordinator):
                sql += " AND assignee_principal_id = ?"
                params.append(principal.principal_id)

            sql += " ORDER BY assignee_principal_id, role, generation"

            rows = conn.execute(sql, params).fetchall()
            conn.execute("COMMIT")
            return [_row_to_assignment(row) for row in rows]
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


    def classify_session_link(
        self,
        principal: Principal,
        session_id: str,
    ) -> Optional[Dict[str, Any]]:
        """Classify a visible active link without exposing invisible sessions."""
        validate_conversation_id(session_id)
        conn = self._connect()
        try:
            conn.execute("BEGIN")
            link = conn.execute(
                """
                SELECT s.link_id, s.session_id, s.work_item_id,
                       s.linked_at, s.unlinked_at
                FROM session_links AS s
                JOIN work_items AS w ON w.work_item_id = s.work_item_id
                WHERE s.session_id = ?
                  AND s.unlinked_at IS NULL
                  AND w.status NOT IN ('completed', 'cancelled')
                """,
                (session_id,),
            ).fetchone()

            if link is None:
                conn.execute("COMMIT")
                return None

            retired = conn.execute(
                "SELECT 1 FROM session_retirements WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if retired is not None:
                conn.execute("COMMIT")
                return None

            is_owner = False
            try:
                self._require_owner(conn, principal, link["work_item_id"])
                is_owner = True
            except NotAuthorized:
                pass

            is_coordinator = self._has_active_coordinator_assignment(
                conn, principal, link["work_item_id"]
            )

            if not (is_owner or is_coordinator):
                # An assignee may classify only the exact SessionLink pinned
                # to their own active assignment.
                assignment = self._active_assignment_for_session(
                    conn,
                    principal,
                    session_id,
                    link["link_id"],
                    link["work_item_id"],
                )
                if assignment is None:
                    conn.execute("COMMIT")
                    return None
            else:
                assignment = conn.execute(
                    """
                    SELECT assignment_id, tenant_id, work_item_id,
                           assignee_principal_id, role, generation, status,
                           created_at, revoked_at, session_id, link_id
                    FROM session_assignments
                    WHERE tenant_id = ?
                      AND work_item_id = ?
                      AND session_id = ?
                      AND link_id = ?
                      AND status = 'active'
                    ORDER BY role, assignee_principal_id
                    LIMIT 1
                    """,
                    (
                        principal.tenant_id,
                        link["work_item_id"],
                        session_id,
                        link["link_id"],
                    ),
                ).fetchone()

            if assignment is not None:
                result = {
                    "classification": "assigned",
                    "assignment": _row_to_assignment(assignment),
                    "link": _row_to_session_link(link),
                }
            elif is_owner:
                result = {
                    "classification": LINK_CLASSIFICATION_UNASSIGNED_LEGACY,
                    "assignment": None,
                    "link": _row_to_session_link(link),
                }
            else:
                conn.execute("COMMIT")
                return None

            conn.execute("COMMIT")
            return result
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
