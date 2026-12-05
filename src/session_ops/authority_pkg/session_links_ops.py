"""Extracted SessionLinksOpsMixin implementation."""

from __future__ import annotations

from .models_authz import *


class SessionLinksOpsMixin:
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
        validate_conversation_id(session_id)
        validate_work_item_id(work_item_id)

        if not isinstance(attempt_id, str) or not attempt_id.startswith("att_"):
            raise QuarantineNotCleared("attempt_id must use the att_ prefix")
        try:
            parsed_attempt = uuid.UUID(attempt_id[4:])
        except (ValueError, TypeError, AttributeError) as exc:
            raise QuarantineNotCleared(
                "attempt_id must contain a UUIDv4"
            ) from exc
        if (
            parsed_attempt.version != 4
            or str(parsed_attempt) != attempt_id[4:]
            or len(attempt_id) != 40
        ):
            raise QuarantineNotCleared(
                "attempt_id must be att_ followed by a canonical lowercase UUIDv4"
            )

        if evidence is not None:
            raise QuarantineNotCleared(
                "caller-supplied landing evidence is not accepted"
            )

        is_v2 = assignment_id is not None or assignment_generation is not None
        if is_v2:
            if assignment_id is None or assignment_generation is None:
                raise QuarantineNotCleared(
                    "Assignment-bound linking requires both Assignment fields"
                )
            validate_assignment_id(assignment_id)
            validate_assignment_generation(assignment_generation)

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

        def reject_after_rollback(event_id: str, reason: str) -> None:
            """Persist rejection only against the exact receipt variant."""
            rejected_at = _utc_now()
            reject_conn = self._connect()
            try:
                reject_conn.execute("BEGIN IMMEDIATE")
                changed = reject_conn.execute(
                    f"""
                    UPDATE authority_landing_events
                    SET rejected_at = ?, rejection_reason = ?
                    WHERE event_id = ?
                      AND session_id = ?
                      AND work_item_id = ?
                      AND attempt_id = ?
                      AND match = 'confirmed'
                      AND evidence_complete = 1
                      AND consumed_at IS NULL
                      AND rejected_at IS NULL
                      {binding_predicate}
                    """,
                    (
                        rejected_at,
                        reason,
                        event_id,
                        session_id,
                        work_item_id,
                        attempt_id,
                        *binding_parameters,
                    ),
                ).rowcount
                if changed != 1:
                    raise AuthorityError(
                        "could not persist landing rejection: "
                        "the exact pending event was not updated"
                    )
                reject_conn.execute("COMMIT")
            except BaseException:
                if reject_conn.in_transaction:
                    reject_conn.execute("ROLLBACK")
                raise
            finally:
                reject_conn.close()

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

            if is_v2:
                assignment = conn.execute(
                    """
                    SELECT assignment_id, session_id, link_id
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
                        principal.tenant_id,
                        principal.principal_id,
                        assignment_generation,
                    ),
                ).fetchone()
                if assignment is None:
                    raise NotAuthorized()
                if (
                    assignment["session_id"] is not None
                    or assignment["link_id"] is not None
                ):
                    raise QuarantineNotCleared(
                        "Assignment has already been bound to a Session link"
                    )
            else:
                # Preserve the exact v0.1 Owner authorization path.
                self._require_owner(conn, principal, work_item_id)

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

            item = conn.execute(
                "SELECT status FROM work_items WHERE work_item_id = ?",
                (work_item_id,),
            ).fetchone()
            if item is None:
                raise NotAuthorized()
            if item["status"] in TERMINAL_STATUSES:
                raise InvalidTransition(
                    "terminal WorkItem cannot receive a Session link"
                )

            landing = conn.execute(
                f"""
                SELECT event_id
                FROM authority_landing_events
                WHERE session_id = ?
                  AND work_item_id = ?
                  AND attempt_id = ?
                  AND match = 'confirmed'
                  AND evidence_complete = 1
                  AND consumed_at IS NULL
                  AND rejected_at IS NULL
                  AND link_id IS NULL
                  {binding_predicate}
                ORDER BY created_at DESC, event_id DESC
                LIMIT 1
                """,
                (
                    session_id,
                    work_item_id,
                    attempt_id,
                    *binding_parameters,
                ),
            ).fetchone()

            if landing is None:
                raise QuarantineNotCleared(
                    "a confirmed, complete, unused landing record for this "
                    "WorkItem attempt and authorization binding is required"
                )

            selected_event_id = landing["event_id"]

            retired = conn.execute(
                "SELECT 1 FROM session_retirements WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if retired is not None:
                raise SessionRetired("session has been retired")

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

            if is_v2:
                bound = conn.execute(
                    """
                    UPDATE session_assignments
                    SET session_id = ?, link_id = ?
                    WHERE assignment_id = ?
                      AND work_item_id = ?
                      AND tenant_id = ?
                      AND assignee_principal_id = ?
                      AND generation = ?
                      AND status = 'active'
                      AND session_id IS NULL
                      AND link_id IS NULL
                    """,
                    (
                        session_id,
                        link_id,
                        assignment_id,
                        work_item_id,
                        principal.tenant_id,
                        principal.principal_id,
                        assignment_generation,
                    ),
                ).rowcount
                if bound != 1:
                    raise QuarantineNotCleared(
                        "Assignment could not be bound exactly once"
                    )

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

            reject_after_rollback(
                selected_event_id,
                "session_already_linked",
            )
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
                reject_after_rollback(
                    selected_event_id,
                    "session_already_linked",
                )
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
                own_assignment = conn.execute(
                    """
                    SELECT 1
                    FROM session_assignments
                    WHERE work_item_id = ?
                      AND tenant_id = ?
                      AND assignee_principal_id = ?
                      AND role IN ('worker', 'reviewer')
                      AND status = 'active'
                    LIMIT 1
                    """,
                    (
                        work_item_id,
                        principal.tenant_id,
                        principal.principal_id,
                    ),
                ).fetchone()

                if own_assignment is None:
                    raise NotAuthorized()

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

            work_item_id = row["work_item_id"]
            link_id = row["link_id"]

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

            if explicit_assignment:
                # The tenant is always constrained. The assignee may inspect
                # their own Assignment; Owner and active Coordinator may
                # inspect an Assignment on this WorkItem as well.
                if is_owner or is_coordinator:
                    assignment = conn.execute(
                        """
                        SELECT 1
                        FROM session_assignments
                        WHERE assignment_id = ?
                          AND generation = ?
                          AND work_item_id = ?
                          AND session_id = ?
                          AND link_id = ?
                          AND tenant_id = ?
                          AND status = 'active'
                        LIMIT 1
                        """,
                        (
                            assignment_id,
                            assignment_generation,
                            work_item_id,
                            session_id,
                            link_id,
                            principal.tenant_id,
                        ),
                    ).fetchone()
                else:
                    assignment = conn.execute(
                        """
                        SELECT 1
                        FROM session_assignments
                        WHERE assignment_id = ?
                          AND generation = ?
                          AND work_item_id = ?
                          AND session_id = ?
                          AND link_id = ?
                          AND tenant_id = ?
                          AND assignee_principal_id = ?
                          AND status = 'active'
                        LIMIT 1
                        """,
                        (
                            assignment_id,
                            assignment_generation,
                            work_item_id,
                            session_id,
                            link_id,
                            principal.tenant_id,
                            principal.principal_id,
                        ),
                    ).fetchone()

                if assignment is None:
                    conn.execute("COMMIT")
                    return None

            elif is_owner:
                # Owner can see assigned and unassigned_legacy links.
                pass

            elif is_coordinator:
                # Coordinator visibility requires an active Assignment bound
                # to this exact WorkItem, Session, and link.
                assignment = conn.execute(
                    """
                    SELECT 1
                    FROM session_assignments
                    WHERE work_item_id = ?
                      AND session_id = ?
                      AND link_id = ?
                      AND status = 'active'
                    LIMIT 1
                    """,
                    (work_item_id, session_id, link_id),
                ).fetchone()

                if assignment is None:
                    conn.execute("COMMIT")
                    return None

            else:
                # Worker/Reviewer visibility is restricted to their own
                # active Assignment. Generic WorkItem grants do not qualify.
                assignment = self._active_assignment_for_session(
                    conn,
                    principal,
                    session_id,
                    link_id,
                    work_item_id,
                )

                if assignment is None:
                    conn.execute("COMMIT")
                    return None

                if assignment["role"] not in ("worker", "reviewer"):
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
