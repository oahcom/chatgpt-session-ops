"""Extracted SessionLinksOpsMixin implementation."""

from __future__ import annotations

from .models_authz import *


def _validate_link_session_inputs(
    session_id: str, work_item_id: str, attempt_id: str, evidence: Any,
    asgn_id: Optional[str], asgn_gen: Optional[int],
) -> bool:
    validate_conversation_id(session_id)
    validate_work_item_id(work_item_id)
    if not isinstance(attempt_id, str) or not attempt_id.startswith("att_"):
        raise QuarantineNotCleared("attempt_id must use the att_ prefix")
    try:
        parsed = uuid.UUID(attempt_id[4:])
    except (ValueError, TypeError, AttributeError) as exc:
        raise QuarantineNotCleared("attempt_id must contain a UUIDv4") from exc
    if parsed.version != 4 or str(parsed) != attempt_id[4:] or len(attempt_id) != 40:
        raise QuarantineNotCleared("attempt_id must be att_ followed by a canonical lowercase UUIDv4")
    if evidence is not None:
        raise QuarantineNotCleared("caller-supplied landing evidence is not accepted")
    is_v2 = asgn_id is not None or asgn_gen is not None
    if is_v2:
        if asgn_id is None or asgn_gen is None:
            raise QuarantineNotCleared("Assignment-bound linking requires both Assignment fields")
        validate_assignment_id(asgn_id)
        validate_assignment_generation(asgn_gen)
    return is_v2


def _select_pending_landing_event(
    conn: Any, session_id: str, work_item_id: str, attempt_id: str,
    bind_sql: str, bind_params: Tuple[Any, ...],
) -> str:
    item = conn.execute("SELECT status FROM work_items WHERE work_item_id = ?", (work_item_id,)).fetchone()
    if item is None:
        raise NotAuthorized()
    if item["status"] in TERMINAL_STATUSES:
        raise InvalidTransition("terminal WorkItem cannot receive a Session link")
    landing = conn.execute(
        f"SELECT event_id FROM authority_landing_events "
        f"WHERE session_id = ? AND work_item_id = ? AND attempt_id = ? "
        f"AND match = 'confirmed' AND evidence_complete = 1 "
        f"AND consumed_at IS NULL AND rejected_at IS NULL AND link_id IS NULL "
        f"{bind_sql} ORDER BY created_at DESC, event_id DESC LIMIT 1",
        (session_id, work_item_id, attempt_id, *bind_params),
    ).fetchone()
    if landing is None:
        raise QuarantineNotCleared(
            "a confirmed, complete, unused landing record for this "
            "WorkItem attempt and authorization binding is required"
        )
    if conn.execute("SELECT 1 FROM session_retirements WHERE session_id = ?", (session_id,)).fetchone() is not None:
        raise SessionRetired("session has been retired")
    return landing["event_id"]


def _bind_v2_assignment(
    conn: Any, principal: Principal, is_v2: bool, link_id: str, session_id: str,
    work_item_id: str, asgn_id: Optional[str], asgn_gen: Optional[int],
) -> None:
    if not is_v2:
        return
    bound = conn.execute(
        "UPDATE session_assignments SET session_id = ?, link_id = ? "
        "WHERE assignment_id = ? AND work_item_id = ? AND tenant_id = ? "
        "AND assignee_principal_id = ? AND generation = ? "
        "AND status = 'active' AND session_id IS NULL AND link_id IS NULL",
        (session_id, link_id, asgn_id, work_item_id,
         principal.tenant_id, principal.principal_id, asgn_gen),
    ).rowcount
    if bound != 1:
        raise QuarantineNotCleared("Assignment could not be bound exactly once")


class SessionLinksOpsMixin:
    def _reject_landing_event_after_rollback(
        self, event_id: str, reason: str, session_id: str, work_item_id: str,
        attempt_id: str, bind_sql: str, bind_params: Tuple[Any, ...],
    ) -> None:
        rc = self._connect()
        try:
            rc.execute("BEGIN IMMEDIATE")
            changed = rc.execute(
                f"UPDATE authority_landing_events SET rejected_at = ?, rejection_reason = ? "
                f"WHERE event_id = ? AND session_id = ? AND work_item_id = ? AND attempt_id = ? "
                f"AND match = 'confirmed' AND evidence_complete = 1 "
                f"AND consumed_at IS NULL AND rejected_at IS NULL {bind_sql}",
                (_utc_now(), reason, event_id, session_id, work_item_id, attempt_id, *bind_params),
            ).rowcount
            if changed != 1:
                raise AuthorityError(
                    "could not persist landing rejection: "
                    "the exact pending event was not updated"
                )
            rc.execute("COMMIT")
        except BaseException:
            if rc.in_transaction:
                rc.execute("ROLLBACK")
            raise
        finally:
            rc.close()

    def _authorize_link_target(
        self, conn: Any, principal: Principal, work_item_id: str,
        is_v2: bool, asgn_id: Optional[str], asgn_gen: Optional[int],
    ) -> None:
        if not is_v2:
            self._require_owner(conn, principal, work_item_id)
            return
        row = conn.execute(
            "SELECT assignment_id, session_id, link_id FROM session_assignments "
            "WHERE assignment_id = ? AND work_item_id = ? AND tenant_id = ? "
            "AND assignee_principal_id = ? AND generation = ? AND status = 'active'",
            (asgn_id, work_item_id, principal.tenant_id, principal.principal_id, asgn_gen),
        ).fetchone()
        if row is None:
            raise NotAuthorized()
        if row["session_id"] is not None or row["link_id"] is not None:
            raise QuarantineNotCleared("Assignment has already been bound to a Session link")

    def _require_worker_or_reviewer_assignment(
        self, conn: Any, principal: Principal, work_item_id: str
    ) -> None:
        row = conn.execute(
            "SELECT 1 FROM session_assignments WHERE work_item_id = ? AND tenant_id = ? "
            "AND assignee_principal_id = ? AND role IN ('worker', 'reviewer') AND status = 'active' LIMIT 1",
            (work_item_id, principal.tenant_id, principal.principal_id),
        ).fetchone()
        if row is None:
            raise NotAuthorized()

    def _can_view_active_link(
        self, conn: Any, principal: Principal, session_id: str, work_item_id: str,
        link_id: str, explicit: bool, asgn_id: Optional[str], asgn_gen: Optional[int],
    ) -> bool:
        try:
            self._require_owner(conn, principal, work_item_id)
            is_owner, is_coordinator = True, False
        except NotAuthorized:
            is_owner, is_coordinator = False, self._has_active_coordinator_assignment(conn, principal, work_item_id)
        if explicit:
            sql = (
                "SELECT 1 FROM session_assignments "
                "WHERE assignment_id = ? AND generation = ? "
                "AND work_item_id = ? AND session_id = ? AND link_id = ? AND tenant_id = ? "
            )
            params: List[Any] = [asgn_id, asgn_gen, work_item_id, session_id, link_id, principal.tenant_id]
            if not (is_owner or is_coordinator):
                sql += "AND assignee_principal_id = ? "
                params.append(principal.principal_id)
            sql += "AND status = 'active' LIMIT 1"
            return conn.execute(sql, params).fetchone() is not None
        if is_owner:
            return True
        if is_coordinator:
            row = conn.execute(
                "SELECT 1 FROM session_assignments WHERE work_item_id = ? "
                "AND session_id = ? AND link_id = ? AND status = 'active' LIMIT 1",
                (work_item_id, session_id, link_id),
            ).fetchone()
            return row is not None
        row = self._active_assignment_for_session(conn, principal, session_id, link_id, work_item_id)
        return row is not None and row["role"] in ("worker", "reviewer")

    def link_session(
        self,
        principal: Principal,
        session_id: str,
        work_item_id: str,
        attempt_id: str,
        evidence: Any = None,
        request_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        *,
        assignment_id: Optional[str] = None,
        assignment_generation: Optional[int] = None,
    ) -> SessionLink:
        """Consume an exact legacy or Assignment-bound landing receipt."""
        is_v2 = _validate_link_session_inputs(session_id, work_item_id, attempt_id, evidence, assignment_id, assignment_generation)

        operation_id = (
            idempotency_key if idempotency_key is not None else request_id
        )
        operation_arguments = {
            "session_id": session_id,
            "work_item_id": work_item_id,
            "attempt_id": attempt_id,
        }
        if is_v2:
            operation_arguments.update(
                {
                    "assignment_id": assignment_id,
                    "assignment_generation": assignment_generation,
                }
            )

        binding_predicate = (
            """
              AND tenant_id = ?
              AND principal_id = ?
              AND assignment_id = ?
              AND assignment_generation = ?
            """
            if is_v2
            else """
              AND tenant_id IS NULL
              AND principal_id IS NULL
              AND assignment_id IS NULL
              AND assignment_generation IS NULL
            """
        )
        binding_parameters = (
            (
                principal.tenant_id,
                principal.principal_id,
                assignment_id,
                assignment_generation,
            )
            if is_v2
            else ()
        )

        def has_active_link() -> bool:
            check_conn = self._connect()
            try:
                row = check_conn.execute(
                    """
                    SELECT 1
                    FROM session_links
                    WHERE session_id = ? AND unlinked_at IS NULL
                    LIMIT 1
                    """,
                    (session_id,),
                ).fetchone()
                return row is not None
            finally:
                check_conn.close()

        conn = self._connect()
        link_id = "sl_" + str(uuid.uuid4())
        now = _utc_now()
        selected_event_id = None

        try:
            conn.execute("BEGIN IMMEDIATE")
            self._authorize_link_target(conn, principal, work_item_id, is_v2, assignment_id, assignment_generation)
            replay = self._operation_begin(
                conn,
                principal,
                "session.link",
                operation_id,
                operation_arguments,
            )
            if replay is not _NO_OPERATION_RECEIPT:
                conn.execute("COMMIT")
                return SessionLink(**replay)

            selected_event_id = _select_pending_landing_event(conn, session_id, work_item_id, attempt_id, binding_predicate, binding_parameters)

            active = conn.execute(
                """
                SELECT 1
                FROM session_links
                WHERE session_id = ? AND unlinked_at IS NULL
                LIMIT 1
                """,
                (session_id,),
            ).fetchone()
            if active is not None:
                raise SessionAlreadyLinked(
                    "session already has an active WorkItem link"
                )

            conn.execute(
                """
                INSERT INTO session_links (
                    link_id, session_id, work_item_id, linked_at, unlinked_at
                )
                VALUES (?, ?, ?, ?, NULL)
                """,
                (link_id, session_id, work_item_id, now),
            )

            consumed = conn.execute(
                f"""
                UPDATE authority_landing_events
                SET consumed_at = ?, link_id = ?
                WHERE event_id = ?
                  AND session_id = ?
                  AND work_item_id = ?
                  AND attempt_id = ?
                  AND match = 'confirmed'
                  AND evidence_complete = 1
                  AND consumed_at IS NULL
                  AND rejected_at IS NULL
                  AND link_id IS NULL
                  {binding_predicate}
                """,
                (
                    now,
                    link_id,
                    selected_event_id,
                    session_id,
                    work_item_id,
                    attempt_id,
                    *binding_parameters,
                ),
            ).rowcount
            if consumed != 1:
                raise QuarantineNotCleared(
                    "landing evidence was consumed or changed concurrently"
                )

            _bind_v2_assignment(conn, principal, is_v2, link_id, session_id, work_item_id, assignment_id, assignment_generation)

            self._audit(
                conn,
                principal,
                "session.link",
                work_item_id=work_item_id,
                session_id=session_id,
                link_id=link_id,
                request_id=request_id,
            )
            result = {
                "link_id": link_id,
                "session_id": session_id,
                "work_item_id": work_item_id,
                "linked_at": now,
                "unlinked_at": None,
            }
            self._operation_complete(
                conn, principal, "session.link", operation_id, result
            )
            conn.execute("COMMIT")

        except SessionAlreadyLinked:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            conn.close()
            conn = None

            if selected_event_id is None:
                raise

            self._reject_landing_event_after_rollback(selected_event_id, "session_already_linked", session_id, work_item_id, attempt_id, binding_predicate, binding_parameters)
            raise

        except sqlite3.IntegrityError as exc:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            conn.close()
            conn = None

            # IntegrityError alone is not enough to classify this as a
            # duplicate active link. Confirm the exact session conflict
            # after rollback; otherwise preserve the original DB exception.
            if selected_event_id is not None and has_active_link():
                self._reject_landing_event_after_rollback(selected_event_id, "session_already_linked", session_id, work_item_id, attempt_id, binding_predicate, binding_parameters)
                raise SessionAlreadyLinked(
                    "session already has an active WorkItem link"
                ) from exc
            raise

        except BaseException:
            if conn is not None and conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

        finally:
            if conn is not None:
                conn.close()

        return SessionLink(**result)


    def unlink_session(
        self,
        principal: Principal,
        session_id: str,
        expected_link_id: str,
        request_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> Optional[SessionLink]:
        """Unlink atomically; absent and unauthorized links both return None."""
        validate_conversation_id(session_id)
        validate_link_id(expected_link_id)
        arguments = {
            "session_id": session_id,
            "expected_link_id": expected_link_id,
        }
        operation_id = idempotency_key if idempotency_key is not None else request_id
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            replay = self._operation_begin(
                conn, principal, "session.unlink", operation_id, arguments
            )
            if replay is not _NO_OPERATION_RECEIPT:
                conn.execute("COMMIT")
                return SessionLink(**replay) if replay is not None else None
            row = conn.execute(
                "SELECT link_id, session_id, work_item_id, linked_at, unlinked_at "
                "FROM session_links WHERE session_id = ? AND unlinked_at IS NULL",
                (session_id,),
            ).fetchone()
            if row is None:
                self._operation_complete(
                    conn, principal, "session.unlink", operation_id, None
                )
                conn.execute("COMMIT")
                return None
            if row["link_id"] != expected_link_id:
                self._operation_complete(
                    conn, principal, "session.unlink", operation_id, None
                )
                conn.execute("COMMIT")
                return None
            try:
                self._require_owner(conn, principal, row["work_item_id"])
            except NotAuthorized:
                self._operation_complete(
                    conn, principal, "session.unlink", operation_id, None
                )
                conn.execute("COMMIT")
                return None
            if self._has_in_flight_work_item_submit(
                conn, row["work_item_id"], principal.tenant_id, principal.principal_id
            ):
                raise InvalidTransition(
                    "Session cannot be unlinked while its WorkItem submit Job is unresolved"
                )
            now = _utc_now()
            changed = conn.execute(
                "UPDATE session_links SET unlinked_at = ? "
                "WHERE link_id = ? AND unlinked_at IS NULL",
                (now, row["link_id"]),
            ).rowcount
            if changed != 1:
                raise AuthorityError("active link changed during unlink")
            self._audit(
                conn, principal, "session.unlink",
                work_item_id=row["work_item_id"], session_id=session_id,
                link_id=row["link_id"], request_id=request_id,
            )
            result = {
                "link_id": row["link_id"],
                "session_id": row["session_id"],
                "work_item_id": row["work_item_id"],
                "linked_at": row["linked_at"],
                "unlinked_at": now,
            }
            self._operation_complete(
                conn, principal, "session.unlink", operation_id, result
            )
            conn.execute("COMMIT")
            return SessionLink(**result)
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


    def list_sessions(
        self,
        principal: Principal,
        work_item_id: str,
        *,
        include_unlinked: bool = False,
        limit: int = DEFAULT_PAGE_SIZE,
        cursor: Optional[str] = None,
        page_size: Optional[int] = None,
    ) -> Page:
        validate_work_item_id(work_item_id)

        if page_size is not None:
            if limit != DEFAULT_PAGE_SIZE:
                raise AuthorityError(
                    "specify either limit or page_size, not both"
                )
            limit = page_size

        limit = _validate_page_size(limit)
        decoded = _decode_cursor(cursor, "sessions")

        conn = self._connect()
        try:
            conn.execute("BEGIN")

            try:
                self._require_owner(conn, principal, work_item_id)
                is_owner = True
            except NotAuthorized:
                is_owner = False

            is_coordinator = (
                not is_owner
                and self._has_active_coordinator_assignment(
                    conn, principal, work_item_id
                )
            )

            if is_owner:
                # Owners retain the original visibility of every link,
                # including unassigned legacy links.
                visibility_join = ""
                visibility_params: List[Any] = []

            elif is_coordinator:
                # Coordinators see only links bound to an active Assignment.
                visibility_join = """
                    JOIN session_assignments AS a
                      ON a.work_item_id = s.work_item_id
                     AND a.session_id = s.session_id
                     AND a.link_id = s.link_id
                     AND a.status = 'active'
                """
                visibility_params = []

            else:
                # A Worker or Reviewer must have at least one active
                # Assignment on this WorkItem. Generic grants do not qualify.
                self._require_worker_or_reviewer_assignment(
                    conn, principal, work_item_id
                )

                visibility_join = """
                    JOIN session_assignments AS a
                      ON a.work_item_id = s.work_item_id
                     AND a.session_id = s.session_id
                     AND a.link_id = s.link_id
                     AND a.tenant_id = ?
                     AND a.assignee_principal_id = ?
                     AND a.role IN ('worker', 'reviewer')
                     AND a.status = 'active'
                """
                visibility_params = [
                    principal.tenant_id,
                    principal.principal_id,
                ]

            sql = (
                """
                SELECT DISTINCT
                    s.link_id,
                    s.session_id,
                    s.work_item_id,
                    s.linked_at,
                    s.unlinked_at
                FROM session_links AS s
                JOIN work_items AS w
                  ON w.work_item_id = s.work_item_id
                """
                + visibility_join
                + """
                WHERE s.work_item_id = ?
                """
            )
            params: List[Any] = [*visibility_params, work_item_id]

            if not include_unlinked:
                sql += """
                  AND s.unlinked_at IS NULL
                  AND w.status NOT IN ('completed', 'cancelled')
                """

            if decoded is not None:
                sql += """
                  AND (
                      s.linked_at > ?
                      OR (s.linked_at = ? AND s.link_id > ?)
                  )
                """
                params.extend(
                    [
                        decoded["linked_at"],
                        decoded["linked_at"],
                        decoded["link_id"],
                    ]
                )

            sql += """
                ORDER BY s.linked_at ASC, s.link_id ASC
                LIMIT ?
            """
            params.append(limit + 1)

            rows = conn.execute(sql, params).fetchall()
            conn.execute("COMMIT")

        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

        has_more = len(rows) > limit
        visible = rows[:limit]
        next_cursor = None

        if has_more and visible:
            last = visible[-1]
            next_cursor = _encode_cursor(
                {
                    "kind": "sessions",
                    "linked_at": last["linked_at"],
                    "link_id": last["link_id"],
                }
            )

        return Page(
            (_row_to_session_link(row) for row in visible),
            next_cursor,
        )


    def get_active_link(
        self,
        principal: Principal,
        session_id: str,
        *,
        assignment_id: Optional[str] = None,
        assignment_generation: Optional[int] = None,
    ) -> Optional[SessionLink]:
        validate_conversation_id(session_id)

        explicit_assignment = (
            assignment_id is not None or assignment_generation is not None
        )
        if explicit_assignment:
            if assignment_id is None or assignment_generation is None:
                raise InvalidIdentifier(
                    "Assignment ID and generation must be supplied together"
                )
            validate_assignment_id(assignment_id)
            validate_assignment_generation(assignment_generation)

        conn = self._connect()
        try:
            # Preserve the transaction shape: COMMIT failures must propagate
            # through the same rollback path.
            conn.execute("BEGIN")

            row = conn.execute(
                """
                SELECT
                    s.link_id,
                    s.session_id,
                    s.work_item_id,
                    s.linked_at,
                    s.unlinked_at
                FROM session_links AS s
                JOIN work_items AS w
                  ON w.work_item_id = s.work_item_id
                WHERE s.session_id = ?
                  AND s.unlinked_at IS NULL
                  AND w.status NOT IN ('completed', 'cancelled')
                """,
                (session_id,),
            ).fetchone()

            retired = conn.execute(
                """
                SELECT 1
                FROM session_retirements
                WHERE session_id = ?
                """,
                (session_id,),
            ).fetchone()

            if retired is not None or row is None:
                conn.execute("COMMIT")
                return None

            if not self._can_view_active_link(conn, principal, session_id, row["work_item_id"], row["link_id"], explicit_assignment, assignment_id, assignment_generation):
                conn.execute("COMMIT")
                return None

            result = _row_to_session_link(row)
            conn.execute("COMMIT")
            return result

        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
