"""Authority models, authorization and validation helpers."""

from __future__ import annotations

from .schema_constants import *

class AuthorityError(Exception):
    """Base exception for authority-layer failures."""


class InvalidPrincipal(AuthorityError):
    """A tenant or principal identifier is malformed."""


class InvalidIdentifier(AuthorityError):
    """A resource identifier is malformed."""


class NotAuthorized(AuthorityError):
    """A resource is not visible to the caller, or the required scope is absent.

    Deliberately has one fixed public message and details shape for missing,
    cross-tenant, and ungranted resources.
    """

    MESSAGE = "resource is not available"
    DETAILS = {}

    def __init__(self) -> None:
        super().__init__(self.MESSAGE)
        self.code = "NOT_FOUND"
        self.details = {}


_JOB_EVENT_STATUS = {
    "chatgpt.job.completed": "succeeded",
    "chatgpt.job.failed": "failed",
    "chatgpt.job.cancelled": "cancelled",
}
_WORK_ITEM_TERMINAL_EVENTS = frozenset((
    "chatgpt.work_item.completed",
    "chatgpt.work_item.cancelled",
))


def _parse_job_row_event_meta(row: Any) -> Optional[Tuple[str, Optional[str]]]:
    try:
        error = json.loads(row["error_json"]) if row["error_json"] is not None else {}
    except (TypeError, ValueError):
        return None
    if not isinstance(error, dict):
        return None
    persisted_code = error.get("code")
    expected_error_code = persisted_code if isinstance(persisted_code, str) else None
    if row["status"] == "succeeded":
        return ("chatgpt.job.completed", expected_error_code)
    if row["status"] == "failed":
        authoritative_event = (
            "chatgpt.job.cancelled" if persisted_code == "CANCELLED"
            else "chatgpt.job.failed"
        )
        return (authoritative_event, expected_error_code)
    return None


def _job_event_data_matches(
    row: Any, *, event_name: str, job_id: str, event_data: Mapping[str, Any],
    authoritative_event: str, expected_error_code: Optional[str],
) -> bool:
    version = row["terminal_version"]
    persisted_unknown = row["outcome_unknown"]
    if type(persisted_unknown) is not int or persisted_unknown not in (0, 1):
        return False
    if authoritative_event != event_name or type(version) is not int or version < 1:
        return False
    if type(event_data.get("terminal_version")) is not int or event_data.get("terminal_version") != version:
        return False
    if event_data.get("job_id") != job_id or event_data.get("status") != _JOB_EVENT_STATUS[event_name]:
        return False
    if "completed_at" not in event_data or event_data["completed_at"] != row["completed_at"]:
        return False
    if type(event_data.get("outcome_unknown")) is not bool or event_data["outcome_unknown"] is not bool(persisted_unknown):
        return False
    if expected_error_code is None:
        return "error_code" not in event_data
    return "error_code" in event_data and event_data["error_code"] == expected_error_code


def _authorize_job_event(
    store: Any, *, tenant_id: str, principal_id: str, event_name: str,
    job_id: Optional[str], work_item_id: Optional[str],
    event_data: Optional[Mapping[str, Any]],
) -> bool:
    if not isinstance(job_id, str) or not job_id:
        return False
    # Existing event schemas are typed and disallow cross-resource fields.
    if not isinstance(event_data, Mapping):
        return False
    if work_item_id is not None or "work_item_id" in event_data:
        return False
    db = store._connect()
    try:
        row = db.execute(
            """SELECT job_id,tenant_id,principal_id,status,terminal_version,
                      completed_at,outcome_unknown,error_json
               FROM chatgpt_jobs WHERE job_id=?""",
            (job_id,),
        ).fetchone()
    finally:
        db.close()
    if (
        row is None or row["job_id"] != job_id
        or row["tenant_id"] != tenant_id
        or row["principal_id"] != principal_id
    ):
        return False
    parsed = _parse_job_row_event_meta(row)
    if parsed is None:
        return False
    authoritative_event, expected_error_code = parsed
    return _job_event_data_matches(
        row,
        event_name=event_name,
        job_id=job_id,
        event_data=event_data,
        authoritative_event=authoritative_event,
        expected_error_code=expected_error_code,
    )


def _authorize_work_item_event(
    store: Any, principal: Principal, *, event_name: str,
    job_id: Optional[str], work_item_id: Optional[str],
    event_data: Optional[Mapping[str, Any]],
) -> bool:
    if not isinstance(work_item_id, str) or not work_item_id:
        return False
    if job_id is not None or not isinstance(event_data, Mapping) or "job_id" in event_data:
        return False
    if event_data.get("work_item_id") != work_item_id:
        return False
    expected_status = event_name.rsplit(".", 1)[1]
    if event_data.get("status") != expected_status:
        return False
    try:
        work_item = store.get_work_item(principal, work_item_id)
    except (NotAuthorized, InvalidIdentifier):
        return False
    return work_item.status == expected_status


def authorize_event_resources(
    store: Any, *, tenant_id: str, principal_id: str, event_name: str,
    job_id: Optional[str], work_item_id: Optional[str],
    event_data: Optional[Mapping[str, Any]] = None,
) -> bool:
    """Authorize an event against its typed, authoritative terminal resource."""
    principal = Principal(tenant_id, principal_id)
    if event_name in _JOB_EVENT_STATUS:
        return _authorize_job_event(
            store,
            tenant_id=tenant_id,
            principal_id=principal_id,
            event_name=event_name,
            job_id=job_id,
            work_item_id=work_item_id,
            event_data=event_data,
        )
    if event_name in _WORK_ITEM_TERMINAL_EVENTS:
        return _authorize_work_item_event(
            store,
            principal,
            event_name=event_name,
            job_id=job_id,
            work_item_id=work_item_id,
            event_data=event_data,
        )
    return False


class UnconfirmedSession(AuthorityError):
    """The session identifier is not in the accepted canonical form."""


class SessionRetired(AuthorityError):
    """The session has been permanently retired by session rotation."""


class QuarantineNotCleared(AuthorityError):
    """No valid, complete, unused trusted landing record exists."""


class PrincipalDirectoryUnavailable(AuthorityError):
    """The configured principal directory cannot validate a grant target."""


@dataclass(frozen=True)
class Principal:
    """Authenticated principal, constructed from verified identity claims."""

    tenant_id: str
    principal_id: str

    def __post_init__(self) -> None:
        if not isinstance(self.tenant_id, str) or not PRINCIPAL_ID_RE.fullmatch(
            self.tenant_id
        ):
            raise InvalidPrincipal("tenant_id is malformed")
        if not isinstance(self.principal_id, str) or not PRINCIPAL_ID_RE.fullmatch(
            self.principal_id
        ):
            raise InvalidPrincipal("principal_id is malformed")


@dataclass(frozen=True)
class PrincipalRecord:
    """Trusted directory record for a grant recipient."""

    principal_id: str
    tenant_id: str
    enabled: bool = True


class PrincipalDirectory(Protocol):
    """Resolve a principal from a trusted identity directory."""

    def resolve(self, principal_id: str) -> Optional[PrincipalRecord]:
        ...


class DenyAllPrincipalDirectory:
    """Secure default: no principal can be granted until a directory is wired."""

    def resolve(self, principal_id: str) -> Optional[PrincipalRecord]:
        return None


class StaticPrincipalDirectory:
    """Small in-memory directory useful for tests and controlled deployments."""

    def __init__(self, records: Iterable[PrincipalRecord]) -> None:
        self._records = {record.principal_id: record for record in records}

    def resolve(self, principal_id: str) -> Optional[PrincipalRecord]:
        return self._records.get(principal_id)


class Page(list):
    """List-compatible page with an opaque keyset continuation cursor."""

    def __init__(self, values: Iterable[Any] = (), next_cursor: Optional[str] = None):
        super().__init__(values)
        self.next_cursor = next_cursor


@dataclass(frozen=True)
class OrphanReport:
    """Historical WorkItem rows that have no owner record."""

    work_item_ids: Tuple[str, ...]

    @property
    def count(self) -> int:
        return len(self.work_item_ids)


def _utc_now() -> str:
    # Capture the wall clock once. Calling time.time() separately for the
    # seconds and fractional parts can straddle a second boundary and produce
    # a timestamp almost one second in the past (violating linked_at <=
    # unlinked_at under the session_links CHECK constraint).
    timestamp = time.time()
    whole_seconds = int(timestamp)
    microseconds = int((timestamp - whole_seconds) * 1000000)
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(whole_seconds)) + ".%06dZ" % microseconds


def _validate_principal_id(value: str, field: str = "principal_id") -> str:
    if not isinstance(value, str) or not PRINCIPAL_ID_RE.fullmatch(value):
        raise InvalidPrincipal("%s is malformed" % field)
    return value


def validate_conversation_id(session_id: str) -> str:
    """Validate a canonical lowercase UUID Session ID at the MCP boundary.

    Uses the same CONVERSATION_ID_RE rule as the raw store's
    work_items.validate_session_id (issue #109). Only the exception type
    differs, because the secure layer maps it to an MCP error.
    """
    if not isinstance(session_id, str) or not CONVERSATION_ID_RE.fullmatch(session_id):
        raise UnconfirmedSession("session_id must be a canonical lowercase UUID")
    return session_id


def validate_work_item_id(work_item_id: str) -> str:
    if not isinstance(work_item_id, str) or not WORK_ITEM_ID_RE.fullmatch(work_item_id):
        raise InvalidIdentifier("work_item_id is malformed")
    return work_item_id


def validate_link_id(link_id: str) -> str:
    if not isinstance(link_id, str) or not LINK_ID_RE.fullmatch(link_id):
        raise InvalidIdentifier("link_id is malformed")
    return link_id


def validate_assignment_id(assignment_id: str) -> str:
    if (
        not isinstance(assignment_id, str)
        or not ASSIGNMENT_ID_RE.fullmatch(assignment_id)
    ):
        raise InvalidIdentifier("assignment_id is malformed")
    return assignment_id


def validate_assignment_generation(generation: int) -> int:
    if isinstance(generation, bool) or not isinstance(generation, int):
        raise InvalidIdentifier("assignment_generation must be a positive integer")
    if generation < 1:
        raise InvalidIdentifier("assignment_generation must be a positive integer")
    return generation


def _validate_assignment_role(role: str) -> str:
    if not isinstance(role, str) or role not in ASSIGNMENT_ROLES:
        raise AuthorityError(
            "role must be 'coordinator', 'worker', or 'reviewer'"
        )
    return role


def _validate_scope(scope: str) -> str:
    if scope not in SCOPES:
        raise AuthorityError("scope must be 'read' or 'write'")
    return scope


def _validate_page_size(limit: int) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise AuthorityError("page size must be an integer")
    if limit < 1 or limit > MAX_PAGE_SIZE:
        raise AuthorityError("page size must be between 1 and 50")
    return limit


def _encode_cursor(payload: Dict[str, str]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    value = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    if len(value) > MAX_CURSOR_LENGTH:
        raise AuthorityError("cursor exceeds 2048 characters")
    return value


def _decode_cursor(cursor: Optional[str], expected_kind: str) -> Optional[Dict[str, str]]:
    if cursor is None:
        return None
    if not isinstance(cursor, str) or not cursor or len(cursor) > MAX_CURSOR_LENGTH:
        raise AuthorityError("cursor is invalid or exceeds 2048 characters")
    try:
        padded = cursor + ("=" * ((4 - len(cursor) % 4) % 4))
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        value = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError, TypeError):
        raise AuthorityError("cursor is invalid")
    if not isinstance(value, dict) or value.get("kind") != expected_kind:
        raise AuthorityError("cursor is invalid")
    if set(value) != ({"kind", "updated_at", "work_item_id"}
                      if expected_kind == "work_items"
                      else {"kind", "linked_at", "link_id"}):
        raise AuthorityError("cursor is invalid")
    if not all(isinstance(v, str) for v in value.values()):
        raise AuthorityError("cursor is invalid")
    return value


def _row_to_work_item(row: sqlite3.Row) -> WorkItem:
    """Build a WorkItem using the canonical raw-store row decoder."""
    item = _work_item_from_row(row)
    if item is None:
        raise NotAuthorized()
    return item


def _work_item_from_receipt(result: dict) -> WorkItem:
    """Rebuild a WorkItem from the JSON-safe create operation receipt."""
    repository_full_name = result.get("github_repository_full_name")
    issue_number = result.get("github_issue_number")
    issue_url = result.get("github_issue_url")
    github_ref_state = result.get("github_ref_state", "legacy_unlinked")
    kind = result.get("kind", "legacy_unclassified")

    issue_ref = None
    if github_ref_state == "linked":
        if (
            repository_full_name is None
            or issue_number is None
            or issue_url is None
        ):
            raise AuthorityError(
                "work_item.create receipt contains an incomplete GitHub Issue reference"
            )
        issue_ref = GitHubIssueRef.parse(
            repository_full_name,
            issue_number,
            issue_url,
        )
    elif github_ref_state != "legacy_unlinked":
        raise AuthorityError(
            "work_item.create receipt contains an invalid GitHub reference state"
        )

    return WorkItem(
        work_item_id=result["work_item_id"],
        status=result["status"],
        created_at=result["created_at"],
        updated_at=result["updated_at"],
        github_issue_ref=issue_ref,
        github_ref_state=github_ref_state,
        kind=kind,
        title=result.get("title"),
        summary=result.get("summary"),
    )


def _row_to_session_link(row: sqlite3.Row) -> SessionLink:
    return SessionLink(
        link_id=row["link_id"],
        session_id=row["session_id"],
        work_item_id=row["work_item_id"],
        linked_at=row["linked_at"],
        unlinked_at=row["unlinked_at"],
    )


@dataclass(frozen=True)
class SessionAssignment:
    assignment_id: str
    tenant_id: str
    work_item_id: str
    assignee_principal_id: str
    role: str
    generation: int
    status: str
    created_at: str
    revoked_at: Optional[str] = None
    session_id: Optional[str] = None
    link_id: Optional[str] = None


def _row_to_assignment(row: sqlite3.Row) -> SessionAssignment:
    return SessionAssignment(
        assignment_id=row["assignment_id"],
        tenant_id=row["tenant_id"],
        work_item_id=row["work_item_id"],
        assignee_principal_id=row["assignee_principal_id"],
        role=row["role"],
        generation=row["generation"],
        status=row["status"],
        created_at=row["created_at"],
        revoked_at=row["revoked_at"],
        session_id=row["session_id"],
        link_id=row["link_id"],
    )


@dataclass(frozen=True)
class WorkItemSpec:
    spec_id: str
    tenant_id: str
    work_item_id: str
    spec_version: int
    objective: str
    scope: str
    non_goals: Tuple[str, ...]
    acceptance_criteria: Tuple[str, ...]
    priority: str
    dependency_work_item_ids: Tuple[str, ...]
    schema_version: int
    source_issue_updated_at: Optional[str]
    source_issue_digest: Optional[str]
    knowledge_commit: Optional[str]
    knowledge_digest: Optional[str]
    created_by_principal_id: str
    created_at: str


@dataclass(frozen=True)
class WorkItemAcceptance:
    acceptance_id: str
    tenant_id: str
    work_item_id: str
    spec_version: int
    worker_assignment_id: str
    reviewer_assignment_id: str
    accepted_head_sha: str
    evidence_refs: Tuple[str, ...]
    accepted_by_principal_id: str
    accepted_at: str
    request_id: Optional[str]


def _row_to_spec(row: sqlite3.Row) -> WorkItemSpec:
    return WorkItemSpec(
        spec_id=row["spec_id"],
        tenant_id=row["tenant_id"],
        work_item_id=row["work_item_id"],
        spec_version=row["spec_version"],
        objective=row["objective"],
        scope=row["scope"],
        non_goals=tuple(json.loads(row["non_goals"])),
        acceptance_criteria=tuple(json.loads(row["acceptance_criteria"])),
        priority=row["priority"],
        dependency_work_item_ids=tuple(json.loads(row["dependency_work_item_ids"])),
        schema_version=row["schema_version"],
        source_issue_updated_at=row["source_issue_updated_at"],
        source_issue_digest=row["source_issue_digest"],
        knowledge_commit=row["knowledge_commit"],
        knowledge_digest=row["knowledge_digest"],
        created_by_principal_id=row["created_by_principal_id"],
        created_at=row["created_at"],
    )


def _row_to_acceptance(row: sqlite3.Row) -> WorkItemAcceptance:
    return WorkItemAcceptance(
        acceptance_id=row["acceptance_id"],
        tenant_id=row["tenant_id"],
        work_item_id=row["work_item_id"],
        spec_version=row["spec_version"],
        worker_assignment_id=row["worker_assignment_id"],
        reviewer_assignment_id=row["reviewer_assignment_id"],
        accepted_head_sha=row["accepted_head_sha"],
        evidence_refs=tuple(json.loads(row["evidence_refs_json"])),
        accepted_by_principal_id=row["accepted_by_principal_id"],
        accepted_at=row["accepted_at"],
        request_id=row["request_id"],
    )


__all__ = [
    name for name in globals()
    if not name.startswith('__')
]
