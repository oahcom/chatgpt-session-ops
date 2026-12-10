"""Extracted WorkItemsOpsMixin implementation."""

from __future__ import annotations

from .models_authz import *


class WorkItemsOpsMixin:
    def create_work_item(
        self,
        principal: Principal,
        request_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        issue_ref: GitHubIssueRef | None = None,
        kind: Optional[str] = None,
        title: str | None = None,
        summary: str | None = None,
    ) -> WorkItem:
        """Create WorkItem and owner row atomically; no intermediate orphan."""
        title = validate_work_item_text(title, "title", 120)
        summary = validate_work_item_text(summary, "summary", 500)
        normalized_ref = (
            validate_github_issue_ref(issue_ref)
            if issue_ref is not None
            else None
        )
        resolved_kind = (
            kind
            if kind is not None
            else ("development" if normalized_ref is not None else "operational")
        )
        if resolved_kind not in CREATABLE_WORK_ITEM_KINDS:
            raise InvalidWorkItemKind(resolved_kind)
        if resolved_kind == "development" and normalized_ref is None:
            raise InvalidWorkItemKind(
                "development WorkItems require a linked GitHub Issue"
            )
        operation_id = idempotency_key if idempotency_key is not None else request_id
        now = _utc_now()
        work_item_id = "wi_" + str(uuid.uuid4())

        if normalized_ref is None:
            repository_full_name = None
            issue_number = None
            issue_url = None
            github_ref_state = "legacy_unlinked"
        else:
            repository_full_name = normalized_ref.repository_full_name
            issue_number = normalized_ref.issue_number
            issue_url = normalized_ref.issue_url
            github_ref_state = "linked"

        operation_arguments = {
            "github_repository_full_name": repository_full_name,
            "github_issue_number": issue_number,
            "github_issue_url": issue_url,
            "github_ref_state": github_ref_state,
            "kind": resolved_kind,
            "title": title,
            "summary": summary,
        }

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            replay = self._operation_begin(
                conn,
                principal,
                "work_item.create",
                operation_id,
                operation_arguments,
            )
            if replay is not _NO_OPERATION_RECEIPT:
                conn.execute("COMMIT")
                return _work_item_from_receipt(replay)

            # Keep WorkItem and owner creation in this same transaction.
            # Calling the raw store here would open a second SQLite connection
            # while this transaction holds the write lock and would break the
            # no-orphan atomicity guarantee.
            try:
                conn.execute(
                    """
                    INSERT INTO work_items (
                        work_item_id,
                        status,
                        created_at,
                        updated_at,
                        github_repository_full_name,
                        github_issue_number,
                        github_issue_url,
                        github_ref_state,
                        kind,
                        title,
                        summary
                    )
                    VALUES (?, 'active', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        work_item_id,
                        now,
                        now,
                        repository_full_name,
                        issue_number,
                        issue_url,
                        github_ref_state,
                        resolved_kind,
                        title,
                        summary,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                message = str(exc)
                is_issue_duplicate = (
                    normalized_ref is not None
                    and (
                        "ux_work_items_github_issue" in message
                        or (
                            "UNIQUE constraint failed: "
                            "work_items.github_repository_full_name, "
                            "work_items.github_issue_number"
                        ) in message
                    )
                )
                if is_issue_duplicate:
                    raise DuplicateGitHubIssueRef(
                        "GitHub issue already linked: "
                        f"{normalized_ref.repository_full_name}"
                        f"#{normalized_ref.issue_number}"
                    ) from exc
                raise
            conn.execute(
                "INSERT INTO work_item_owners"
                "(work_item_id, tenant_id, owner_principal_id, created_at) "
                "VALUES (?, ?, ?, ?)",
                (work_item_id, principal.tenant_id, principal.principal_id, now),
            )
            self._audit(
                conn, principal, "work_item.create", work_item_id=work_item_id,
                request_id=request_id,
            )
            self._operation_complete(
                conn,
                principal,
                "work_item.create",
                operation_id,
                {
                    "work_item_id": work_item_id,
                    "status": "active",
                    "created_at": now,
                    "updated_at": now,
                    **operation_arguments,
                },
            )
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

        return WorkItem(
            work_item_id,
            "active",
            now,
            now,
            github_issue_ref=normalized_ref,
            github_ref_state=github_ref_state,
            kind=resolved_kind,
            title=title,
            summary=summary,
        )


    def get_work_item(self, principal: Principal, work_item_id: str) -> WorkItem:
        validate_work_item_id(work_item_id)
        conn = self._connect()
        try:
            self._require(conn, principal, work_item_id, "read")
            row = conn.execute(
                "SELECT work_item_id, status, created_at, updated_at, "
                "github_repository_full_name, github_issue_number, "
                "github_issue_url, github_ref_state, kind, title, summary "
                "FROM work_items WHERE work_item_id = ?",
                (work_item_id,),
            ).fetchone()
            if row is None:
                raise NotAuthorized()
            return _row_to_work_item(row)
        finally:
            conn.close()


    def list_work_items(
        self,
        principal: Principal,
        *,
        status: Optional[WorkItemStatus] = None,
        limit: int = DEFAULT_PAGE_SIZE,
        cursor: Optional[str] = None,
        page_size: Optional[int] = None,
    ) -> Page:
        """Keyset-paginated visible WorkItems; legacy limit remains supported."""
        if page_size is not None:
            if limit != DEFAULT_PAGE_SIZE:
                raise AuthorityError("specify either limit or page_size, not both")
            limit = page_size
        limit = _validate_page_size(limit)
        if status is not None and status not in STATUSES:
            raise AuthorityError("unknown WorkItem status")
        decoded = _decode_cursor(cursor, "work_items")
        conn = self._connect()
        try:
            sql = (
                "SELECT w.work_item_id, w.status, w.created_at, w.updated_at, "
                "w.github_repository_full_name, w.github_issue_number, "
                "w.github_issue_url, w.github_ref_state, w.kind, "
                "w.title, w.summary "
                "FROM work_items AS w "
                "JOIN work_item_owners AS o ON o.work_item_id = w.work_item_id "
                "WHERE o.tenant_id = ? AND (o.owner_principal_id = ? OR EXISTS "
                "(SELECT 1 FROM work_item_grants AS g "
                "WHERE g.work_item_id = w.work_item_id "
                "AND g.principal_id = ? AND g.scope = 'read'))"
            )
            params: List[Any] = [
                principal.tenant_id, principal.principal_id, principal.principal_id
            ]
            if status is not None:
                sql += " AND w.status = ?"
                params.append(status)
            if decoded is not None:
                sql += " AND (w.updated_at < ? OR "
                sql += "(w.updated_at = ? AND w.work_item_id > ?))"
                params.extend(
                    [decoded["updated_at"], decoded["updated_at"], decoded["work_item_id"]]
                )
            sql += " ORDER BY w.updated_at DESC, w.work_item_id ASC LIMIT ?"
            params.append(limit + 1)
            rows = conn.execute(sql, params).fetchall()
        finally:
            conn.close()
        has_more = len(rows) > limit
        visible = rows[:limit]
        next_cursor = None
        if has_more and visible:
            last = visible[-1]
            next_cursor = _encode_cursor(
                {
                    "kind": "work_items",
                    "updated_at": last["updated_at"],
                    "work_item_id": last["work_item_id"],
                }
            )
        return Page((_row_to_work_item(row) for row in visible), next_cursor)


    def list_activity(
        self,
        principal: Principal,
        *,
        limit: int = 20,
        include_terminal: bool = False,
    ) -> dict[str, Any]:
        """Return a bounded activity snapshot for WorkItems visible to principal."""
        if type(limit) is not int or not 1 <= limit <= 50:
            raise AuthorityError("activity limit must be in 1..50")
        if type(include_terminal) is not bool:
            raise AuthorityError("include_terminal must be a boolean")

        now = _utc_now()
        conn = self._connect()
        try:
            conn.execute("BEGIN")
            sql = """
                SELECT
                    w.work_item_id, w.kind, w.status, w.title, w.summary,
                    w.github_repository_full_name, w.github_issue_number,
                    w.created_at, w.updated_at,
                    (
                        SELECT json_object(
                            'version', s.spec_version,
                            'objective', s.objective,
                            'scope', s.scope,
                            'priority', s.priority
                        )
                        FROM work_item_specs AS s
                        WHERE s.work_item_id = w.work_item_id
                        ORDER BY s.spec_version DESC
                        LIMIT 1
                    ) AS latest_spec
                FROM work_items AS w
                JOIN work_item_owners AS o
                  ON o.work_item_id = w.work_item_id
                WHERE o.tenant_id = ?
                  AND (
                      o.owner_principal_id = ?
                      OR EXISTS (
                          SELECT 1 FROM work_item_grants AS g
                          WHERE g.work_item_id = w.work_item_id
                            AND g.principal_id = ?
                            AND g.scope = 'read'
                      )
                  )
            """
            params: list[Any] = [
                principal.tenant_id,
                principal.principal_id,
                principal.principal_id,
            ]
            count_sql = """
                SELECT COUNT(*)
                FROM work_items AS w
                JOIN work_item_owners AS o
                  ON o.work_item_id = w.work_item_id
                WHERE o.tenant_id = ?
                  AND (
                      o.owner_principal_id = ?
                      OR EXISTS (
                          SELECT 1 FROM work_item_grants AS g
                          WHERE g.work_item_id = w.work_item_id
                            AND g.principal_id = ?
                            AND g.scope = 'read'
                      )
                  )
            """
            if not include_terminal:
                sql += " AND w.status IN ('active', 'paused')"
                count_sql += " AND w.status IN ('active', 'paused')"
            total_count = conn.execute(count_sql, params).fetchone()[0]
            sql += " ORDER BY w.updated_at DESC, w.work_item_id ASC LIMIT ?"
            visible = conn.execute(sql, (*params, limit)).fetchall()
            visible_ids = [row["work_item_id"] for row in visible]

            links: list[dict[str, Any]] = []
            assignments: list[dict[str, Any]] = []
            total_links = 0
            total_assignments = 0
            if visible_ids:
                placeholders = ",".join("?" for _ in visible_ids)
                total_links = conn.execute(
                    f"""
                    SELECT COUNT(*) FROM session_links
                    WHERE work_item_id IN ({placeholders})
                      AND unlinked_at IS NULL
                    """,
                    visible_ids,
                ).fetchone()[0]
                total_assignments = conn.execute(
                    f"""
                    SELECT COUNT(*) FROM session_assignments
                    WHERE work_item_id IN ({placeholders})
                      AND status = 'active'
                      AND session_id IS NOT NULL
                    """,
                    visible_ids,
                ).fetchone()[0]
                links = [
                    dict(row)
                    for row in conn.execute(
                        f"""
                        SELECT link_id, work_item_id, session_id, linked_at
                        FROM session_links
                        WHERE work_item_id IN ({placeholders})
                          AND unlinked_at IS NULL
                        ORDER BY linked_at DESC, link_id
                        LIMIT 200
                        """,
                        visible_ids,
                    ).fetchall()
                ]
                assignments = [
                    dict(row)
                    for row in conn.execute(
                        f"""
                        SELECT assignment_id, work_item_id, session_id, role, status
                        FROM session_assignments
                        WHERE work_item_id IN ({placeholders})
                          AND status = 'active'
                          AND session_id IS NOT NULL
                        ORDER BY created_at DESC, assignment_id
                        LIMIT 200
                        """,
                        visible_ids,
                    ).fetchall()
                ]
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

        items = []
        for row in visible:
            spec = json.loads(row["latest_spec"]) if row["latest_spec"] else None
            repository = row["github_repository_full_name"]
            issue_number = row["github_issue_number"]
            items.append({
                "work_item_id": row["work_item_id"],
                "kind": row["kind"],
                "status": row["status"],
                "title": row["title"],
                "summary": row["summary"],
                "github_issue_ref": (
                    {
                        "repository_full_name": repository,
                        "issue_number": issue_number,
                    }
                    if repository is not None and issue_number is not None
                    else None
                ),
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
                "spec_state": "present" if spec is not None else "missing",
                "spec": spec,
                "pr_bindings": [],
            })
        return {
            "items": items,
            "links": links,
            "assignments": assignments,
            "omitted_count": max(0, int(total_count) - len(visible)),
            "omitted_links": max(0, int(total_links) - len(links)),
            "omitted_assignments": max(
                0, int(total_assignments) - len(assignments)
            ),
            "as_of": now,
        }


    @staticmethod
    def _validate_set_status_inputs(
        work_item_id: str,
        status: WorkItemStatus | None,
        title: str | None,
        summary: str | None,
    ) -> tuple[str | None, str | None]:
        validate_work_item_id(work_item_id)
        title = validate_work_item_text(title, "title", 120)
        summary = validate_work_item_text(summary, "summary", 500)
        if status is None and title is None and summary is None:
            raise AuthorityError(
                "at least one of status, title, or summary is required"
            )
        if status is not None and status not in STATUSES:
            raise InvalidTransition("unknown status: %r" % (status,))
        if status in TERMINAL_STATUSES:
            raise InvalidTransition(
                "terminal status requires an Owner Acceptance or cancellation operation"
            )
        return title, summary

    @staticmethod
    def _fetch_work_item_receipt_payload(
        conn: sqlite3.Connection, work_item_id: str
    ) -> tuple[Any, dict[str, Any]]:
        stored = conn.execute(
            "SELECT work_item_id, status, created_at, updated_at, "
            "github_repository_full_name, github_issue_number, "
            "github_issue_url, github_ref_state, kind, title, summary "
            "FROM work_items WHERE work_item_id = ?",
            (work_item_id,),
        ).fetchone()
        result = {
            "work_item_id": stored["work_item_id"],
            "status": stored["status"],
            "created_at": stored["created_at"],
            "updated_at": stored["updated_at"],
            "github_repository_full_name": stored["github_repository_full_name"],
            "github_issue_number": stored["github_issue_number"],
            "github_issue_url": stored["github_issue_url"],
            "github_ref_state": stored["github_ref_state"],
            "kind": stored["kind"],
            "title": stored["title"],
            "summary": stored["summary"],
        }
        return stored, result

    def _validate_status_transition(
        self,
        conn: sqlite3.Connection,
        principal: Principal,
        work_item_id: str,
        current: str,
        status: WorkItemStatus | None,
        title: str | None,
        summary: str | None,
    ) -> bool:
        if current in TERMINAL_STATUSES:
            if status is not None and current != status:
                raise InvalidTransition(
                    "terminal work item %s cannot transition to %s"
                    % (work_item_id, status)
                )
            if title is not None or summary is not None:
                raise InvalidTransition(
                    "terminal work item %s cannot be updated" % work_item_id
                )
            return status == current
        if status is not None and current != status:
            if self._has_in_flight_work_item_submit(
                conn, work_item_id, principal.tenant_id, principal.principal_id
            ):
                raise InvalidTransition(
                    "WorkItem status cannot change while a submit Job is unresolved"
                )
            if status not in ALLOWED_TRANSITIONS[current]:
                raise InvalidTransition(
                    "transition %s -> %s is not allowed" % (current, status)
                )
        return False

    def set_status(
        self,
        principal: Principal,
        work_item_id: str,
        status: WorkItemStatus | None = None,
        expected_updated_at: Optional[str] = None,
        request_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        title: str | None = None,
        summary: str | None = None,
    ) -> WorkItem:
        title, summary = self._validate_set_status_inputs(
            work_item_id, status, title, summary
        )
        operation_id = idempotency_key if idempotency_key is not None else request_id
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._require(conn, principal, work_item_id, "write")
            replay = self._operation_begin(
                conn, principal, "work_item.update", operation_id,
                {"work_item_id": work_item_id, "status": status,
                 "title": title, "summary": summary,
                 "expected_updated_at": expected_updated_at},
            )
            if replay is not _NO_OPERATION_RECEIPT:
                conn.execute("COMMIT")
                return _work_item_from_receipt(replay)
            row = conn.execute(
                "SELECT status, updated_at, title, summary "
                "FROM work_items WHERE work_item_id = ?",
                (work_item_id,),
            ).fetchone()
            if row is None:
                raise NotAuthorized()
            if expected_updated_at is not None and row["updated_at"] != expected_updated_at:
                raise AuthorityError("work item has changed; refresh and retry")
            current = row["status"]
            if self._validate_status_transition(
                conn, principal, work_item_id, current, status, title, summary
            ):
                stored, result = self._fetch_work_item_receipt_payload(
                    conn, work_item_id
                )
                self._operation_complete(
                    conn, principal, "work_item.update", operation_id, result
                )
                conn.execute("COMMIT")
                return _row_to_work_item(stored)
            if (
                (status is not None and current != status)
                or (title is not None and title != row["title"])
                or (summary is not None and summary != row["summary"])
            ):
                changed_at = _utc_now()
                conn.execute(
                    """
                    UPDATE work_items
                    SET status = COALESCE(?, status),
                        title = COALESCE(?, title),
                        summary = COALESCE(?, summary),
                        updated_at = ?
                    WHERE work_item_id = ?
                    """,
                    (status, title, summary, changed_at, work_item_id),
                )
            self._audit(
                conn, principal, "work_item.update", work_item_id=work_item_id,
                request_id=request_id,
            )
            stored, result = self._fetch_work_item_receipt_payload(
                conn, work_item_id
            )
            self._operation_complete(
                conn, principal, "work_item.update", operation_id, result
            )
            conn.execute("COMMIT")
            return _row_to_work_item(stored)
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


    @staticmethod
    def _has_in_flight_work_item_submit(
        conn: sqlite3.Connection,
        work_item_id: str,
        tenant_id: str,
        principal_id: str,
    ) -> bool:
        """Fail closed for bound and orphaned submit Jobs in this owner scope.

        Call only while holding the caller's BEGIN IMMEDIATE transaction so
        status changes serialize with submit admission and Job claim. A submit
        Job without its Attempt row is still ambiguous durable evidence and
        must block owner status changes rather than disappear in an INNER JOIN.
        """
        required_tables = {
            "chatgpt_work_item_attempts",
            "chatgpt_jobs",
            "chatgpt_work_item_submit_receipts",
        }
        existing_tables = {
            row["name"]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
            if row["name"] in required_tables
        }
        if not existing_tables:
            return False
        if existing_tables != required_tables:
            raise AuthorityError("ChatGPT submit queue schema is incomplete")

        # These sets are derived from the CREATE TABLE definitions and every
        # column referenced by the two queries below. Validate all dependencies
        # before issuing either state query so partial schemas fail closed.
        required_columns = {
            "chatgpt_work_item_attempts": {
                "attempt_id", "job_id", "work_item_id", "operation",
                "tenant_id", "principal_id", "account", "conversation_id",
            },
            "chatgpt_jobs": {
                "job_id", "tenant_id", "principal_id", "operation",
                "status", "outcome_unknown",
            },
            "chatgpt_work_item_submit_receipts": {
                "job_id", "attempt_id", "work_item_id", "tenant_id",
                "principal_id", "account", "conversation_id",
                "session_link_id", "state",
            },
        }
        for table, required in required_columns.items():
            actual = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(%s)" % table)
            }
            if not required.issubset(actual):
                missing = ", ".join(sorted(required - actual))
                raise AuthorityError(
                    "ChatGPT submit queue schema is incomplete: %s missing %s"
                    % (table, missing)
                )
        # session_links is a pre-existing WorkItemStore dependency used by
        # the receipt identity query; do not let its absence leak as SQL error.
        session_link_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(session_links)")
        }
        if not {"link_id", "session_id", "work_item_id"}.issubset(session_link_columns):
            raise AuthorityError("ChatGPT submit queue schema is incomplete: session_links")
        inconsistent_receipt = conn.execute(
            "SELECT 1 FROM chatgpt_work_item_attempts AS a "
            "JOIN chatgpt_jobs AS j ON j.job_id = a.job_id "
            "LEFT JOIN chatgpt_work_item_submit_receipts AS r "
            "ON r.job_id = j.job_id AND r.attempt_id = a.attempt_id "
            "WHERE a.work_item_id = ? AND a.operation = 'work_item.submit.v1' "
            "AND (r.attempt_id IS NULL OR r.work_item_id != a.work_item_id "
            "OR r.tenant_id != a.tenant_id OR r.principal_id != a.principal_id "
            "OR r.account != a.account OR r.conversation_id != a.conversation_id "
            "OR r.session_link_id IS NULL OR NOT EXISTS ("
            "SELECT 1 FROM session_links s WHERE s.link_id=r.session_link_id "
            "AND s.session_id=a.conversation_id AND s.work_item_id=a.work_item_id)) LIMIT 1",
            (work_item_id,),
        ).fetchone()
        if inconsistent_receipt is not None:
            raise AuthorityError("WorkItem submit receipt is missing or inconsistent")
        return conn.execute(
            "SELECT 1 FROM chatgpt_jobs AS j "
            "LEFT JOIN chatgpt_work_item_attempts AS a ON a.job_id = j.job_id "
            "LEFT JOIN chatgpt_work_item_submit_receipts AS r "
            "ON r.job_id = j.job_id AND r.attempt_id = a.attempt_id "
            "WHERE j.tenant_id = ? AND j.principal_id = ? "
            "AND j.operation = 'work_item.submit.v1' "
            "AND (a.job_id IS NULL OR "
            "(a.work_item_id = ? AND a.operation = 'work_item.submit.v1')) "
            "AND (j.status IN ('queued', 'running') "
            "OR (j.status = 'failed' AND j.outcome_unknown = 1) "
            "OR (a.work_item_id = ? AND r.state IN "
            "('POST_STARTED','EVIDENCE_DURABLE','OUTCOME_UNKNOWN'))) LIMIT 1",
            (tenant_id, principal_id, work_item_id, work_item_id),
        ).fetchone() is not None


    def finish_work_item(
        self,
        principal: Principal,
        work_item_id: str,
        status: str,
        request_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> WorkItem:
        """Complete or cancel a WorkItem as its immutable owner.

        Terminal state, audit, session auto-unlinks, and the optional Events
        outbox row commit in one SQLite transaction. Delegated write grants
        never authorize terminal transitions.
        """
        validate_work_item_id(work_item_id)
        if status not in TERMINAL_STATUSES:
            raise InvalidTransition("terminal status must be completed or cancelled")
        tool_name = "work_item.finish"
        operation_id = idempotency_key if idempotency_key is not None else request_id
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._require_owner(conn, principal, work_item_id)
            replay = self._operation_begin(
                conn, principal, tool_name, operation_id,
                {"work_item_id": work_item_id, "status": status},
            )
            if replay is not _NO_OPERATION_RECEIPT:
                conn.execute("COMMIT")
                return _work_item_from_receipt(replay)
            row = conn.execute(
                "SELECT status FROM work_items WHERE work_item_id = ?",
                (work_item_id,),
            ).fetchone()
            if row is None:
                raise NotAuthorized()
            current = row["status"]
            if current in TERMINAL_STATUSES or status not in ALLOWED_TRANSITIONS[current]:
                raise InvalidTransition("work item cannot transition from %s to %s" % (current, status))
            # WorkItem submit is executed by the in-process ChatGPT queue, but
            # its durable Job rows live in the same SQLite database.  The
            # BEGIN IMMEDIATE above serializes this check with job admission
            # and claim: finishing first makes a later admission fail its
            # active-WorkItem check; admitting/claiming first makes finishing
            # fail here.  Keep this conditional for authority-only databases
            # which do not install the ChatGPT queue schema.
            if self._has_in_flight_work_item_submit(conn, work_item_id, principal.tenant_id, principal.principal_id):
                raise InvalidTransition(
                    "WorkItem cannot finish while a submit Job is unresolved"
                )
            changed_at = _utc_now()
            conn.execute(
                "UPDATE work_items SET status = ?, updated_at = ? WHERE work_item_id = ?",
                (status, changed_at, work_item_id),
            )
            active_links = conn.execute(
                "SELECT link_id, session_id FROM session_links "
                "WHERE work_item_id = ? AND unlinked_at IS NULL "
                "ORDER BY linked_at, link_id",
                (work_item_id,),
            ).fetchall()
            # A WorkItem terminal transition is not a ChatGPT Job terminal
            # transition. Do not manufacture a Job event using work_item_id
            # as job_id; Job events are emitted only by chatgpt_jobs status
            # transitions in the shared database transaction.
            if self._completion_event_publisher is not None:
                owner = conn.execute(
                    "SELECT tenant_id, owner_principal_id FROM work_item_owners WHERE work_item_id = ?",
                    (work_item_id,),
                ).fetchone()
                if owner is None:
                    raise AuthorityError("WorkItem owner is missing")
                self._completion_event_publisher(
                    conn,
                    tenant_id=owner["tenant_id"],
                    principal_id=owner["owner_principal_id"],
                    work_item_id=work_item_id,
                    status=status,
                    completed_at=changed_at,
                    source_conversation_ids=[link["session_id"] for link in active_links],
                )
            for link in active_links:
                changed = conn.execute(
                    "UPDATE session_links SET unlinked_at = ? WHERE link_id = ? AND unlinked_at IS NULL",
                    (changed_at, link["link_id"]),
                ).rowcount
                if changed != 1:
                    raise AuthorityError("active link changed during terminal transition")
                self._audit(
                    conn, principal, "session.auto_unlink_terminal",
                    work_item_id=work_item_id, session_id=link["session_id"],
                    link_id=link["link_id"], request_id=request_id,
                )
            self._audit(
                conn, principal, "work_item.complete" if status == "completed" else "work_item.cancel",
                work_item_id=work_item_id, request_id=request_id,
            )
            stored = conn.execute(
                "SELECT work_item_id, status, created_at, updated_at, "
                "github_repository_full_name, github_issue_number, "
                "github_issue_url, github_ref_state, kind, title, summary "
                "FROM work_items WHERE work_item_id = ?",
                (work_item_id,),
            ).fetchone()
            result = {
                "work_item_id": stored["work_item_id"], "status": stored["status"],
                "created_at": stored["created_at"], "updated_at": stored["updated_at"],
                "github_repository_full_name": stored["github_repository_full_name"],
                "github_issue_number": stored["github_issue_number"],
                "github_issue_url": stored["github_issue_url"],
                "github_ref_state": stored["github_ref_state"],
                "kind": stored["kind"],
                "title": stored["title"],
                "summary": stored["summary"],
            }
            self._operation_complete(conn, principal, tool_name, operation_id, result)
            conn.execute("COMMIT")
            if self._completion_event_notifier is not None:
                try:
                    self._completion_event_notifier()
                except Exception:
                    _LOGGER.exception("dispatcher notification failed after WorkItem commit")
            return _row_to_work_item(stored)
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
