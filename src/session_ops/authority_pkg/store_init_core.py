"""Extracted StoreInitCoreMixin implementation."""

from __future__ import annotations

from .models_authz import *


class StoreInitCoreMixin:
    def __init__(
        self,
        database_path: Path,
        store: Optional[WorkItemStore] = None,
        principal_directory: Optional[PrincipalDirectory] = None,
        completion_event_publisher: Optional[Callable[..., Any]] = None,
        completion_event_notifier: Optional[Callable[[], Any]] = None,
    ) -> None:
        raw_path = str(database_path)
        self.database_path = (
            Path(":memory:")
            if raw_path == ":memory:"
            else Path(os.path.abspath(os.path.expanduser(raw_path)))
        )
        self._store = store or WorkItemStore(self.database_path)
        self._principal_directory = principal_directory or DenyAllPrincipalDirectory()
        self._completion_event_publisher = completion_event_publisher
        self._completion_event_notifier = completion_event_notifier


    def initialize(self) -> None:
        self._store.initialize()
        from src.session_ops import sqlite_security as s
        s.run_with_sqlite_lock_retry(self._initialize_authority_schema)

    def _initialize_authority_schema(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(AUTHZ_DDL)
            initialize_terminal_schema(conn)
            audit_columns = {
                row["name"]
                for row in conn.execute(
                    "PRAGMA table_info(authority_audit_events)"
                ).fetchall()
            }
            if "link_id" not in audit_columns:
                conn.execute(
                    "ALTER TABLE authority_audit_events ADD COLUMN link_id TEXT"
                )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS ix_authority_audit_link "
                "ON authority_audit_events(link_id, action, created_at)"
            )

            # -- Trusted landing evidence identity migration ----------------
            #
            # Keep this migration separate from the terminal-link
            # reconciliation transaction below. It has its own atomic
            # boundary so a failed migration cannot leave a partially
            # upgraded landing-evidence schema.
            #
            # Legacy pending confirmed events without identity cannot be
            # safely attributed to a WorkItem or execution attempt.
            # Preserve them, but downgrade them to non-consumable ambiguous
            # evidence. Never infer an identity from session_links.

            conn.execute("BEGIN IMMEDIATE")
            try:
                def _landing_migration_snapshot():
                    total = conn.execute(
                        "SELECT COUNT(*) FROM authority_landing_events"
                    ).fetchone()[0]

                    distributions = {
                        (row["match"], row["consumed"]): row["count"]
                        for row in conn.execute(
                            "SELECT match, "
                            "CASE WHEN consumed_at IS NULL THEN 0 ELSE 1 END "
                            "AS consumed, COUNT(*) AS count "
                            "FROM authority_landing_events "
                            "GROUP BY match, consumed "
                            "ORDER BY match, consumed"
                        ).fetchall()
                    }

                    events_with_link = conn.execute(
                        "SELECT COUNT(*) FROM authority_landing_events AS e "
                        "WHERE e.consumed_at IS NOT NULL "
                        "AND EXISTS ("
                        "SELECT 1 FROM session_links AS s "
                        "WHERE s.session_id = e.session_id "
                        "AND s.linked_at = e.consumed_at"
                        ")"
                    ).fetchone()[0]

                    links_with_event = conn.execute(
                        "SELECT COUNT(*) FROM session_links AS s "
                        "WHERE EXISTS ("
                        "SELECT 1 FROM authority_landing_events AS e "
                        "WHERE e.session_id = s.session_id "
                        "AND e.consumed_at = s.linked_at"
                        ")"
                    ).fetchone()[0]

                    return {
                        "total": total,
                        "distributions": distributions,
                        "events_with_link": events_with_link,
                        "links_with_event": links_with_event,
                    }

                before = _landing_migration_snapshot()

                landing_columns = {
                    row["name"]
                    for row in conn.execute(
                        "PRAGMA table_info(authority_landing_events)"
                    ).fetchall()
                }

                # Preserve the existing PRAGMA -> ALTER -> CREATE INDEX
                # migration convention. All changes are inside BEGIN IMMEDIATE.
                if "work_item_id" not in landing_columns:
                    conn.execute(
                        "ALTER TABLE authority_landing_events "
                        "ADD COLUMN work_item_id TEXT"
                    )

                if "attempt_id" not in landing_columns:
                    conn.execute(
                        "ALTER TABLE authority_landing_events "
                        "ADD COLUMN attempt_id TEXT"
                    )

                if "rejected_at" not in landing_columns:
                    conn.execute(
                        "ALTER TABLE authority_landing_events "
                        "ADD COLUMN rejected_at TEXT"
                    )

                if "rejection_reason" not in landing_columns:
                    conn.execute(
                        "ALTER TABLE authority_landing_events "
                        "ADD COLUMN rejection_reason TEXT"
                    )

                if "link_id" not in landing_columns:
                    conn.execute(
                        "ALTER TABLE authority_landing_events "
                        "ADD COLUMN link_id TEXT"
                    )

                if "tenant_id" not in landing_columns:
                    conn.execute(
                        "ALTER TABLE authority_landing_events "
                        "ADD COLUMN tenant_id TEXT"
                    )

                if "principal_id" not in landing_columns:
                    conn.execute(
                        "ALTER TABLE authority_landing_events "
                        "ADD COLUMN principal_id TEXT"
                    )

                if "assignment_id" not in landing_columns:
                    conn.execute(
                        "ALTER TABLE authority_landing_events "
                        "ADD COLUMN assignment_id TEXT"
                    )

                if "assignment_generation" not in landing_columns:
                    conn.execute(
                        "ALTER TABLE authority_landing_events "
                        "ADD COLUMN assignment_generation INTEGER"
                    )

                # Backfill the resulting link for historical consumed events
                # only when the old session/work-item/timestamp relationship
                # identifies exactly one SessionLink. Ambiguous history is
                # preserved and startup fails closed rather than guessing.
                ambiguous_consumed_links = conn.execute(
                    "SELECT COUNT(*) FROM authority_landing_events AS e "
                    "WHERE e.link_id IS NULL AND e.consumed_at IS NOT NULL AND ("
                    "SELECT COUNT(*) FROM session_links AS s "
                    "WHERE s.session_id = e.session_id "
                    "AND s.work_item_id = e.work_item_id "
                    "AND s.linked_at = e.consumed_at) > 1"
                ).fetchone()[0]
                if ambiguous_consumed_links:
                    raise AuthorityError(
                        "consumed landing evidence maps to multiple SessionLinks"
                    )

                conn.execute(
                    "UPDATE authority_landing_events AS e "
                    "SET link_id = (SELECT s.link_id FROM session_links AS s "
                    "WHERE s.session_id = e.session_id "
                    "AND s.work_item_id = e.work_item_id "
                    "AND s.linked_at = e.consumed_at LIMIT 1) "
                    "WHERE e.consumed_at IS NOT NULL AND e.link_id IS NULL "
                    "AND EXISTS (SELECT 1 FROM session_links AS s "
                    "WHERE s.session_id = e.session_id "
                    "AND s.work_item_id = e.work_item_id "
                    "AND s.linked_at = e.consumed_at)"
                )

                orphaned_consumed_links = conn.execute(
                    "SELECT COUNT(*) FROM authority_landing_events "
                    "WHERE consumed_at IS NOT NULL AND link_id IS NULL"
                ).fetchone()[0]
                if orphaned_consumed_links:
                    raise AuthorityError(
                        "landing migration found %d consumed records without a SessionLink ID"
                        % orphaned_consumed_links
                    )

                invalid_link_references = conn.execute(
                    "SELECT COUNT(*) FROM authority_landing_events AS e "
                    "WHERE e.link_id IS NOT NULL AND NOT EXISTS ("
                    "SELECT 1 FROM session_links AS s "
                    "WHERE s.link_id = e.link_id "
                    "AND s.session_id = e.session_id "
                    "AND s.work_item_id = e.work_item_id) "
                    "OR (e.link_id IS NOT NULL AND e.consumed_at IS NULL)"
                ).fetchone()[0]
                if invalid_link_references:
                    raise AuthorityError(
                        "landing receipt contains a mismatched SessionLink ID"
                    )

                # Reject malformed partial identities rather than guessing
                # which side of an identity pair is authoritative.
                malformed_identity = conn.execute(
                    "SELECT COUNT(*) FROM authority_landing_events "
                    "WHERE (work_item_id IS NULL AND attempt_id IS NOT NULL) "
                    "OR (work_item_id IS NOT NULL AND attempt_id IS NULL) "
                    "OR (work_item_id IS NOT NULL "
                    "AND length(trim(work_item_id)) = 0) "
                    "OR (attempt_id IS NOT NULL "
                    "AND length(trim(attempt_id)) = 0)"
                ).fetchone()[0]

                if malformed_identity:
                    raise AuthorityError(
                        "landing evidence contains a partial or malformed identity"
                    )

                malformed_state = conn.execute(
                    "SELECT COUNT(*) FROM authority_landing_events "
                    "WHERE (consumed_at IS NOT NULL AND rejected_at IS NOT NULL) "
                    "OR (rejected_at IS NULL AND rejection_reason IS NOT NULL) "
                    "OR (rejected_at IS NOT NULL "
                    "AND (rejection_reason IS NULL "
                    "OR length(trim(rejection_reason)) = 0)) "
                    "OR (link_id IS NOT NULL AND consumed_at IS NULL) "
                    "OR (link_id IS NOT NULL AND rejected_at IS NOT NULL)"
                ).fetchone()[0]

                if malformed_state:
                    raise AuthorityError(
                        "landing evidence contains an inconsistent consumption state"
                    )

                malformed_v2_binding = conn.execute(
                    "SELECT COUNT(*) FROM authority_landing_events "
                    "WHERE NOT ("
                    "    tenant_id IS NULL "
                    "    AND principal_id IS NULL "
                    "    AND assignment_id IS NULL "
                    "    AND assignment_generation IS NULL"
                    ") "
                    "AND NOT ("
                    "    tenant_id IS NOT NULL "
                    "    AND length(trim(tenant_id)) > 0 "
                    "    AND principal_id IS NOT NULL "
                    "    AND length(trim(principal_id)) > 0 "
                    "    AND assignment_id IS NOT NULL "
                    "    AND length(trim(assignment_id)) > 0 "
                    "    AND assignment_generation IS NOT NULL "
                    "    AND typeof(assignment_generation) = 'integer' "
                    "    AND assignment_generation > 0"
                    ")"
                ).fetchone()[0]

                if malformed_v2_binding:
                    raise AuthorityError(
                        "landing evidence contains a partial or malformed "
                        "v2 assignment binding"
                    )

                # Count and downgrade only legacy-format pending confirmed
                # events. Identity-bearing events created by the new
                # producer are never modified by subsequent initialization.
                legacy_pending_count = conn.execute(
                    "SELECT COUNT(*) FROM authority_landing_events "
                    "WHERE work_item_id IS NULL "
                    "AND attempt_id IS NULL "
                    "AND consumed_at IS NULL "
                    "AND rejected_at IS NULL "
                    "AND match = 'confirmed'"
                ).fetchone()[0]

                changed = conn.execute(
                    "UPDATE authority_landing_events "
                    "SET match = 'ambiguous', evidence_complete = 0 "
                    "WHERE work_item_id IS NULL "
                    "AND attempt_id IS NULL "
                    "AND consumed_at IS NULL "
                    "AND rejected_at IS NULL "
                    "AND match = 'confirmed'"
                ).rowcount

                if changed != legacy_pending_count:
                    raise AuthorityError(
                        "landing evidence migration changed an unexpected row count"
                    )

                remaining_legacy_pending = conn.execute(
                    "SELECT COUNT(*) FROM authority_landing_events "
                    "WHERE work_item_id IS NULL "
                    "AND attempt_id IS NULL "
                    "AND consumed_at IS NULL "
                    "AND rejected_at IS NULL "
                    "AND match = 'confirmed'"
                ).fetchone()[0]

                if remaining_legacy_pending:
                    raise AuthorityError(
                        "legacy pending confirmed landing evidence remains"
                    )

                # Use a new index name: an existing database may already
                # have ix_authority_landing_pending with the old definition.
                # Do not DROP or rebuild the existing index.
                duplicate_attempts = conn.execute(
                    "SELECT COUNT(*) FROM ("
                    "SELECT work_item_id, attempt_id "
                    "FROM authority_landing_events "
                    "WHERE work_item_id IS NOT NULL AND attempt_id IS NOT NULL "
                    "GROUP BY work_item_id, attempt_id HAVING COUNT(*) > 1)"
                ).fetchone()[0]
                if duplicate_attempts:
                    raise AuthorityError(
                        "duplicate landing rows exist for one WorkItem Attempt; "
                        "manual reconciliation is required before enabling Attempt uniqueness"
                    )

                conn.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS "
                    "ux_authority_landing_attempt_identity "
                    "ON authority_landing_events(work_item_id, attempt_id) "
                    "WHERE work_item_id IS NOT NULL AND attempt_id IS NOT NULL"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS "
                    "ix_authority_landing_pending_identity "
                    "ON authority_landing_events("
                    "work_item_id, attempt_id, session_id, "
                    "consumed_at, rejected_at, created_at, event_id)"
                )

                after = _landing_migration_snapshot()

                # Total event count must never change.
                if after["total"] != before["total"]:
                    raise AuthorityError(
                        "landing evidence migration changed total event count"
                    )

                # The only permitted distribution change is:
                # pending confirmed -> pending ambiguous.
                expected_distributions = dict(before["distributions"])

                if legacy_pending_count:
                    confirmed_key = ("confirmed", 0)
                    ambiguous_key = ("ambiguous", 0)

                    expected_distributions[confirmed_key] = (
                        expected_distributions.get(confirmed_key, 0)
                        - legacy_pending_count
                    )
                    expected_distributions[ambiguous_key] = (
                        expected_distributions.get(ambiguous_key, 0)
                        + legacy_pending_count
                    )

                    if expected_distributions.get(confirmed_key) == 0:
                        expected_distributions.pop(confirmed_key)

                if after["distributions"] != expected_distributions:
                    raise AuthorityError(
                        "landing evidence migration changed unexpected match/consumption distribution"
                    )

                # Historical consumed-event <-> session-link relationships
                # must remain unchanged. In particular, consumed_at and
                # historical linked_at values must not be rewritten.
                if (
                    after["events_with_link"] != before["events_with_link"]
                    or after["links_with_event"] != before["links_with_event"]
                ):
                    raise AuthorityError(
                        "landing evidence migration changed historical session-link correspondence"
                    )

                # Verify the legacy downgrade did not accidentally populate
                # identity or rejection metadata.
                invalid_legacy_rows = conn.execute(
                    "SELECT COUNT(*) FROM authority_landing_events "
                    "WHERE match = 'ambiguous' "
                    "AND evidence_complete = 0 "
                    "AND work_item_id IS NULL "
                    "AND attempt_id IS NULL "
                    "AND consumed_at IS NULL "
                    "AND rejected_at IS NULL "
                    "AND rejection_reason IS NULL"
                ).fetchone()[0]

                if invalid_legacy_rows < legacy_pending_count:
                    raise AuthorityError(
                        "landing evidence migration failed legacy-row verification"
                    )

                conn.execute("COMMIT")

            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            conn.execute("BEGIN IMMEDIATE")
            stale_links = conn.execute(
                "SELECT s.link_id, s.session_id, s.work_item_id "
                "FROM session_links AS s "
                "JOIN work_items AS w ON w.work_item_id = s.work_item_id "
                "WHERE w.status IN ('completed', 'cancelled') "
                "AND s.unlinked_at IS NULL "
                "ORDER BY s.work_item_id, s.linked_at, s.link_id"
            ).fetchall()
            for link in stale_links:
                changed_at = _utc_now()
                changed = conn.execute(
                    "UPDATE session_links SET unlinked_at = ? "
                    "WHERE link_id = ? AND unlinked_at IS NULL",
                    (changed_at, link["link_id"]),
                ).rowcount
                if changed != 1:
                    raise AuthorityError(
                        "active link changed during terminal-link reconciliation"
                    )
                self._audit(
                    conn,
                    Principal("system", "system:terminal-link-reconciler"),
                    "session.auto_unlink_terminal",
                    work_item_id=link["work_item_id"],
                    session_id=link["session_id"],
                    link_id=link["link_id"],
                    request_id="terminal-link-backfill",
                )
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


    def _connect(self) -> sqlite3.Connection:
        prepare_private_sqlite_path(self.database_path)
        from src.session_ops import sqlite_security as s
        conn = sqlite3.connect(
            str(self.database_path),
            isolation_level=None,
            timeout=s.sqlite_connect_timeout_seconds(),
        )
        try:
            conn.row_factory = sqlite3.Row
            s.apply_sqlite_connection_pragmas(conn)
            secure_sqlite_artifacts(self.database_path)
            return conn
        except BaseException:
            conn.close()
            raise


    def connection_factory(self):
        """Return a callable that opens a configured connection for background workers."""
        return self._connect


    def audit_orphans(self) -> OrphanReport:
        """Report pre-existing WorkItems with no owner; never deletes or repairs."""
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT w.work_item_id FROM work_items AS w "
                "LEFT JOIN work_item_owners AS o "
                "ON o.work_item_id = w.work_item_id "
                "WHERE o.work_item_id IS NULL ORDER BY w.work_item_id"
            ).fetchall()
            return OrphanReport(tuple(row["work_item_id"] for row in rows))
        finally:
            conn.close()


    def _audit(
        self,
        conn: sqlite3.Connection,
        principal: Principal,
        action: str,
        work_item_id: Optional[str] = None,
        session_id: Optional[str] = None,
        link_id: Optional[str] = None,
        target_principal_id: Optional[str] = None,
        scope: Optional[str] = None,
        request_id: Optional[str] = None,
    ) -> None:
        conn.execute(
            "INSERT INTO authority_audit_events "
            "(audit_id, tenant_id, principal_id, action, work_item_id, "
            "session_id, link_id, target_principal_id, scope, outcome, request_id, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'success', ?, ?)",
            (
                "ae_" + str(uuid.uuid4()),
                principal.tenant_id,
                principal.principal_id,
                action,
                work_item_id,
                session_id,
                link_id,
                target_principal_id,
                scope,
                request_id,
                _utc_now(),
            ),
        )


    @staticmethod
    def _operation_begin(
        conn: sqlite3.Connection,
        principal: Principal,
        tool_name: str,
        idempotency_key: Optional[str],
        arguments: Dict[str, Any],
    ) -> Any:
        """Reserve or replay a receipt inside the domain mutation transaction."""
        if idempotency_key is None:
            return _NO_OPERATION_RECEIPT
        if (
            not isinstance(idempotency_key, str)
            or not idempotency_key
            or len(idempotency_key) > 256
        ):
            raise AuthorityError("operation idempotency_key must be 1..256 characters")
        canonical = json.dumps(
            arguments, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        row = conn.execute(
            "SELECT argument_digest, state, result_json "
            "FROM authority_operation_receipts "
            "WHERE tenant_id = ? AND principal_id = ? AND tool_name = ? AND request_id = ?",
            (principal.tenant_id, principal.principal_id, tool_name, idempotency_key),
        ).fetchone()
        if row is not None:
            if row["argument_digest"] != digest:
                raise AuthorityError(
                    "operation idempotency_key conflicts with a different argument payload"
                )
            if row["state"] != "completed" or row["result_json"] is None:
                raise AuthorityError(
                    "operation outcome is indeterminate; reconciliation is required"
                )
            return json.loads(row["result_json"])
        conn.execute(
            "INSERT INTO authority_operation_receipts "
            "(tenant_id, principal_id, tool_name, request_id, argument_digest, "
            "state, result_json, created_at, completed_at) "
            "VALUES (?, ?, ?, ?, ?, 'in_progress', NULL, ?, NULL)",
            (
                principal.tenant_id, principal.principal_id, tool_name,
                idempotency_key, digest, _utc_now(),
            ),
        )
        return _NO_OPERATION_RECEIPT


    @staticmethod
    def _operation_complete(
        conn: sqlite3.Connection,
        principal: Principal,
        tool_name: str,
        idempotency_key: Optional[str],
        result: Any,
    ) -> None:
        if idempotency_key is None:
            return
        encoded = json.dumps(
            result, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        changed = conn.execute(
            "UPDATE authority_operation_receipts "
            "SET state = 'completed', result_json = ?, completed_at = ? "
            "WHERE tenant_id = ? AND principal_id = ? AND tool_name = ? "
            "AND request_id = ? AND state = 'in_progress'",
            (
                encoded, _utc_now(), principal.tenant_id, principal.principal_id,
                tool_name, idempotency_key,
            ),
        ).rowcount
        if changed != 1:
            raise AuthorityError("operation receipt could not be completed atomically")


    def list_audit_events(self, work_item_id: str) -> List[Dict[str, Any]]:
        """Administrative/test inspection helper; not intended as a remote tool."""
        validate_work_item_id(work_item_id)
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT audit_id, tenant_id, principal_id, action, work_item_id, "
                "session_id, link_id, target_principal_id, scope, outcome, request_id, created_at "
                "FROM authority_audit_events WHERE work_item_id = ? "
                "ORDER BY created_at, audit_id",
                (work_item_id,),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()


    def _require(
        self,
        conn: sqlite3.Connection,
        principal: Principal,
        work_item_id: str,
        scope: Scope,
    ) -> None:
        row = conn.execute(
            "SELECT o.tenant_id, o.owner_principal_id "
            "FROM work_item_owners AS o "
            "JOIN work_items AS w ON w.work_item_id = o.work_item_id "
            "WHERE o.work_item_id = ?",
            (work_item_id,),
        ).fetchone()
        if row is None or row["tenant_id"] != principal.tenant_id:
            raise NotAuthorized()
        if row["owner_principal_id"] == principal.principal_id:
            return
        grant = conn.execute(
            "SELECT 1 FROM work_item_grants "
            "WHERE work_item_id = ? AND principal_id = ? AND scope = ?",
            (work_item_id, principal.principal_id, scope),
        ).fetchone()
        if grant is None:
            raise NotAuthorized()


    def _require_owner(
        self, conn: sqlite3.Connection, principal: Principal, work_item_id: str
    ) -> None:
        row = conn.execute(
            "SELECT tenant_id, owner_principal_id FROM work_item_owners "
            "WHERE work_item_id = ?",
            (work_item_id,),
        ).fetchone()
        if (
            row is None
            or row["tenant_id"] != principal.tenant_id
            or row["owner_principal_id"] != principal.principal_id
        ):
            raise NotAuthorized()


    def require_owner(self, principal: Principal, work_item_id: str) -> None:
        """Require the immutable owner identity for an owner-only operation."""
        validate_work_item_id(work_item_id)
        conn = self._connect()
        try:
            self._require_owner(conn, principal, work_item_id)
        finally:
            conn.close()


    def _resolve_grant_target(self, principal: Principal, target: str) -> PrincipalRecord:
        _validate_principal_id(target, "target_principal_id")
        try:
            record = self._principal_directory.resolve(target)
        except Exception as exc:
            raise PrincipalDirectoryUnavailable("principal directory lookup failed") from exc
        if (
            record is None
            or not record.enabled
            or record.principal_id != target
            or record.tenant_id != principal.tenant_id
        ):
            raise InvalidPrincipal("grant target is unknown, disabled, or outside tenant")
        return record
