"""Extracted SpecsAcceptanceOpsMixin implementation."""

from __future__ import annotations

from .models_authz import *


def _validate_positive_int(value: Any, field_name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise AuthorityError(f"{field_name} must be a positive integer")


def _validate_spec_text_and_lists(
    objective: str,
    scope: str,
    knowledge_commit: str,
    non_goals: Sequence[str],
    acceptance_criteria: Sequence[str],
) -> None:
    for field_name, value in (
        ("objective", objective),
        ("scope", scope),
        ("knowledge_commit", knowledge_commit),
    ):
        if not isinstance(value, str) or not value.strip():
            raise AuthorityError(f"{field_name} must be a non-empty string")
    if not isinstance(non_goals, Sequence) or isinstance(non_goals, (str, bytes)):
        raise AuthorityError("non_goals must be a sequence of strings")
    if any(not isinstance(item, str) for item in non_goals):
        raise AuthorityError("non_goals must contain only strings")
    if (
        not isinstance(acceptance_criteria, Sequence)
        or isinstance(acceptance_criteria, (str, bytes))
        or not acceptance_criteria
        or any(
            not isinstance(item, str) or not item.strip()
            for item in acceptance_criteria
        )
    ):
        raise AuthorityError(
            "acceptance_criteria must contain non-empty strings"
        )


def _validate_spec_metadata_and_deps(
    work_item_id: str,
    priority: str,
    schema_version: int,
    knowledge_digest: str,
    source_issue_digest: Optional[str],
    dependency_work_item_ids: Sequence[str],
) -> Tuple[str, ...]:
    if priority not in SPEC_PRIORITIES:
        raise AuthorityError("unknown WorkItemSpec priority")
    _validate_positive_int(schema_version, "schema_version")
    if not isinstance(knowledge_digest, str) or not SHA256_HEX_RE.fullmatch(
        knowledge_digest
    ):
        raise AuthorityError("knowledge_digest must be 64 lowercase hex characters")
    if source_issue_digest is not None and (
        not isinstance(source_issue_digest, str)
        or not SHA256_HEX_RE.fullmatch(source_issue_digest)
    ):
        raise AuthorityError(
            "source_issue_digest must be 64 lowercase hex characters"
        )
    if not isinstance(dependency_work_item_ids, Sequence) or isinstance(
        dependency_work_item_ids, (str, bytes)
    ):
        raise AuthorityError("dependency_work_item_ids must be a sequence")
    dependencies = tuple(dependency_work_item_ids)
    for dependency_id in dependencies:
        validate_work_item_id(dependency_id)
    if len(dependencies) != len(set(dependencies)):
        raise AuthorityError("duplicate WorkItem dependencies are not allowed")
    if work_item_id in dependencies:
        raise InvalidTransition("WorkItem cannot depend on itself")
    return dependencies


def _spec_from_payload(payload: Mapping[str, Any]) -> WorkItemSpec:
    data = dict(payload)
    data["non_goals"] = tuple(data["non_goals"])
    data["acceptance_criteria"] = tuple(data["acceptance_criteria"])
    data["dependency_work_item_ids"] = tuple(data["dependency_work_item_ids"])
    return WorkItemSpec(**data)


def _validate_spec_dependencies_in_tx(
    conn: Any,
    principal: Principal,
    work_item_id: str,
    dependencies: Tuple[str, ...],
) -> None:
    for dependency_id in dependencies:
        owner = conn.execute(
            "SELECT 1 FROM work_item_owners "
            "WHERE work_item_id = ? AND tenant_id = ?",
            (dependency_id, principal.tenant_id),
        ).fetchone()
        if owner is None:
            raise NotAuthorized()

    pending = list(dependencies)
    visited = set()
    while pending:
        node_id = pending.pop(0)
        if node_id in visited:
            continue
        visited.add(node_id)
        if node_id == work_item_id:
            raise InvalidTransition("WorkItem dependency cycle detected")
        latest = conn.execute(
            "SELECT spec_id FROM work_item_specs "
            "WHERE work_item_id = ? "
            "ORDER BY spec_version DESC LIMIT 1",
            (node_id,),
        ).fetchone()
        if latest is None:
            continue
        edges = conn.execute(
            "SELECT dependency_work_item_id "
            "FROM work_item_spec_dependencies WHERE spec_id = ?",
            (latest["spec_id"],),
        ).fetchall()
        pending.extend(edge["dependency_work_item_id"] for edge in edges)


def _validate_accept_inputs(
    work_item_id: str,
    spec_version: int,
    worker_assignment_id: str,
    reviewer_assignment_id: str,
    accepted_head_sha: str,
    evidence_refs: Sequence[str],
) -> Tuple[str, ...]:
    validate_work_item_id(work_item_id)
    _validate_positive_int(spec_version, "spec_version")
    validate_assignment_id(worker_assignment_id)
    validate_assignment_id(reviewer_assignment_id)
    if worker_assignment_id == reviewer_assignment_id:
        raise InvalidTransition("worker and reviewer assignments must differ")
    if not isinstance(accepted_head_sha, str) or not GIT_SHA_RE.fullmatch(
        accepted_head_sha
    ):
        raise AuthorityError("accepted_head_sha must be 40 lowercase hex characters")
    if (
        not isinstance(evidence_refs, Sequence)
        or isinstance(evidence_refs, (str, bytes))
        or not 1 <= len(evidence_refs) <= 64
        or any(not isinstance(ref, str) or not ref.strip() for ref in evidence_refs)
    ):
        raise AuthorityError("evidence_refs must contain 1 to 64 non-empty strings")
    return tuple(evidence_refs)


def _require_accepted_dependencies(conn: Any, spec_id: str) -> None:
    dependencies = conn.execute(
        "SELECT dependency_work_item_id "
        "FROM work_item_spec_dependencies WHERE spec_id = ?",
        (spec_id,),
    ).fetchall()
    for dependency in dependencies:
        dependency_id = dependency["dependency_work_item_id"]
        dependency_item = conn.execute(
            "SELECT status FROM work_items WHERE work_item_id = ?",
            (dependency_id,),
        ).fetchone()
        dependency_spec = conn.execute(
            "SELECT spec_version FROM work_item_specs "
            "WHERE work_item_id = ? "
            "ORDER BY spec_version DESC LIMIT 1",
            (dependency_id,),
        ).fetchone()
        dependency_acceptance = conn.execute(
            "SELECT spec_version FROM work_item_acceptances "
            "WHERE work_item_id = ?",
            (dependency_id,),
        ).fetchone()
        if (
            dependency_item is None
            or dependency_item["status"] != "completed"
            or dependency_spec is None
            or dependency_acceptance is None
            or dependency_acceptance["spec_version"]
            != dependency_spec["spec_version"]
        ):
            raise InvalidTransition(
                "hard dependency lacks Acceptance for its latest Spec version"
            )


def _require_distinct_active_assignments(
    conn: Any,
    tenant_id: str,
    work_item_id: str,
    worker_assignment_id: str,
    reviewer_assignment_id: str,
) -> None:
    worker = conn.execute(
        "SELECT * FROM session_assignments "
        "WHERE assignment_id = ? AND tenant_id = ? AND work_item_id = ? "
        "AND status = 'active' AND role = 'worker'",
        (worker_assignment_id, tenant_id, work_item_id),
    ).fetchone()
    reviewer = conn.execute(
        "SELECT * FROM session_assignments "
        "WHERE assignment_id = ? AND tenant_id = ? AND work_item_id = ? "
        "AND status = 'active' AND role = 'reviewer'",
        (reviewer_assignment_id, tenant_id, work_item_id),
    ).fetchone()
    if (
        worker is None
        or reviewer is None
        or worker["session_id"] is None
        or worker["link_id"] is None
        or reviewer["session_id"] is None
        or reviewer["link_id"] is None
        or worker["session_id"] == reviewer["session_id"]
    ):
        raise InvalidTransition(
            "acceptance requires distinct active worker and reviewer sessions"
        )


class SpecsAcceptanceOpsMixin:
    def create_work_item_spec(
        self,
        principal: Principal,
        work_item_id: str,
        *,
        objective: str,
        scope: str,
        non_goals: Sequence[str],
        acceptance_criteria: Sequence[str],
        priority: str,
        dependency_work_item_ids: Sequence[str] = (),
        schema_version: int = 1,
        source_issue_updated_at: Optional[str] = None,
        source_issue_digest: Optional[str] = None,
        knowledge_commit: str,
        knowledge_digest: str,
        request_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> WorkItemSpec:
        validate_work_item_id(work_item_id)
        _validate_spec_text_and_lists(
            objective, scope, knowledge_commit, non_goals, acceptance_criteria
        )
        dependencies = _validate_spec_metadata_and_deps(
            work_item_id,
            priority,
            schema_version,
            knowledge_digest,
            source_issue_digest,
            dependency_work_item_ids,
        )

        operation_id = (
            idempotency_key if idempotency_key is not None else request_id
        )
        arguments = {
            "work_item_id": work_item_id,
            "objective": objective,
            "scope": scope,
            "non_goals": list(non_goals),
            "acceptance_criteria": list(acceptance_criteria),
            "priority": priority,
            "dependency_work_item_ids": list(dependencies),
            "schema_version": schema_version,
            "source_issue_updated_at": source_issue_updated_at,
            "source_issue_digest": source_issue_digest,
            "knowledge_commit": knowledge_commit,
            "knowledge_digest": knowledge_digest,
        }
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._require_owner(conn, principal, work_item_id)
            replay = self._operation_begin(
                conn,
                principal,
                "work_item.spec.create",
                operation_id,
                arguments,
            )
            if replay is not _NO_OPERATION_RECEIPT:
                conn.execute("COMMIT")
                return _spec_from_payload(replay)

            item = conn.execute(
                "SELECT status FROM work_items WHERE work_item_id = ?",
                (work_item_id,),
            ).fetchone()
            if item is None:
                raise NotAuthorized()
            if item["status"] in TERMINAL_STATUSES:
                raise InvalidTransition("cannot create a Spec for a terminal WorkItem")

            _validate_spec_dependencies_in_tx(
                conn, principal, work_item_id, dependencies
            )

            version_row = conn.execute(
                "SELECT COALESCE(MAX(spec_version), 0) + 1 AS next_version "
                "FROM work_item_specs WHERE work_item_id = ?",
                (work_item_id,),
            ).fetchone()
            spec_version = version_row["next_version"]
            spec_id = "spec_" + str(uuid.uuid4())
            created_at = _utc_now()
            non_goals_json = json.dumps(list(non_goals), separators=(",", ":"))
            criteria_json = json.dumps(
                list(acceptance_criteria), separators=(",", ":")
            )
            dependencies_json = json.dumps(list(dependencies), separators=(",", ":"))
            conn.execute(
                """
                INSERT INTO work_item_specs (
                    spec_id, tenant_id, work_item_id, spec_version,
                    objective, scope, non_goals, acceptance_criteria,
                    priority, dependency_work_item_ids, schema_version,
                    source_issue_updated_at, source_issue_digest,
                    knowledge_commit, knowledge_digest,
                    created_by_principal_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    spec_id,
                    principal.tenant_id,
                    work_item_id,
                    spec_version,
                    objective,
                    scope,
                    non_goals_json,
                    criteria_json,
                    priority,
                    dependencies_json,
                    schema_version,
                    source_issue_updated_at,
                    source_issue_digest,
                    knowledge_commit,
                    knowledge_digest,
                    principal.principal_id,
                    created_at,
                ),
            )
            conn.executemany(
                """
                INSERT INTO work_item_spec_dependencies (
                    spec_id, work_item_id, dependency_work_item_id
                ) VALUES (?, ?, ?)
                """,
                [
                    (spec_id, work_item_id, dependency_id)
                    for dependency_id in dependencies
                ],
            )
            result = {
                "spec_id": spec_id,
                "tenant_id": principal.tenant_id,
                "work_item_id": work_item_id,
                "spec_version": spec_version,
                "objective": objective,
                "scope": scope,
                "non_goals": list(non_goals),
                "acceptance_criteria": list(acceptance_criteria),
                "priority": priority,
                "dependency_work_item_ids": list(dependencies),
                "schema_version": schema_version,
                "source_issue_updated_at": source_issue_updated_at,
                "source_issue_digest": source_issue_digest,
                "knowledge_commit": knowledge_commit,
                "knowledge_digest": knowledge_digest,
                "created_by_principal_id": principal.principal_id,
                "created_at": created_at,
            }
            self._audit(
                conn,
                principal,
                "work_item.spec.create",
                work_item_id=work_item_id,
                request_id=request_id,
            )
            self._operation_complete(
                conn,
                principal,
                "work_item.spec.create",
                operation_id,
                result,
            )
            conn.execute("COMMIT")
            return _spec_from_payload(result)
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


    def get_work_item_spec(
        self,
        principal: Principal,
        work_item_id: str,
        *,
        spec_version: Optional[int] = None,
    ) -> WorkItemSpec:
        validate_work_item_id(work_item_id)
        if spec_version is not None:
            _validate_positive_int(spec_version, "spec_version")
        conn = self._connect()
        try:
            self._require(conn, principal, work_item_id, "read")
            if spec_version is None:
                row = conn.execute(
                    "SELECT * FROM work_item_specs WHERE work_item_id = ? "
                    "ORDER BY spec_version DESC LIMIT 1",
                    (work_item_id,),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM work_item_specs "
                    "WHERE work_item_id = ? AND spec_version = ?",
                    (work_item_id, spec_version),
                ).fetchone()
            if row is None:
                raise NotAuthorized()
            return _row_to_spec(row)
        finally:
            conn.close()


    def list_work_item_specs(
        self, principal: Principal, work_item_id: str
    ) -> List[WorkItemSpec]:
        validate_work_item_id(work_item_id)
        conn = self._connect()
        try:
            self._require(conn, principal, work_item_id, "read")
            rows = conn.execute(
                "SELECT * FROM work_item_specs WHERE work_item_id = ? "
                "ORDER BY spec_version ASC",
                (work_item_id,),
            ).fetchall()
            return [_row_to_spec(row) for row in rows]
        finally:
            conn.close()


    def accept_work_item(
        self,
        principal: Principal,
        work_item_id: str,
        *,
        spec_version: int,
        worker_assignment_id: str,
        reviewer_assignment_id: str,
        accepted_head_sha: str,
        evidence_refs: Sequence[str],
        expected_updated_at: Optional[str] = None,
        request_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        evidence = _validate_accept_inputs(
            work_item_id,
            spec_version,
            worker_assignment_id,
            reviewer_assignment_id,
            accepted_head_sha,
            evidence_refs,
        )
        operation_id = (
            idempotency_key if idempotency_key is not None else request_id
        )
        arguments = {
            "work_item_id": work_item_id,
            "spec_version": spec_version,
            "worker_assignment_id": worker_assignment_id,
            "reviewer_assignment_id": reviewer_assignment_id,
            "accepted_head_sha": accepted_head_sha,
            "evidence_refs": list(evidence),
            "expected_updated_at": expected_updated_at,
        }
        conn = self._connect()
        notify_after_commit = False
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._require_owner(conn, principal, work_item_id)
            replay = self._operation_begin(
                conn,
                principal,
                "work_item.accept",
                operation_id,
                arguments,
            )
            if replay is not _NO_OPERATION_RECEIPT:
                conn.execute("COMMIT")
                return replay

            stored = conn.execute(
                "SELECT work_item_id, status, created_at, updated_at, "
                "github_repository_full_name, github_issue_number, "
                "github_issue_url, github_ref_state, kind "
                "FROM work_items WHERE work_item_id = ?",
                (work_item_id,),
            ).fetchone()
            if stored is None:
                raise NotAuthorized()
            if stored["status"] in TERMINAL_STATUSES:
                raise InvalidTransition("terminal WorkItems cannot be accepted")
            if (
                expected_updated_at is not None
                and stored["updated_at"] != expected_updated_at
            ):
                raise AuthorityError("work item has changed; refresh and retry")
            if self._has_in_flight_work_item_submit(
                conn,
                work_item_id,
                principal.tenant_id,
                principal.principal_id,
            ):
                raise InvalidTransition(
                    "WorkItem has an in-flight submission and cannot be accepted"
                )

            spec = conn.execute(
                "SELECT spec_id, spec_version FROM work_item_specs "
                "WHERE work_item_id = ? ORDER BY spec_version DESC LIMIT 1",
                (work_item_id,),
            ).fetchone()
            if spec is None or spec["spec_version"] != spec_version:
                raise InvalidTransition(
                    "Acceptance must target the latest WorkItemSpec version"
                )

            _require_accepted_dependencies(conn, spec["spec_id"])
            _require_distinct_active_assignments(
                conn,
                principal.tenant_id,
                work_item_id,
                worker_assignment_id,
                reviewer_assignment_id,
            )

            acceptance_id = "acc_" + str(uuid.uuid4())
            accepted_at = _utc_now()
            evidence_json = json.dumps(list(evidence), separators=(",", ":"))
            conn.execute(
                """
                INSERT INTO work_item_acceptances (
                    acceptance_id, tenant_id, work_item_id, spec_version,
                    worker_assignment_id, reviewer_assignment_id,
                    accepted_head_sha, evidence_refs_json,
                    accepted_by_principal_id, accepted_at, request_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    acceptance_id,
                    principal.tenant_id,
                    work_item_id,
                    spec_version,
                    worker_assignment_id,
                    reviewer_assignment_id,
                    accepted_head_sha,
                    evidence_json,
                    principal.principal_id,
                    accepted_at,
                    request_id,
                ),
            )
            conn.execute(
                "UPDATE work_items SET status = 'completed', updated_at = ? "
                "WHERE work_item_id = ?",
                (accepted_at, work_item_id),
            )
            conn.execute(
                "UPDATE session_assignments SET status = 'completed' "
                "WHERE work_item_id = ? AND status = 'active'",
                (work_item_id,),
            )
            active_links = conn.execute(
                "SELECT link_id, session_id FROM session_links "
                "WHERE work_item_id = ? AND unlinked_at IS NULL",
                (work_item_id,),
            ).fetchall()
            if self._completion_event_publisher is not None:
                self._completion_event_publisher(
                    conn,
                    tenant_id=principal.tenant_id,
                    principal_id=principal.principal_id,
                    work_item_id=work_item_id,
                    status="completed",
                    completed_at=accepted_at,
                    source_conversation_ids=[
                        link["session_id"] for link in active_links
                    ],
                )
            conn.execute(
                "UPDATE session_links SET unlinked_at = ? "
                "WHERE work_item_id = ? AND unlinked_at IS NULL",
                (accepted_at, work_item_id),
            )
            if active_links:
                self._audit(
                    conn,
                    principal,
                    "session.auto_unlink_terminal",
                    work_item_id=work_item_id,
                    request_id=request_id,
                )
            self._audit(
                conn,
                principal,
                "work_item.accept",
                work_item_id=work_item_id,
                request_id=request_id,
            )

            issue_ref = None
            if stored["github_ref_state"] == "linked":
                issue_ref = {
                    "repository_full_name": stored["github_repository_full_name"],
                    "issue_number": stored["github_issue_number"],
                    "issue_url": stored["github_issue_url"],
                }
            work_item_result = {
                "work_item_id": stored["work_item_id"],
                "status": "completed",
                "created_at": stored["created_at"],
                "updated_at": accepted_at,
                "github_issue_ref": issue_ref,
                "github_ref_state": stored["github_ref_state"],
                "kind": stored["kind"],
            }
            acceptance_result = {
                "acceptance_id": acceptance_id,
                "tenant_id": principal.tenant_id,
                "work_item_id": work_item_id,
                "spec_version": spec_version,
                "worker_assignment_id": worker_assignment_id,
                "reviewer_assignment_id": reviewer_assignment_id,
                "accepted_head_sha": accepted_head_sha,
                "evidence_refs": list(evidence),
                "accepted_by_principal_id": principal.principal_id,
                "accepted_at": accepted_at,
                "request_id": request_id,
            }
            result = {
                "work_item": work_item_result,
                "acceptance": acceptance_result,
            }
            self._operation_complete(
                conn,
                principal,
                "work_item.accept",
                operation_id,
                result,
            )
            conn.execute("COMMIT")
            notify_after_commit = True
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

        if notify_after_commit and self._completion_event_notifier is not None:
            try:
                self._completion_event_notifier()
            except Exception:
                _LOGGER.exception("dispatcher notification failed after WorkItem commit")
        return result
