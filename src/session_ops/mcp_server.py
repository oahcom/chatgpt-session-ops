"""MCP tool service and Streamable HTTP binding.

The service layer is independent of the MCP SDK. Only build_mcp_server()
imports the optional SDK.

Python source syntax: 3.11+
MCP SDK runtime: mcp==2.3.0
"""

from __future__ import annotations

from datetime import datetime, timezone

from contextvars import ContextVar
import asyncio
import hashlib
import json
import math
import logging
import os
import re
import sqlite3
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from dataclasses import asdict, is_dataclass
from typing import Any, Collection, Dict, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlsplit

from src.session_ops.authority import (
    AuthorityError,
    authorize_event_resources,
    InvalidIdentifier,
    InvalidPrincipal,
    InvalidTransition,
    NotAuthorized,
    PrincipalDirectoryUnavailable,
    QuarantineNotCleared,
    SessionAlreadyLinked,
    UnconfirmedSession,
)
from src.session_ops.github_issue_ref import (
    GitHubIssueRef,
    InvalidGitHubIssueRef,
)
from src.session_ops.work_items import DuplicateGitHubIssueRef, InvalidWorkItemKind
from src.session_ops.mcp_auth import (
    AuthContext,
    AuthenticationError,
    JWTVerifier,
    ScopeError,
    required_scopes_for_tool,
)
from src.session_ops.session_retirement import SessionRetirementService
from src.session_ops.chatgpt_direct_client import SessionOpsError
from src.session_ops.scopes import (
    EVENTS_READ_SCOPE,
    EVENTS_WRITE_SCOPE,
    MCP_BEARER_CHALLENGE_SCOPE,
)


DEFAULT_PAGE_SIZE = 25
MIN_PAGE_SIZE = 1
MAX_PAGE_SIZE = 50
MAX_CURSOR_CHARS = 2048

MAX_CONTEXT_ENTRIES = 6
MAX_CONTEXT_CONTENT_CHARS = 2048
MAX_CONTEXT_CONTENT_BYTES = 8192
MAX_CONTEXT_TOTAL_CONTENT_BYTES = MAX_CONTEXT_ENTRIES * MAX_CONTEXT_CONTENT_BYTES
MAX_QUERY_CHARS = 2048
MAX_QUERY_BYTES = 8192
CREATE_ENQUEUE_HEADROOM_SECONDS = 2.0
MAX_CREATE_MEMORY_CONTEXT_CHARS = 16384

MAX_HTTP_BODY_BYTES = 65536
MAX_MCP_RESPONSE_BYTES = 65536
MAX_STRUCTURED_CONTENT_BYTES = MAX_MCP_RESPONSE_BYTES - 2048

DB_DEADLINE_SECONDS = 10.0
ADAPTER_DEADLINE_SECONDS = 8.0
DB_OUTER_HEADROOM_SECONDS = 0.5
REQUEST_DEADLINE_SECONDS = 12.0
CHATGPT_READ_REQUEST_DEADLINE_SECONDS = 20.0
CHATGPT_JOB_WAIT_REQUEST_DEADLINE_SECONDS = 260.0
_ACTIVE_REQUEST_DEADLINE: ContextVar[Optional[float]] = ContextVar(
    "active_request_deadline", default=None
)
AUTH_VERIFY_DEADLINE_SECONDS = 3.5
logger = logging.getLogger(__name__)
_AUTH_LOG_CLOCK = time.monotonic

MCP_SERVER_NAME = "chatgpt-session-ops"
MCP_SERVER_VERSION = "0.1.0"

def build_mcp_server_instructions(*, available_tools: Collection[str]) -> str:
    tools = frozenset(available_tools)
    sections = [
        "Use the three built-in tools according to actual authorization and "
        "availability: GitHub first for repository, code, PR and CI inspection; "
        "Server MCP (Rmc) only when server runtime, files or logs are required "
        "because an Rmc operation may block for a long time; and so-mcp for "
        "ChatGPT sessions, WorkItems and cross-session context. Do not assume "
        "a tool is authorized merely because it exists.",
        "For unpushed pre-push changes, inline the diff instead of asking "
        "GitHub to inspect an older remote branch. Redact credentials, tokens, "
        "personal data and other secrets before sharing; keep the inline diff "
        "at or below 32,768 characters.",
        "chatgpt.session.list is only an ownership index; it does not prove "
        "that the recorded account is healthy. If listing or lookup fails, "
        "fall back to creating a new session. Reuse a same-task session only "
        "after confirming it is suitable. An independent final reviewer must "
        "be explicitly assigned an account different from the author's "
        "account; do not rely on account='auto', which can select the same "
        "account. chatgpt.session.send is pinned to the existing session's "
        "account and cannot migrate that conversation to another account.",
        "Every chatgpt.session.create and chatgpt.session.send requires a "
        "persisted UUIDv4 idempotency_key. Stateless HTTP clients must pass "
        "it explicitly; there is no request-ID-derived fallback in stateless "
        "mode. Reuse the key only for retries with identical parameters. "
        "Stateful connections retain their legacy same-connection fallback. "
        "On CONFLICT, retry unchanged parameters with the original key; "
        "changed parameters require a new key.",
        "For formal WorkItem delivery use work_item.create -> "
        "work_item.spec.create -> session.link -> ",
    ]
    if "work_item.pr.bind" in tools:
        sections[-1] += "work_item.pr.bind -> "
    sections[-1] += "work_item.accept -> work_item.finish. session.link "
    sections[-1] += (
        "requires a verified attempt_id. Keep worker and independent reviewer "
        "roles separate and retain acceptance evidence and session.context "
        "provenance."
    )
    if "work_item.submit" in tools:
        sections.append(
            "For an existing linked WorkItem conversation, work_item.submit "
            "is available for its Attempt-aware submission path."
        )
    sections.append(
        "For lightweight or general delegation, one-off reviews and quick "
        "questions, use the independent chatgpt.session.create/list/send "
        "tools, followed by chatgpt.job.wait and chatgpt.session.read."
    )
    sections.append(
        "For asynchronous ChatGPT work, create/send returns a job_id. Use "
        "chatgpt.job.wait (usually timeout_seconds=30..60 and "
        "include_reply=false); continue timed-out waits with wait_cursor. "
        "No push wakeup: the server never notifies or wakes you after your turn ends. Never stop "
        "early saying a job is running or that you will follow up later. Use "
        "timeout_seconds=60 and whenever timed_out=true immediately continue "
        "chatgpt.job.wait in the same turn with the returned wait_cursor, "
        "without a retry-count limit, until the job reaches a terminal state. "
        "Do not voluntarily abandon a running job or end the turn while it "
        "remains pending. Only if the host/session forcibly interrupts the "
        "turn or an unrecoverable error prevents further waiting, report "
        "job_id and conversation_id and include exactly one chatgpt.job.get "
        "diagnostic. "
        "Do not busy-poll chatgpt.job.get: use it for one status/error "
        "diagnostic. Read the latest full message with "
        "chatgpt.session.read(conversation_id, limit=1); use "
        "after_message_id for incremental messages. For a long single "
        "message, continue lossless content pagination with content_offset "
        "and next_content_offset. content_offset > 0 requires limit=1 and message_id; "
        "message_id locks pagination to the same message while "
        "new messages may arrive. total_chars reports the full message length."
    )
    recovery_tools = []
    if "work_item.activity.list" in tools:
        recovery_tools.append("work_item.activity.list")
    if "chatgpt.session.list" in tools:
        recovery_tools.append("chatgpt.session.list")
    if recovery_tools:
        sections.append(
            "Reconnect and auth reload recovery: submitted jobs remain "
            "durable server-side across MCP reconnects or OAuth "
            "re-authentication. Prefer work_item.activity.list to recover "
            "job_id; then use chatgpt.session.list and chatgpt.session.read "
            "to verify the reply. Resume waiting on the existing job_id "
            "and never resend with a new idempotency_key. A timeout, MCP "
            "reconnect, or auth reload does not change Job state or resubmit "
            "the remote POST."
        )
    sections.append(
        "The structured MCP response envelope is limited to 62 KiB "
        "(63,488 bytes). Keep replies concise; use content_offset to continue "
        "reading a message that was content-truncated."
    )
    if {"chatgpt.events.list", "chatgpt.events.ack"}.issubset(tools):
        sections.append(
            "Use chatgpt.events.list/ack for event outbox consumption and "
            "delivery acknowledgement; it does not push or wake an idle AI "
            "turn and is not a substitute for chatgpt.job.wait."
        )
    return "\n\n".join(sections)


# Backwards-compatible full-capability baseline. HTTP servers use the
# capability-specific instructions built from their actual tool surface.
MCP_SERVER_INSTRUCTIONS = build_mcp_server_instructions(
    available_tools={
        "work_item.submit",
        "work_item.pr.bind",
        "work_item.activity.list",
        "chatgpt.session.list",
        "chatgpt.events.list",
        "chatgpt.events.ack",
    }
)

_DB_EXECUTOR = ThreadPoolExecutor(
    max_workers=8,
    thread_name_prefix="session-ops-db",
)
_DB_SLOTS = threading.BoundedSemaphore(16)

_AUTH_VERIFY_WORKERS = 4
_AUTH_VERIFY_MAX_INFLIGHT = 8
_AUTH_EXECUTOR = ThreadPoolExecutor(
    max_workers=_AUTH_VERIFY_WORKERS,
    thread_name_prefix="session-ops-auth",
)
_AUTH_VERIFY_SLOTS = threading.BoundedSemaphore(
    _AUTH_VERIFY_MAX_INFLIGHT
)

# ChatGPT read/list calls can outlive the MCP request when the HTTP client
# times out. Keep them off asyncio's shared default executor and bound both
# active and submitted work. Slots are released only when the real worker
# thread exits, not when its awaiting MCP coroutine is cancelled.
def _bounded_chatgpt_read_workers() -> int:
    raw = os.environ.get("SO_MCP_CHATGPT_READ_WORKERS", "4").strip()
    try:
        workers = int(raw)
    except (TypeError, ValueError, OverflowError):
        workers = 4
    return max(1, min(16, workers))


_CHATGPT_READ_WORKERS = _bounded_chatgpt_read_workers()
_CHATGPT_READ_EXECUTOR = ThreadPoolExecutor(
    max_workers=_CHATGPT_READ_WORKERS,
    thread_name_prefix="session-ops-chatgpt-read",
)
_CHATGPT_READ_SLOTS = threading.BoundedSemaphore(_CHATGPT_READ_WORKERS)
_CHATGPT_READ_INFLIGHT_LOCK = threading.Lock()
_CHATGPT_READ_INFLIGHT_KEYS = set()


class _DeadlineExceeded(Exception):
    pass


class _IndeterminateOperation(Exception):
    """A DB mutation is still running after its caller deadline."""


class _ResourceExhausted(Exception):
    """Bounded execution capacity is full."""


def _submit_chatgpt_read(function: Any, *, key: Any):
    """Submit one bounded single-flight read; admission is immediate."""
    with _CHATGPT_READ_INFLIGHT_LOCK:
        if key in _CHATGPT_READ_INFLIGHT_KEYS:
            raise _ResourceExhausted("the same ChatGPT read is already in flight")
        if not _CHATGPT_READ_SLOTS.acquire(blocking=False):
            raise _ResourceExhausted("ChatGPT read capacity is occupied")
        _CHATGPT_READ_INFLIGHT_KEYS.add(key)
    try:
        future = _CHATGPT_READ_EXECUTOR.submit(function)
    except BaseException:
        with _CHATGPT_READ_INFLIGHT_LOCK:
            _CHATGPT_READ_INFLIGHT_KEYS.discard(key)
        _CHATGPT_READ_SLOTS.release()
        raise

    # The real concurrent Future owns both releases. A timed-out/cancelled MCP
    # waiter cannot free the key or capacity while the upstream request lives.
    def release(_future):
        with _CHATGPT_READ_INFLIGHT_LOCK:
            _CHATGPT_READ_INFLIGHT_KEYS.discard(key)
        _CHATGPT_READ_SLOTS.release()

    future.add_done_callback(release)
    return future


def _chatgpt_read_key(
    tool_name: str, auth: AuthContext, arguments: Any, request_id: str
):
    principal = auth.principal
    identity = (
        auth.issuer,
        auth.realm_namespace,
        auth.subject,
        principal.tenant_id,
        principal.principal_id,
    )
    if tool_name == "chatgpt.session.read":
        conversation_id = (
            arguments.get("conversation_id")
            if isinstance(arguments, Mapping)
            else None
        )
        if not isinstance(conversation_id, str) or not conversation_id:
            return (tool_name, *identity, "invalid", request_id)
        return (tool_name, *identity, conversation_id)
    raise ValueError("tool is not a ChatGPT read")


def _chatgpt_read_log_hashes(auth: AuthContext, request_id: str, read_key: Any):
    identity_hash = hashlib.sha256(
        "|".join((
            auth.issuer, auth.realm_namespace, auth.subject,
            auth.principal.tenant_id, auth.principal.principal_id,
        )).encode("utf-8")
    ).hexdigest()[:16]
    request_hash = hashlib.sha256(str(request_id).encode("utf-8")).hexdigest()[:16]
    resource_hash = hashlib.sha256(repr(read_key).encode("utf-8")).hexdigest()[:16]
    return identity_hash, request_hash, resource_hash


async def _run_chatgpt_read(function: Any, *, timeout: float, key: Any):
    """Await a read without cancelling its tracked worker thread."""
    concurrent_future = _submit_chatgpt_read(function, key=key)
    async_future = asyncio.wrap_future(concurrent_future)
    return await asyncio.wait_for(asyncio.shield(async_future), timeout=timeout)


class _ProtocolError(Exception):
    pass


def _object_schema(
    properties: Dict[str, Dict[str, Any]],
    required: Sequence[str] = (),
) -> Dict[str, Any]:
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }


_ID = {"type": "string", "minLength": 1}

_WORK_ITEM_ID = {
    "type": "string",
    "pattern": r"^wi_[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$",
}

_ATTEMPT_ID = {
    "type": "string",
    "pattern": r"^att_[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$",
}

_SESSION_ID = {
    "type": "string",
    "pattern": r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
}

_LINK_ID = {
    "type": "string",
    "pattern": r"^sl_[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$",
}
_ASSIGNMENT_ID = {
    "type": "string",
    "pattern": r"^asg_[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$",
}
_SHA256_HEX = {
    "type": "string",
    "pattern": r"^[0-9a-f]{64}$",
}
_GIT_SHA = {
    "type": "string",
    "pattern": r"^[0-9a-f]{40}$",
}

_PAGE_SIZE = {
    "type": "integer",
    "minimum": MIN_PAGE_SIZE,
    "maximum": MAX_PAGE_SIZE,
    "default": DEFAULT_PAGE_SIZE,
}

_CURSOR = {"type": "string", "maxLength": MAX_CURSOR_CHARS}

_STATUS = {
    "type": "string",
    "enum": ["active", "paused", "completed", "cancelled"],
}
_MUTABLE_WORK_ITEM_STATUS = {
    "type": "string",
    "enum": ["active", "paused"],
}

_GRANT_SCOPE = {"type": "string", "enum": ["read", "write"]}

_ACCOUNT = {
    "type": "string",
    "pattern": r"^(?:auto|acct[1-9][0-9]*)$",
    "default": "auto",
}

_JOB_ID = {
    "type": "string",
    "pattern": (
        r"^cgj_[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}"
        r"-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
    ),
}

_PROMPT = {
    "type": "string",
    "minLength": 1,
    "maxLength": 32768,
}

_MESSAGE_ID = {
    "type": "string",
    "minLength": 1,
    "maxLength": 256,
}

_READ_LIMIT = {
    "type": "integer",
    "minimum": 1,
    "maximum": 50,
    "default": 20,
}

_IDEMPOTENCY_KEY = {
    "type": "string",
    "pattern": (
        r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}"
        r"-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
    ),
}


TOOL_SCHEMAS = {
    "work_item.submit": _object_schema(
        {
            "work_item_id": _WORK_ITEM_ID,
            "session_id": _SESSION_ID,
            "prompt": _PROMPT,
            "account": _ACCOUNT,
            "idempotency_key": _IDEMPOTENCY_KEY,
        },
        ("work_item_id", "session_id", "prompt", "idempotency_key"),
    ),
    "work_item.create": _object_schema(
        {
            "repository_full_name": {
                "type": "string",
                "pattern": "^[A-Za-z0-9][A-Za-z0-9.-]*/[A-Za-z0-9][A-Za-z0-9.-]*$",
                "maxLength": 201,
            },
            "issue_number": {
                "type": "integer",
                "minimum": 1,
                "maximum": 2147483647,
            },
            "issue_url": {
                "type": "string",
                "pattern": "^https://github\\.com/[A-Za-z0-9][A-Za-z0-9.-]*/[A-Za-z0-9][A-Za-z0-9.-]*/issues/[1-9][0-9]*$",
                "maxLength": 512,
            },
            "kind": {
                "type": "string",
                "enum": ["development", "operational"],
                "default": "development",
            },
            "title": {"type": "string", "minLength": 1, "maxLength": 120},
            "summary": {"type": "string", "minLength": 1, "maxLength": 500},
            "idempotency_key": _IDEMPOTENCY_KEY,
        },
        ("idempotency_key",),
    ),
    "work_item.get": _object_schema(
        {"work_item_id": _WORK_ITEM_ID},
        ("work_item_id",),
    ),
    "work_item.list": _object_schema({
        "status": _STATUS,
        "page_size": _PAGE_SIZE,
        "cursor": _CURSOR,
    }),
    "work_item.activity.list": _object_schema({
        "recent_window_days": {
            "type": "integer", "minimum": 1, "maximum": 30, "default": 7,
        },
        "work_items_limit": {
            "type": "integer", "minimum": 1, "maximum": 50, "default": 20,
        },
        "conversations_limit": {
            "type": "integer", "minimum": 1, "maximum": 50, "default": 20,
        },
        "jobs_per_conversation": {
            "type": "integer", "minimum": 1, "maximum": 10, "default": 3,
        },
        "include_terminal_work_items": {
            "type": "boolean", "default": False,
        },
    }),
    "work_item.update": _object_schema(
        {
            "work_item_id": _WORK_ITEM_ID,
            "status": _MUTABLE_WORK_ITEM_STATUS,
            "title": {"type": "string", "minLength": 1, "maxLength": 120},
            "summary": {"type": "string", "minLength": 1, "maxLength": 500},
            "expected_updated_at": _ID,
            "idempotency_key": _IDEMPOTENCY_KEY,
        },
        ("work_item_id", "idempotency_key"),
    ),
    "work_item.pr.bind": _object_schema(
        {
            "work_item_id": _WORK_ITEM_ID,
            "repository_full_name": {
                "type": "string",
                "minLength": 3,
                "maxLength": 255,
                "pattern": r"^[^/\s]+/[^/\s]+$",
            },
            "pull_request_number": {
                "type": "integer",
                "minimum": 1,
            },
            "idempotency_key": _IDEMPOTENCY_KEY,
        },
        (
            "work_item_id",
            "repository_full_name",
            "pull_request_number",
            "idempotency_key",
        ),
    ),
    "work_item.finish": _object_schema(
        {
            "work_item_id": _WORK_ITEM_ID,
            "session_id": _SESSION_ID,
            "status": {"type": "string", "enum": ["completed", "cancelled"]},
            "idempotency_key": _IDEMPOTENCY_KEY,
        },
        ("work_item_id", "status", "idempotency_key"),
    ),
    "work_item.spec.create": _object_schema(
        {
            "work_item_id": _WORK_ITEM_ID,
            "objective": {"type": "string", "minLength": 1},
            "scope": {"type": "string", "minLength": 1},
            "non_goals": {"type": "array", "items": {"type": "string"}},
            "acceptance_criteria": {
                "type": "array",
                "items": {"type": "string", "minLength": 1},
                "minItems": 1,
            },
            "priority": {"type": "string", "enum": ["p0", "p1", "p2", "p3"]},
            "dependency_work_item_ids": {
                "type": "array",
                "items": _WORK_ITEM_ID,
                "maxItems": 64,
                "uniqueItems": True,
            },
            "schema_version": {"type": "integer", "minimum": 1, "default": 1},
            "source_issue_updated_at": {
                "type": "string", "minLength": 1, "maxLength": 64
            },
            "source_issue_digest": _SHA256_HEX,
            "knowledge_commit": {"type": "string", "minLength": 1},
            "knowledge_digest": _SHA256_HEX,
            "idempotency_key": _IDEMPOTENCY_KEY,
        },
        (
            "work_item_id", "objective", "scope", "non_goals",
            "acceptance_criteria", "priority", "knowledge_commit",
            "knowledge_digest", "idempotency_key",
        ),
    ),
    "work_item.spec.get": _object_schema(
        {
            "work_item_id": _WORK_ITEM_ID,
            "spec_version": {"type": "integer", "minimum": 1},
        },
        ("work_item_id",),
    ),
    "work_item.accept": _object_schema(
        {
            "work_item_id": _WORK_ITEM_ID,
            "spec_version": {"type": "integer", "minimum": 1},
            "worker_assignment_id": _ASSIGNMENT_ID,
            "reviewer_assignment_id": _ASSIGNMENT_ID,
            "accepted_head_sha": _GIT_SHA,
            "evidence_refs": {
                "type": "array",
                "items": {"type": "string", "minLength": 1},
                "minItems": 1,
                "maxItems": 64,
            },
            "expected_updated_at": _ID,
            "idempotency_key": _IDEMPOTENCY_KEY,
        },
        (
            "work_item_id", "spec_version", "worker_assignment_id",
            "reviewer_assignment_id", "accepted_head_sha",
            "evidence_refs", "expected_updated_at", "idempotency_key",
        ),
    ),
    "work_item.grant": _object_schema(
        {
            "work_item_id": _WORK_ITEM_ID,
            "target_principal_id": _ID,
            "scope": _GRANT_SCOPE,
            "idempotency_key": _IDEMPOTENCY_KEY,
        },
        ("work_item_id", "target_principal_id", "scope", "idempotency_key"),
    ),
    "work_item.revoke": _object_schema(
        {
            "work_item_id": _WORK_ITEM_ID,
            "target_principal_id": _ID,
            "scope": _GRANT_SCOPE,
            "idempotency_key": _IDEMPOTENCY_KEY,
        },
        ("work_item_id", "target_principal_id", "scope", "idempotency_key"),
    ),
    "session.link": _object_schema(
        {
            "session_id": _SESSION_ID,
            "work_item_id": _WORK_ITEM_ID,
            "attempt_id": _ATTEMPT_ID,
            "idempotency_key": _IDEMPOTENCY_KEY,
        },
        ("session_id", "work_item_id", "attempt_id", "idempotency_key"),
    ),
    "session.unlink": _object_schema(
        {
            "session_id": _SESSION_ID,
            "expected_link_id": _LINK_ID,
            "idempotency_key": _IDEMPOTENCY_KEY,
        },
        ("session_id", "expected_link_id", "idempotency_key"),
    ),
    "session.list": _object_schema(
        {
            "work_item_id": _WORK_ITEM_ID,
            "include_unlinked": {"type": "boolean", "default": False},
            "page_size": _PAGE_SIZE,
            "cursor": _CURSOR,
        },
        ("work_item_id",),
    ),
    "session.context": _object_schema(
        {
            "session_id": _SESSION_ID,
            "query": {
                "type": "string",
                "minLength": 1,
                "maxLength": MAX_QUERY_CHARS,
            },
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": MAX_CONTEXT_ENTRIES,
                "default": MAX_CONTEXT_ENTRIES,
            },
        },
        ("session_id", "query"),
    ),
    "session.deliverability": _object_schema(
        {
            "session_id": _SESSION_ID,
        },
        ("session_id",),
    ),
    "session.rotation.get": _object_schema(
        {
            "rotation_id": _IDEMPOTENCY_KEY,
        },
        ("rotation_id",),
    ),

    # The caller owns the stable key and must reuse it when recovering a
    # lost enqueue acknowledgement. Legacy clients are normalized from their
    # MCP request id before this schema is validated.
    "chatgpt.session.create": _object_schema(
        {
            "account": _ACCOUNT,
            "idempotency_key": _IDEMPOTENCY_KEY,
            "work_item_id": _WORK_ITEM_ID,
            "repository": {
                "type": "string",
                "pattern": "^[A-Za-z0-9][A-Za-z0-9.-]*/[A-Za-z0-9][A-Za-z0-9.-]*$",
                "maxLength": 201,
            },
        },
    ),
    "chatgpt.session.list": _object_schema({
        "page_size": _PAGE_SIZE,
        "cursor": _CURSOR,
    }),
    "chatgpt.session.send": _object_schema(
        {
            "conversation_id": _SESSION_ID,
            "prompt": _PROMPT,
            "account": _ACCOUNT,
            "idempotency_key": _IDEMPOTENCY_KEY,
        },
        ("conversation_id", "prompt"),
    ),
    "chatgpt.job.get": _object_schema(
        {"job_id": _JOB_ID},
        ("job_id",),
    ),
    "chatgpt.job.wait": {
        **_object_schema(
            {
                "job_id": _JOB_ID,
                "job_ids": {
                    "type": "array",
                    "items": _JOB_ID,
                    "minItems": 1,
                    "maxItems": 16,
                    "uniqueItems": True,
                },
                "timeout_seconds": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 240,
                    "default": 180,
                },
                "wait_mode": {
                    "type": "string",
                    "enum": ["all", "any"],
                    "default": "all",
                },
                "include_reply": {
                    "type": "boolean",
                    "default": True,
                },
                "wait_cursor": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 4096,
                    "pattern": "^[A-Za-z0-9_-]+$",
                },
            }
        ),
        "oneOf": [
            {"required": ["job_id"]},
            {"required": ["job_ids"]},
        ],
    },
    "chatgpt.session.read": _object_schema(
        {
            "conversation_id": _SESSION_ID,
            "after_message_id": _MESSAGE_ID,
            "message_id": _MESSAGE_ID,
            "limit": _READ_LIMIT,
            "content_offset": {
                "type": "integer",
                "minimum": 0,
                "default": 0,
            },
        },
        ("conversation_id",),
    ),
    "chatgpt.events.list": _object_schema(
        {
            "page_size": _PAGE_SIZE,
            "cursor": {
                "type": "string",
                "minLength": 1,
                "maxLength": 2048,
                "pattern": "^[A-Za-z0-9_-]+$",
            },
            "name": {"type": "string", "minLength": 1, "maxLength": 128},
            "job_id": {"type": "string", "minLength": 1, "maxLength": 128},
            "work_item_id": {"type": "string", "minLength": 1, "maxLength": 128},
            "status": {
                "type": "string",
                "enum": ["pending", "sending", "delivered", "failed"],
            },
            "after_created_at": {"type": "number", "minimum": 0},
        },
    ),
    "chatgpt.events.ack": _object_schema(
        {
            "event_id": {"type": "string", "minLength": 1, "maxLength": 128},
            "subscription_id": {
                "type": "string",
                "minLength": 1,
                "maxLength": 128,
            },
            "outcome": {"type": "string", "enum": ["delivered", "failed"]},
            "idempotency_key": _IDEMPOTENCY_KEY,
        },
        ("event_id", "outcome", "idempotency_key"),
    ),
}


_DB_MUTATION_TOOLS = frozenset({
    "work_item.create", "work_item.update", "work_item.pr.bind", "work_item.finish",
    "work_item.spec.create", "work_item.accept",
    "work_item.grant", "work_item.revoke", "session.link", "session.unlink",
})

TOOL_DESCRIPTIONS = {
    "work_item.submit": (
        "Submit a prompt to the existing owner-bound conversation for a visible WorkItem. "
        "The authenticated principal and tenant are derived from the MCP token; "
        "caller-supplied identity fields and unlinked conversations are rejected. "
        "This creates a durable Attempt and Job but sends no completion push. Wait on job_id; "
        "after reconnect recover it with work_item.activity.list, then use chatgpt.job.wait "
        "and chatgpt.session.list/read to verify the reply. Reuse the same UUIDv4 "
        "idempotency_key only for retries."
    ),
    "work_item.create": "Create a WorkItem owned by the authenticated principal for formal multi-step delivery; follow with work_item.spec.create and session.link. Pass a stable UUIDv4 idempotency_key and reuse it across retries and MCP sessions.",
    "work_item.get": "Get a WorkItem visible to the authenticated principal; inspect its specification, linked sessions and activity before continuing its workflow.",
    "work_item.list": "List visible WorkItems using keyset pagination; use this first to find and resume an existing item rather than creating a duplicate.",
    "work_item.activity.list": (
        "Read a best-effort, tenant- and principal-scoped activity snapshot. "
        "Sections are independently authorized by existing read scopes. "
        "This is a local read-only operation and makes no upstream ChatGPT API calls."
    ),
    "work_item.update": "Update a non-terminal WorkItem status with optional optimistic concurrency; use for workflow progress and prefer work_item.accept for recording formal acceptance. Pass a stable UUIDv4 idempotency_key and reuse it across retries and MCP sessions.",
    "work_item.pr.bind": "Bind a GitHub pull request explicitly to a non-terminal WorkItem after the PR exists; a pull request can be bound to only one WorkItem. Reuse the same UUIDv4 idempotency_key for retries.",
    "work_item.finish": "Complete or cancel a WorkItem as its immutable owner after acceptance; terminal state, session unlink, and completion event are atomic. Stateless clients may omit session_id: the server resolves the sole active session link visible to the principal for that WorkItem and uses its session_id for Memory Adapter evidence. Zero or multiple active links fail closed with SCOPE_VIOLATION degradation; an explicit session_id (or stateful request session) is also supported. Pass a stable UUIDv4 idempotency_key and reuse it across retries and MCP sessions.",
    "work_item.spec.create": "Create the immutable, versioned specification for a formal WorkItem before assigning sessions; include objective, scope, non-goals, acceptance criteria, dependencies and required knowledge provenance. Pass a stable UUIDv4 idempotency_key.",
    "work_item.spec.get": "Retrieve a WorkItem specification by work_item_id and optional spec_version. Omit spec_version to retrieve the current specification.",
    "work_item.accept": "Record immutable acceptance after independent review, using distinct worker and reviewer assignments, an accepted Git commit SHA, evidence references and expected updated_at. Pass a stable UUIDv4 idempotency_key; follow with work_item.finish.",
    "work_item.grant": "Grant a same-tenant principal read or write access. Pass a stable UUIDv4 idempotency_key and reuse it across retries and MCP sessions.",
    "work_item.revoke": "Revoke a same-tenant principal read or write access. Pass a stable UUIDv4 idempotency_key and reuse it across retries and MCP sessions.",
    "session.link": "Link a confirmed worker or reviewer session to a visible WorkItem using its verified attempt_id; use after creating the WorkItem specification. Pass a stable UUIDv4 idempotency_key and reuse it across retries and MCP sessions.",
    "session.unlink": "Unlink only the exact active link returned by session.list. expected_link_id is mandatory to prevent a stale unlink from removing a newer link. Pass a stable UUIDv4 idempotency_key and reuse it across retries and MCP sessions.",
    "session.list": "List sessions linked to a visible WorkItem; inspect existing links before creating or linking another session.",
    "session.context": "Retrieve memory only through the authorized active session link; use to restore relevant cross-session WorkItem context before continuing.",
    "session.deliverability": (
        "Check whether a session is active, retired, or unknown. "
        "Unknown results do not disclose another WorkItem's ownership."
    ),
    "session.rotation.get": (
        "Get a session rotation run only when the authenticated principal "
        "owns its WorkItem."
    ),
    "chatgpt.session.create": (
        "Create a remote session only for context isolation or a distinct role; otherwise reuse a healthy session. Stateless HTTP requires an explicit UUIDv4 idempotency_key, reused only for retries of this create. Completion is not pushed: wait on job_id. After reconnect/auth reload, recover job_id with work_item.activity.list or chatgpt.session.list, resume the existing job, and verify with chatgpt.session.read."
    ),
    "chatgpt.session.list": (
        "List remote ChatGPT sessions owned by the authenticated principal; call before creating a session to find a healthy same-task session to reuse."
    ),
    "chatgpt.session.send": (
        "Queue a prompt and return a durable job_id; success is persistence, not a reply. "
        "Stateless HTTP requires an explicit UUIDv4 idempotency_key, reused only for retries "
        "of this send. No completion push occurs: wait on job_id, then use chatgpt.session.read. "
        "After reconnect/auth reload, recover job_id via work_item.activity.list or "
        "chatgpt.session.list and resume waiting; do not resend."
    ),
    "chatgpt.job.get": "Get one status or error diagnostic for a queued ChatGPT job; prefer chatgpt.job.wait for waiting rather than repeatedly polling this tool.",
    "chatgpt.job.wait": (
        "Block until one or more ChatGPT jobs reach terminal states (succeeded or failed). "
        "Accepts exactly one of job_id or job_ids (1..16 unique jobs). "
        "wait_mode='all' waits for all jobs; wait_mode='any' returns when any job finishes. "
        "Recommended after session.send/create: use timeout_seconds=30..60 and include_reply=false; "
        "timeout_seconds defaults to 180 (max 240). When include_reply is true, succeeded jobs "
        "include latest_reply (up to 24576 UTF-8 bytes for one job; multi-job replies share "
        "a 32768-byte budget). "
        "The server cannot wake you after your turn ends: when timed_out is true, "
        "pass the returned wait_cursor and keep waiting in the same turn instead of stopping early. "
        "A timeout, MCP reconnect, or auth reload does not change Job state or resubmit the remote POST."
    ),
    "chatgpt.session.read": (
        "Read harvested messages from a remote ChatGPT session owned by the "
        "authenticated principal. After job.wait reports completion, use limit=1 "
        "for the latest reply or after_message_id for incremental retrieval. "
        "content_offset is a zero-based Unicode character offset within each message; "
        "content_offset > 0 requires limit=1 and message_id; message_id locks "
        "pagination to one message across concurrent writes. total_chars reports the full "
        "message length; when content_truncated is true, resume at next_content_offset."
    ),
    "chatgpt.events.list": (
        "Read the authenticated principal's event outbox and per-subscription delivery "
        "snapshots. Supports page_size 1..50, an opaque tenant/principal-bound cursor, "
        "and optional name, job_id, work_item_id, status, and after_created_at filters. "
        "The cursor is valid only with the same caller and filters. is_dead_letter is "
        "true exactly when delivery_status is failed. Events without subscriptions are "
        "returned with subscription_id and delivery_status null. This tool is read-only. "
        "Available only when events_store is configured. Does not push or wake an idle AI turn. "
        "Use for event-driven outbox consumption, not as a substitute for chatgpt.job.wait."
    ),
    "chatgpt.events.ack": (
        "Acknowledge an existing event delivery as delivered or failed. subscription_id "
        "selects one delivery; when omitted, all current deliveries for the event are "
        "acknowledged atomically. Reuse the same UUIDv4 idempotency_key for retries of "
        "the same event, subscription selection, and outcome. Idempotency is recorded per "
        "event delivery. A conflicting acknowledgement, stale dispatcher lease, or "
        "generation change returns CONFLICT. Acknowledgement only changes event_deliveries "
        "to delivered or failed; it never changes event_outbox, deletes events, or resends "
        "callbacks. No create, update, delete, redeliver, or subscription-management tools "
        "are exposed through this interface. Use for event-driven delivery acknowledgement, "
        "not as a substitute for chatgpt.job.wait."
    ),
}


_ERROR_MESSAGES = {
    "INVALID_ARGUMENT": "invalid arguments",
    "UNAUTHENTICATED": "authentication failed",
    "PERMISSION_DENIED": "insufficient permission",
    "NOT_FOUND": "resource is not available",
    "CONFLICT": "operation conflicts with the current state",
    "OUTCOME_UNKNOWN": "remote side effect may have occurred; reconcile before retrying",
    "INDETERMINATE": "database mutation may still commit; inspect the same operation before retrying",
    "QUARANTINED_SESSION": "session is not confirmed or is quarantined",
    "RESOURCE_EXHAUSTED": "resource limit exceeded",
    "DEPENDENCY_UNAVAILABLE": "required dependency is unavailable",
    "SERVICE_UNAVAILABLE": "service is temporarily unavailable",
    "TIMEOUT": "operation timed out",
    "TERMINAL_VERSION_REGRESSION": "an older Job terminal event cannot be acknowledged",
    "TERMINAL_VERSION_GAP": "Job terminal event versions are not contiguous",
    "INTERNAL": "internal error",
    "OWNERSHIP_PERSIST_FAILED": "session owner could not be persisted",
}

_RETRYABLE = {
    "INVALID_ARGUMENT": False,
    "UNAUTHENTICATED": False,
    "PERMISSION_DENIED": False,
    "NOT_FOUND": False,
    "CONFLICT": False,
    "OUTCOME_UNKNOWN": False,
    "INDETERMINATE": False,
    "QUARANTINED_SESSION": False,
    "RESOURCE_EXHAUSTED": True,
    "DEPENDENCY_UNAVAILABLE": True,
    "SERVICE_UNAVAILABLE": True,
    "TIMEOUT": True,
    "INTERNAL": False,
    "OWNERSHIP_PERSIST_FAILED": False,
}


#: Secret shapes that must never reach ``error.details``.
#:
#: Order matters: URL userinfo and query first (they hide ``?token=`` before
#: the key-value rule can trip over the URL), then the auth schemes, then
#: ``key<sep>value`` in both quoted (JSON) and bare (header/query) forms.
#:
#: Every quantifier is bounded on purpose. The first version used
#: ``(?:[a-z0-9]+[-_])*`` and ``(?:(?!\2).)*``, which are O(n^2) per start
#: offset: a 64 KiB body took 18.6 s. The bounds are the real fix; the prefix
#: slice in ``_redact`` is only the belt to that suspenders.
_KEY_NAME = (
    r"(?:[a-z0-9]{1,16}[-_]){0,4}"
    r"(?:token|password|passwd|secret|api[-_]?key|apikey|hmac|signature"
    r"|authorization|cookie|key)"
)

#: ``=``, ``=>`` and ``:`` / ``::`` / ``::=`` are the same delimiter in the wild.
_SEPARATOR = r"\s*(?::+=?|=>|=)\s*"

_KV_QUOTED = re.compile(
    r"(?i)([\"']?" + _KEY_NAME + r"[\"']?" + _SEPARATOR + r")"
    r"([\"'])(?:(?!\2).){0,2048}\2"
)

_KV_BARE = re.compile(
    r"(?i)\b(" + _KEY_NAME + r")" + _SEPARATOR
    + r"(?!bearer\b|basic\b|digest\b)[^\s,;&\"'}\]\[]+"
)

#: Three dot-separated segments: a JWT, whose ``.`` the char class excludes.
#: The lookbehind keeps the engine from restarting inside one long run (that
#: alone was O(n^2): 44 ms of the 65 KiB budget), and the segment caps bound
#: the backtracking that remains.
_JWT = re.compile(
    r"(?<![A-Za-z0-9_-])"
    r"[A-Za-z0-9_-]{8,1024}\.[A-Za-z0-9_-]{8,1024}\.[A-Za-z0-9_-]{1,1024}"
)

#: Module paths, host names and identifiers share the dotted shape, so a shape
#: match alone is not evidence. A real JWT is either long (header 36 + payload
#: + signature 43 > 64 chars) or starts with ``eyJ`` -- base64url of ``{"``,
#: which is how every JWT header begins. Trade-off: a short, non-``eyJ`` token
#: is left readable; among the dotted strings we do see, that is always a
#: path or a host, never a credential.
JWT_MIN_TOTAL_CHARS = 64


def _mask_jwt(match: "re.Match[str]") -> str:
    value = match.group(0)

    if len(value) >= JWT_MIN_TOTAL_CHARS or value.startswith("eyJ"):
        return "[redacted]"

    return value

_ENTROPY = re.compile(r"[A-Za-z0-9+/=_~-]{32,}")

_ENTROPY_CLASSES = (
    re.compile(r"[A-Z]"),
    re.compile(r"[a-z]"),
    re.compile(r"[0-9]"),
)

#: A run counts as a credential only if it carries a base64 symbol, or both an
#: uppercase letter and a digit. CamelCase exception names (32+ chars, no
#: digit) and ordinary lowercase prose are therefore left readable. Trade-off:
#: a pure lowercase hex token is no longer caught here, but it always arrives
#: as ``token=<hex>``, which _KV_BARE already covers.
_HAS_BASE64_SYMBOL = re.compile(r"[+/=~]")
_HAS_UPPER = re.compile(r"[A-Z]")
_HAS_DIGIT = re.compile(r"[0-9]")


def _mask_entropy(match: "re.Match[str]") -> str:
    """Mask a long opaque token, keeping long identifiers readable."""
    value = match.group(0)
    classes = sum(1 for pattern in _ENTROPY_CLASSES if pattern.search(value))

    if classes < 2:
        return value

    if _HAS_BASE64_SYMBOL.search(value):
        return "[redacted]"

    if _HAS_UPPER.search(value) and _HAS_DIGIT.search(value):
        return "[redacted]"

    return value


_REDACTIONS = (
    (
        # Any scheme, including scheme-relative ``//user:pw@host``. No
        # lookbehind: it was defeated by a preceding word character
        # (``x//user:pw@``), and the scheme prefix is bounded to keep this
        # linear. Accepted collateral: ``path=/a//b@c`` becomes
        # ``/a//[redacted]@c`` -- a bare ``//x@`` in prose is rare enough to
        # trade for zero missed userinfo.
        re.compile(r"(?i)((?:[a-z][a-z0-9+.\-]{0,15}:)?//)([^/@\s]*)@"),
        r"\1[redacted]@",
    ),
    (
        # Drop the query string of any URL: it is where tokens travel.
        re.compile(r"(?i)\b(https?://[^\s?#]+)\?[^\s#\"']*"),
        r"\1?[redacted]",
    ),
    (
        re.compile(r"(?i)\b(bearer|basic|digest)\s+[^\s,;\"']+"),
        r"\1 [redacted]",
    ),
    (
        _JWT,
        _mask_jwt,
    ),
    (
        _KV_QUOTED,
        lambda match: match.group(1) + match.group(2) + "[redacted]" + match.group(2),
    ),
    (
        _KV_BARE,
        r"\1=[redacted]",
    ),
    (
        _ENTROPY,
        _mask_entropy,
    ),
)

#: Owner cap on ``error.details.detail``.
MAX_DETAIL_CHARS = 512

#: A rejected call reports at most this many argument errors.
MAX_ARGUMENT_ERRORS = 10

#: Regex work is capped before the 512-char trim. A secret straddling this
#: boundary can be cut in half, which is why the quantifier bounds above are
#: the primary defence and this slice is only the fallback.
MAX_REDACT_INPUT_CHARS = 8192


def _redact(text: str) -> str:
    """Strip credentials, URL query strings and excess length from text."""
    if not isinstance(text, str) or not text:
        return ""

    text = text[:MAX_REDACT_INPUT_CHARS]

    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)

    return text[:MAX_DETAIL_CHARS]


def _json_bytes(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def _success(data: Any, request_id: str) -> Dict[str, Any]:
    return {
        "ok": True,
        "data": data,
        "meta": {
            "request_id": request_id,
            "contract_version": "0.1",
        },
    }


def _error(
    code: str,
    request_id: str,
    details: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    if code not in _ERROR_MESSAGES:
        code = "INTERNAL"

    return {
        "ok": False,
        "error": {
            "code": code,
            "message": _ERROR_MESSAGES[code],
            "retryable": _RETRYABLE[code],
            "details": details or {},
        },
        "meta": {
            "request_id": request_id,
            "contract_version": "0.1",
        },
    }


class _ArgumentError(ValueError):
    """A schema rejection that names the fields, never the supplied values."""

    def __init__(self, errors: Sequence[Mapping[str, str]]) -> None:
        self.errors = [dict(error) for error in list(errors)[:MAX_ARGUMENT_ERRORS]]
        super().__init__(
            "; ".join(
                "%s: %s" % (error["field"], error["reason"])
                for error in self.errors
            )
        )


def _field_path(prefix: str, name: str) -> str:
    """Dotted path for nested arguments; flat schemas pass an empty prefix."""
    return name if not prefix else prefix + "." + name


def _check_value(
    path: str,
    value: Any,
    rule: Mapping[str, Any],
    errors: list,
) -> None:
    """Record every constraint ``value`` breaks, without quoting ``value``."""
    expected = rule.get("type")

    if expected == "string":
        if not isinstance(value, str):
            errors.append({
                "field": path,
                "reason": "type mismatch: expected string",
            })
            return

        minimum = rule.get("minLength", 0)
        if len(value) < minimum:
            errors.append({
                "field": path,
                "reason": "too short: minLength %d" % minimum,
            })

        maximum = rule.get("maxLength")
        if maximum is not None and len(value) > maximum:
            errors.append({
                "field": path,
                "reason": "too long: maxLength %d" % maximum,
            })

        if "enum" in rule and value not in rule["enum"]:
            errors.append({"field": path, "reason": "not in enum"})

        if "pattern" in rule and re.fullmatch(rule["pattern"], value) is None:
            errors.append({
                "field": path,
                "reason": "does not match pattern %s" % rule["pattern"],
            })

    elif expected == "integer":
        if isinstance(value, bool) or not isinstance(value, int):
            errors.append({
                "field": path,
                "reason": "type mismatch: expected integer",
            })
            return

        if "minimum" in rule and value < rule["minimum"]:
            errors.append({
                "field": path,
                "reason": "below minimum %d" % rule["minimum"],
            })

        if "maximum" in rule and value > rule["maximum"]:
            errors.append({
                "field": path,
                "reason": "above maximum %d" % rule["maximum"],
            })

    elif expected == "boolean":
        if not isinstance(value, bool):
            errors.append({
                "field": path,
                "reason": "type mismatch: expected boolean",
            })


def _argument_details(exc: _ArgumentError) -> Dict[str, Any]:
    """Owner shape: ``detail`` (first error) plus the full ``errors`` list."""
    errors = [
        {"field": _redact(error["field"]), "reason": _redact(error["reason"])}
        for error in exc.errors
    ]

    if not errors:
        return {}

    return {
        "detail": "%s: %s" % (errors[0]["field"], errors[0]["reason"]),
        "errors": errors,
    }


def _request_scoped_idempotency_key(
    name: str,
    principal: Any,
    request_id: str,
    session_id: Optional[str] = None,
) -> str:
    """Derive a deterministic UUID-shaped opaque key for an exact RPC replay.

    The first 16 bytes of SHA-256 over the request tuple are formatted with
    UUIDv4 version/variant bits for compatibility; the key is deterministic,
    not a randomly generated standards UUIDv4. Explicit caller keys remain
    preferred. Legacy connectors that omit the key
    still get transport-level deduplication: the same principal, MCP session,
    tool and JSON-RPC request id produce the same Sender idempotency key. A new
    JSON-RPC request id is a new user intent.
    """
    material = "\0".join((
        str(principal.tenant_id),
        str(principal.principal_id),
        str(session_id or ""),
        str(name),
        str(request_id),
    )).encode("utf-8")
    digest = hashlib.sha256(material).digest()[:16]
    return str(uuid.UUID(bytes=digest, version=4))


def _mcp_session_id(request: Any) -> Optional[str]:
    """Return the Streamable HTTP session id, if this request has one."""
    scope = getattr(request, "scope", None)
    if not isinstance(scope, Mapping):
        return None
    for header_name, header_value in scope.get("headers", ()):
        if isinstance(header_name, str):
            normalized_name = header_name.lower()
        else:
            normalized_name = bytes(header_name).lower().decode("ascii", "ignore")
        if normalized_name == "mcp-session-id":
            if isinstance(header_value, str):
                return header_value
            return bytes(header_value).decode("utf-8", "replace")
    return None


def _validate_arguments(name: str, arguments: Any) -> Dict[str, Any]:
    if name not in TOOL_SCHEMAS:
        raise ValueError("unknown tool")
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, Mapping):
        raise ValueError("arguments must be an object")

    schema = TOOL_SCHEMAS[name]
    properties = schema["properties"]
    supplied = dict(arguments)
    if name == "chatgpt.job.wait":
        has_single = "job_id" in supplied
        has_multiple = "job_ids" in supplied
        if has_single == has_multiple:
            raise ValueError("exactly one of job_id or job_ids must be provided")

    if any(key not in properties for key in supplied):
        raise ValueError("unknown argument")
    for key in schema.get("required", ()):
        if key not in supplied:
            raise ValueError("required argument missing")

    for key, value in supplied.items():
        rule = properties[key]
        expected = rule.get("type")
        if expected == "string":
            if not isinstance(value, str):
                raise ValueError("string argument required")
            if len(value) < rule.get("minLength", 0):
                raise ValueError("string argument too short")
            if len(value) > rule.get("maxLength", 2 ** 31):
                raise ValueError("string argument too long")
            if "enum" in rule and value not in rule["enum"]:
                raise ValueError("string argument is not an allowed value")
            if "pattern" in rule:
                if re.fullmatch(rule["pattern"], value) is None:
                    raise ValueError("string argument has invalid format")
        elif expected == "integer":
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError("integer argument required")
            if value < rule.get("minimum", value):
                raise ValueError("integer argument below minimum")
            if value > rule.get("maximum", value):
                raise ValueError("integer argument above maximum")
        elif expected == "number":
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError("number argument required")
            if not math.isfinite(value):
                raise ValueError("number argument must be finite")
            if value < rule.get("minimum", value):
                raise ValueError("number argument below minimum")
            if value > rule.get("maximum", value):
                raise ValueError("number argument above maximum")
        elif expected == "boolean":
            if not isinstance(value, bool):
                raise ValueError("boolean argument required")
        elif expected == "array":
            if not isinstance(value, list):
                raise ValueError("array argument required")
            if len(value) < rule.get("minItems", 0):
                raise ValueError("array argument has too few items")
            if len(value) > rule.get("maxItems", 2**31):
                raise ValueError("array argument has too many items")
            if rule.get("uniqueItems") and len(value) != len(set(value)):
                raise ValueError("array argument contains duplicate items")
            item_rule = rule.get("items", {})
            for item in value:
                if not isinstance(item, str):
                    raise ValueError("array item must be a string")
                if "pattern" in item_rule and re.fullmatch(item_rule["pattern"], item) is None:
                    raise ValueError("array item has invalid format")

    if "page_size" in properties and "page_size" not in supplied:
        supplied["page_size"] = DEFAULT_PAGE_SIZE
    if name == "session.list" and "include_unlinked" not in supplied:
        supplied["include_unlinked"] = False
    if name == "session.context" and "limit" not in supplied:
        supplied["limit"] = MAX_CONTEXT_ENTRIES
    if name == "work_item.activity.list":
        supplied.setdefault("recent_window_days", 7)
        supplied.setdefault("work_items_limit", 20)
        supplied.setdefault("conversations_limit", 20)
        supplied.setdefault("jobs_per_conversation", 3)
        supplied.setdefault("include_terminal_work_items", False)
    if "account" in properties and "account" not in supplied:
        supplied["account"] = "auto"
    if name == "chatgpt.session.read" and "limit" not in supplied:
        supplied["limit"] = 20
    if name == "chatgpt.session.read":
        supplied.setdefault("content_offset", 0)
        if supplied["content_offset"] > 0 and supplied["limit"] != 1:
            raise ValueError("content_offset > 0 requires limit=1")
        if supplied["content_offset"] > 0 and not supplied.get("message_id"):
            raise ValueError("content_offset > 0 requires message_id")
    if name == "chatgpt.job.wait":
        supplied.setdefault("timeout_seconds", 180)
        supplied.setdefault("wait_mode", "all")
        supplied.setdefault("include_reply", True)
    if name == "session.context" and not supplied["query"].strip():
        raise ValueError("query must not be blank")
    if name == "work_item.create":
        supplied.setdefault("kind", "development")
        issue_fields = (
            "repository_full_name", "issue_number", "issue_url",
        )
        present = [field in supplied for field in issue_fields]
        if any(present) and not all(present):
            raise ValueError("issue reference fields must be supplied together")
        if supplied["kind"] == "development" and not all(present):
            raise ValueError(
                "development WorkItems require a complete GitHub issue reference"
            )
    if name == "work_item.update" and not any(
        field in supplied for field in ("status", "title", "summary")
    ):
        raise ValueError(
            "at least one of status, title, or summary is required"
        )
    if name == "work_item.spec.create":
        supplied.setdefault("dependency_work_item_ids", [])
        supplied.setdefault("schema_version", 1)
    return supplied


def _record_dict(value: Any) -> Any:
    if value is None:
        return None

    if is_dataclass(value):
        return asdict(value)

    if isinstance(value, (str, int, float, bool)):
        return value

    if isinstance(value, dict):
        return {
            str(key): _record_dict(item)
            for key, item in value.items()
        }

    if isinstance(value, (list, tuple)):
        return [_record_dict(item) for item in value]

    return str(value)


def _page_dict(page: Any) -> Dict[str, Any]:
    return {
        "items": [_record_dict(item) for item in page],
        "next_cursor": getattr(page, "next_cursor", None),
    }


JOB_STATUSES = ("queued", "running", "succeeded", "failed")
MESSAGE_ROLES = ("user", "assistant")


def _require_object(payload: Any) -> Mapping[str, Any]:
    if not isinstance(payload, Mapping):
        raise _ProtocolError("dependency response must be an object")
    return payload


def _require_text(
    payload: Mapping[str, Any],
    key: str,
    *,
    max_chars: int = 1024,
) -> str:
    value = payload.get(key)

    if not isinstance(value, str) or not value or len(value) > max_chars:
        raise _ProtocolError(
            "dependency response field %s is invalid" % key
        )

    return value


def _optional_text(
    payload: Mapping[str, Any],
    key: str,
    *,
    max_chars: int = 1024,
) -> Optional[str]:
    value = payload.get(key)

    if value is None:
        return None

    if not isinstance(value, str) or len(value) > max_chars:
        raise _ProtocolError(
            "dependency response field %s is invalid" % key
        )

    return value


def _optional_int(
    payload: Mapping[str, Any],
    key: str,
) -> Optional[int]:
    value = payload.get(key)

    if value is None:
        return None

    if isinstance(value, bool) or not isinstance(value, int):
        raise _ProtocolError(
            "dependency response field %s is invalid" % key
        )

    return value


def _job_status(payload: Mapping[str, Any]) -> str:
    status = payload.get("status")

    if status not in JOB_STATUSES:
        raise _ProtocolError("dependency response job status is invalid")

    return status


def _project_job_submission(
    payload: Any,
    operation: str,
) -> Dict[str, Any]:
    payload = _require_object(payload)

    projected = {
        "job_id": _require_text(payload, "job_id", max_chars=64),
        "operation": operation,
        "status": _job_status(payload),
        "created_at": _require_text(payload, "created_at", max_chars=64),
    }

    if operation == "session.send":
        projected["conversation_id"] = _optional_text(
            payload,
            "conversation_id",
            max_chars=64,
        )

    return projected


def _project_job(payload: Any) -> Dict[str, Any]:
    payload = _require_object(payload)

    terminal_version = payload.get("terminal_version")
    if (
        isinstance(terminal_version, bool)
        or not isinstance(terminal_version, int)
        or terminal_version < 0
    ):
        raise _ProtocolError("dependency job terminal_version is malformed")

    result = payload.get("result")

    if result is not None:
        result = _require_object(result)
        receipt_durable = result.get("receipt_durable", False)
        if not isinstance(receipt_durable, bool):
            raise _ProtocolError("dependency job receipt_durable is malformed")
        reply_sha256 = _optional_text(result, "reply_sha256", max_chars=64)
        if reply_sha256 is not None and not re.fullmatch(r"[0-9a-f]{64}", reply_sha256):
            raise _ProtocolError("dependency job reply_sha256 is malformed")
        result = {
            "message_id": _optional_text(result, "message_id", max_chars=256),
            "assistant_message_count": _optional_int(
                result, "assistant_message_count"
            ),
            "response_chars": _optional_int(result, "response_chars"),
            "turn_id": _optional_text(result, "turn_id", max_chars=64),
            "reply_state": _optional_text(result, "reply_state", max_chars=32),
            "reply_source": _optional_text(result, "reply_source", max_chars=32),
            "reply_chars": _optional_int(result, "reply_chars"),
            "reply_sha256": reply_sha256,
            "receipt_durable": receipt_durable,
            "receipt_version": _optional_int(result, "receipt_version"),
        }

    error = payload.get("error")

    if error is not None:
        error = _require_object(error)
        retryable = error.get("retryable")

        if not isinstance(retryable, bool):
            raise _ProtocolError("dependency job error is malformed")

        error = {
            "code": _require_text(error, "code", max_chars=64),
            "retryable": retryable,
        }

    outcome_unknown = payload.get("outcome_unknown", False)
    if not isinstance(outcome_unknown, bool):
        raise _ProtocolError("dependency job outcome_unknown is malformed")
    if outcome_unknown and error is not None:
        error["retryable"] = False

    projected = {
        "job_id": _require_text(payload, "job_id", max_chars=64),
        "operation": _require_text(payload, "operation", max_chars=32),
        "status": _job_status(payload),
        "terminal_version": terminal_version,
        "conversation_id": _optional_text(
            payload, "conversation_id", max_chars=64
        ),
        "created_at": _require_text(payload, "created_at", max_chars=64),
        "started_at": _optional_text(payload, "started_at", max_chars=64),
        "completed_at": _optional_text(payload, "completed_at", max_chars=64),
        "result": result,
        "error": error,
        "outcome_unknown": outcome_unknown,
    }
    if "latest_reply" in payload:
        latest_reply = payload["latest_reply"]
        reply_truncated = payload.get(
            "latest_reply_truncated", payload.get("reply_truncated", False)
        )
        if not isinstance(latest_reply, str) or len(latest_reply) > 32768:
            raise _ProtocolError("dependency job latest_reply is malformed")
        if not isinstance(reply_truncated, bool):
            raise _ProtocolError("dependency job reply_truncated is malformed")
        projected["latest_reply"] = latest_reply
        projected["reply_truncated"] = reply_truncated
        projected["latest_reply_truncated"] = reply_truncated
    if "phase" in payload:
        projected["phase"] = _optional_text(payload, "phase", max_chars=32)
    if "elapsed_seconds" in payload:
        elapsed_seconds = _optional_int(payload, "elapsed_seconds")
        if elapsed_seconds is not None and elapsed_seconds < 0:
            raise _ProtocolError("dependency job elapsed_seconds is malformed")
        projected["elapsed_seconds"] = elapsed_seconds
    if "age_seconds" in payload:
        age_seconds = _optional_int(payload, "age_seconds")
        if age_seconds is not None and age_seconds < 0:
            raise _ProtocolError("dependency job age_seconds is malformed")
        projected["age_seconds"] = age_seconds
    if "harvest_attempts" in payload:
        harvest_attempts = _optional_int(payload, "harvest_attempts")
        if harvest_attempts is not None and harvest_attempts < 0:
            raise _ProtocolError("dependency job harvest_attempts is malformed")
        projected["harvest_attempts"] = harvest_attempts
    if "next_harvest_at" in payload:
        projected["next_harvest_at"] = _optional_text(
            payload, "next_harvest_at", max_chars=64
        )
    if "worker_heartbeat_stale" in payload:
        stale = payload["worker_heartbeat_stale"]
        if stale is not None and not isinstance(stale, bool):
            raise _ProtocolError("dependency job worker_heartbeat_stale is malformed")
        projected["worker_heartbeat_stale"] = stale
    if "account_cooldown_remaining_seconds" in payload:
        cooldown_rem = payload["account_cooldown_remaining_seconds"]
        if cooldown_rem is not None:
            if (
                isinstance(cooldown_rem, bool)
                or not isinstance(cooldown_rem, (int, float))
                or not math.isfinite(cooldown_rem)
                or cooldown_rem < 0
            ):
                raise _ProtocolError(
                    "dependency job account_cooldown_remaining_seconds is malformed"
                )
            cooldown_rem = round(float(cooldown_rem), 1)
        projected["account_cooldown_remaining_seconds"] = cooldown_rem
    if "stall_warning" in payload:
        stall_warning = payload["stall_warning"]
        if not isinstance(stall_warning, bool):
            raise _ProtocolError("dependency job stall_warning is malformed")
        projected["stall_warning"] = stall_warning
    if "stall_reason" in payload:
        projected["stall_reason"] = _optional_text(
            payload, "stall_reason", max_chars=64
        )
    return projected


def _project_sessions(payload: Any) -> Dict[str, Any]:
    payload = _require_object(payload)
    items = payload.get("items")

    if not isinstance(items, list):
        raise _ProtocolError("dependency session list has no items")

    projected = []

    for item in items:
        item = _require_object(item)

        projected.append({
            "conversation_id": _require_text(
                item, "conversation_id", max_chars=64
            ),
            "account": _optional_text(item, "account", max_chars=32),
            "created_at": _optional_text(item, "created_at", max_chars=64),
            "last_message_at": _optional_text(
                item, "last_message_at", max_chars=64
            ),
            "message_count": _optional_int(item, "message_count"),
        })

    return {
        "items": projected,
        "next_cursor": _optional_text(
            payload, "next_cursor", max_chars=MAX_CURSOR_CHARS
        ),
    }


def _project_messages(payload: Any) -> Dict[str, Any]:
    payload = _require_object(payload)
    messages = payload.get("messages")

    if not isinstance(messages, list):
        raise _ProtocolError("dependency message list has no messages")

    projected = []

    for message in messages:
        message = _require_object(message)
        role = message.get("role")

        if role not in MESSAGE_ROLES:
            raise _ProtocolError("dependency message role is invalid")

        content = message.get("content")

        if not isinstance(content, str):
            raise _ProtocolError("dependency message content is invalid")

        projected_message = {
            "message_id": _require_text(
                message, "message_id", max_chars=256
            ),
            "role": role,
            "content": content,
            "created_at": _optional_text(
                message, "created_at", max_chars=64
            ),
        }
        if "content_truncated" in message:
            truncated = message["content_truncated"]
            if not isinstance(truncated, bool):
                raise _ProtocolError("dependency message content_truncated is malformed")
            projected_message["content_truncated"] = truncated
        if "next_content_offset" in message:
            next_offset = _optional_int(message, "next_content_offset")
            if next_offset is None or next_offset <= 0:
                raise _ProtocolError("dependency message next_content_offset is malformed")
            projected_message["next_content_offset"] = next_offset
        if projected_message.get("content_truncated") and "next_content_offset" not in projected_message:
            raise _ProtocolError("truncated dependency message has no next_content_offset")
        if "total_chars" in message:
            total_chars = _optional_int(message, "total_chars")
            if total_chars is None or total_chars < 0:
                raise _ProtocolError("dependency message total_chars is malformed")
            projected_message["total_chars"] = total_chars
        if projected_message.get("content_truncated") and "total_chars" not in projected_message:
            raise _ProtocolError("truncated dependency message has no total_chars")
        projected.append(projected_message)

    complete = payload.get("complete")

    if not isinstance(complete, bool):
        raise _ProtocolError(
            "dependency did not report harvest completeness"
        )

    result = {
        "conversation_id": _require_text(
            payload, "conversation_id", max_chars=64
        ),
        "messages": projected,
        "next_after_message_id": _optional_text(
            payload, "next_after_message_id", max_chars=256
        ),
        "complete": complete,
    }
    if "content_truncated" in payload:
        if not isinstance(payload["content_truncated"], bool):
            raise _ProtocolError("dependency content_truncated is malformed")
        result["content_truncated"] = payload["content_truncated"]
    if "total_chars" in payload:
        total_chars = _optional_int(payload, "total_chars")
        if total_chars is None or total_chars < 0:
            raise _ProtocolError("dependency total_chars is malformed")
        result["total_chars"] = total_chars
    if "content_message_id" in payload:
        result["content_message_id"] = _require_text(
            payload, "content_message_id", max_chars=256
        )
    if "next_content_offset" in payload:
        next_offset = _optional_int(payload, "next_content_offset")
        if next_offset is None or next_offset <= 0:
            raise _ProtocolError("dependency next_content_offset is malformed")
        result["next_content_offset"] = next_offset
    if "next_content_offset" in result and (
        "content_message_id" not in result or "total_chars" not in result
    ):
        raise _ProtocolError("content pagination metadata is incomplete")
    return result


def _detail(detail: str) -> Dict[str, Any]:
    """Owner-frozen ``error.details`` shape for a real exception message."""
    return {"detail": detail} if detail else {}


def _exception_code(exc: BaseException) -> Tuple[str, Dict[str, Any]]:
    if isinstance(exc, _ProtocolError):
        return "INTERNAL", {}

    if isinstance(exc, _ArgumentError):
        # Argument rejection is the one place where naming the field is the
        # whole diagnostic value; the value itself is never echoed.
        return "INVALID_ARGUMENT", _argument_details(exc)

    if isinstance(exc, SessionOpsError):
        code = getattr(exc, "code", None)
        detail = _detail(_redact(str(exc)))
        if code in _ERROR_MESSAGES:
            return code, detail
        return "INTERNAL", detail

    if isinstance(exc, AuthenticationError):
        if getattr(exc, "category", "") == "dependency_unavailable":
            return "DEPENDENCY_UNAVAILABLE", {}

        return "UNAUTHENTICATED", {}

    if isinstance(exc, ScopeError):
        return "PERMISSION_DENIED", {
            "required_scopes": list(exc.required),
        }

    if isinstance(exc, NotAuthorized):
        return "NOT_FOUND", {}

    if isinstance(exc, (QuarantineNotCleared, UnconfirmedSession)):
        return "QUARANTINED_SESSION", {}

    if isinstance(exc, InvalidGitHubIssueRef):
        return "INVALID_ARGUMENT", {}
    if isinstance(exc, InvalidWorkItemKind):
        return "INVALID_ARGUMENT", {}

    if isinstance(exc, DuplicateGitHubIssueRef):
        return "CONFLICT", {
            "reason": "github_issue_already_linked",
            "detail": _detail(_redact(str(exc))),
        }

    if isinstance(exc, (InvalidTransition, SessionAlreadyLinked)):
        return "CONFLICT", {}

    if isinstance(exc, PrincipalDirectoryUnavailable):
        return "DEPENDENCY_UNAVAILABLE", {}

    if isinstance(
        exc,
        (InvalidIdentifier, InvalidPrincipal, ValueError, TypeError),
    ):
        return "INVALID_ARGUMENT", {}

    if isinstance(exc, _IndeterminateOperation):
        return "INDETERMINATE", {
            "outcome": "indeterminate",
            "retry_with_same_idempotency_key": True,
        }
    if isinstance(exc, _ResourceExhausted):
        return "RESOURCE_EXHAUSTED", {}
    if isinstance(exc, _DeadlineExceeded):
        return "TIMEOUT", {}

    if isinstance(exc, sqlite3.OperationalError):
        message = str(exc).lower()

        if "locked" in message or "busy" in message:
            return "RESOURCE_EXHAUSTED", {}

        return "INTERNAL", {}

    adapter_code = getattr(exc, "code", None)

    if adapter_code == "ADAPTER_TIMEOUT":
        return "TIMEOUT", {}

    if adapter_code in ("ADAPTER_UNAVAILABLE", "ADAPTER_CRASHED"):
        return "DEPENDENCY_UNAVAILABLE", {}

    if adapter_code == "SCOPE_VIOLATION":
        return "INTERNAL", {}

    if isinstance(exc, TimeoutError):
        return "TIMEOUT", {}

    if isinstance(exc, AuthorityError):
        message = str(exc).lower()

        if "indeterminate" in message:
            return "INDETERMINATE", {
                "outcome": "indeterminate",
                "reconciliation_required": True,
            }
        if "changed" in message or "conflict" in message:
            return "CONFLICT", {}
        if "operation receipt" in message:
            return "INTERNAL", {}

        return "INVALID_ARGUMENT", {}

    return "INTERNAL", {}


def _read_bool_env(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    value = raw.strip().lower()
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off", ""):
        return False
    raise ValueError("%s must be a boolean" % name)


class MCPToolService:
    """Dispatch frozen MCP tools through the authorized service layer."""

    _CHATGPT_TOOLS = frozenset({
        "chatgpt.session.create",
        "chatgpt.session.list",
        "chatgpt.session.send",
        "chatgpt.job.get",
        "chatgpt.job.wait",
        "chatgpt.session.read",
    })

    def __init__(
        self,
        store: Any,
        *,
        memory_adapter: Optional[Sequence[str]] = None,
        session_ops: Any = None,
        work_item_submit_enabled: Optional[bool] = None,
        events_store: Any = None,
        memory_capability_key: bytes | None = None,
        memory_capability_signer: Any = None,
        memory_capability_enabled: bool | None = None,
    ):
        if store is None:
            raise ValueError("SecureWorkItemStore is required")

        self.store = store
        self.events_store = events_store

        from src.session_ops.memory_adapter_client import (
            resolve_memory_capability_enabled,
        )

        memory_capability_enabled = resolve_memory_capability_enabled(
            memory_capability_enabled,
            key=memory_capability_key,
            signer=memory_capability_signer,
        )

        if not memory_capability_enabled:
            self.memory_capability_enabled = False
            self.memory_capability_key = None
            self.memory_capability_signer = None
        else:
            if (memory_capability_enabled and memory_capability_key is None
                    and memory_capability_signer is None):
                raw_key = (
                    os.environ.get("SO_MCP_MEMORY_CAPABILITY_KEY") or ""
                ).strip()
                if not raw_key:
                    key_file = (
                        os.environ.get("SO_MCP_MEMORY_CAPABILITY_KEY_FILE") or ""
                    ).strip()
                    if key_file:
                        from pathlib import Path
                        try:
                            raw_key = Path(key_file).read_text(
                                encoding="utf-8"
                            ).strip()
                        except (OSError, UnicodeError) as exc:
                            raise ValueError(
                                f"failed to read SO_MCP_MEMORY_CAPABILITY_KEY_FILE: {exc}"
                            ) from exc
                if raw_key:
                    try:
                        memory_capability_key = bytes.fromhex(raw_key)
                    except ValueError as exc:
                        raise ValueError("SO_MCP_MEMORY_CAPABILITY_KEY must be hex encoded") from exc
            if memory_capability_signer is not None and not callable(memory_capability_signer):
                raise ValueError("memory_capability_signer must be callable")
            if memory_capability_enabled and memory_capability_key is None and memory_capability_signer is None:
                raise ValueError("capability mode requires SO_MCP_MEMORY_CAPABILITY_KEY or a signer")
            if memory_capability_key is not None and (
                not isinstance(memory_capability_key, bytes) or len(memory_capability_key) < 32
            ):
                raise ValueError("memory capability signing key must contain at least 32 bytes")
            self.memory_capability_enabled = True
            self.memory_capability_key = memory_capability_key
            self.memory_capability_signer = memory_capability_signer

        if memory_adapter is None:
            self.memory_adapter_command = None
        else:
            if isinstance(memory_adapter, (str, bytes)):
                raise ValueError(
                    "memory_adapter must be a command sequence"
                )

            command = tuple(memory_adapter)

            if not command or not all(
                isinstance(part, str) and part
                for part in command
            ):
                raise ValueError("memory_adapter command is invalid")

            self.memory_adapter_command = command

        if work_item_submit_enabled is None:
            self.work_item_submit_enabled = _read_bool_env(
                "SO_MCP_WORK_ITEM_SUBMIT_ENABLED", default=False
            )
        elif isinstance(work_item_submit_enabled, bool):
            self.work_item_submit_enabled = work_item_submit_enabled
        else:
            raise ValueError("work_item_submit_enabled must be a boolean")

        self.session_ops = session_ops

        if self.session_ops is not None:
            self._validate_session_ops(self.session_ops)
            # Share the already validated stdio adapter configuration with the
            # durable worker; never open a second DB or bypass the store lock.
            self.session_ops.memory_adapter_command = self.memory_adapter_command
            self.session_ops.memory_capability_key = self.memory_capability_key
            self.session_ops.memory_capability_signer = self.memory_capability_signer
            self.session_ops.memory_capability_enabled = self.memory_capability_enabled

    def list_tool_names(self) -> Tuple[str, ...]:
        """Return only tools whose optional backing dependencies are configured."""
        return tuple(
            name
            for name in TOOL_SCHEMAS
            if (name != "work_item.submit" or self.work_item_submit_enabled)
            and (name != "work_item.pr.bind" or self.events_store is not None)
            and (
                name not in ("chatgpt.events.list", "chatgpt.events.ack")
                or self.events_store is not None
            )
        )

    @staticmethod
    def _validate_session_ops(session_ops: Any) -> None:
        required_methods = (
            "enqueue",
            "get_job",
            "list_sessions",
            "read_session",
        )

        if not all(
            callable(getattr(session_ops, method, None))
            for method in required_methods
        ):
            raise ValueError(
                "session_ops client must implement the local Session Ops interface"
            )

    @staticmethod
    def _run_db(function: Any, *, mutation: bool = False) -> Any:
        timeout = DB_DEADLINE_SECONDS
        request_deadline = _ACTIVE_REQUEST_DEADLINE.get()
        if request_deadline is not None:
            remaining = (
                request_deadline - time.monotonic() - DB_OUTER_HEADROOM_SECONDS
            )
            if remaining <= 0:
                raise _DeadlineExceeded(
                    "request deadline exceeded before database operation"
                )
            timeout = min(timeout, remaining)
        if not _DB_SLOTS.acquire(blocking=False):
            raise _ResourceExhausted("database operation capacity is full")
        try:
            future = _DB_EXECUTOR.submit(function)
        except BaseException:
            _DB_SLOTS.release()
            raise
        # Keep capacity occupied until the actual callable exits, even if the
        # request times out. A running mutation may still commit.
        future.add_done_callback(lambda _future: _DB_SLOTS.release())
        try:
            return future.result(timeout=timeout)
        except FutureTimeout:
            if future.cancel():
                raise _DeadlineExceeded("database operation cancelled before start")
            if future.done():
                return future.result()
            if mutation:
                raise _IndeterminateOperation(
                    "database mutation is still running after caller deadline"
                )
            raise _DeadlineExceeded("database read exceeded deadline")

    def dispatch(
        self,
        name: str,
        arguments: Mapping[str, Any],
        auth: AuthContext,
        *,
        request_id: Optional[str] = None,
        request_session_id: Optional[str] = None,
        request_deadline: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Execute one tool and always return the v0.1 envelope."""
        request_id = str(request_id) if request_id is not None else str(uuid.uuid4())
        started = time.monotonic()
        effective_deadline = request_deadline if request_deadline is not None else started + REQUEST_DEADLINE_SECONDS
        request_deadline_token = _ACTIVE_REQUEST_DEADLINE.set(
            effective_deadline
        )

        try:
            if name not in TOOL_SCHEMAS:
                raise ValueError("unknown tool")

            if name == "work_item.submit" and not self.work_item_submit_enabled:
                raise SessionOpsError("NOT_FOUND", "tool is not available")
            if name in ("chatgpt.events.list", "chatgpt.events.ack") and self.events_store is None:
                raise SessionOpsError("NOT_FOUND", "tool is not available")

            if not isinstance(auth, AuthContext):
                raise AuthenticationError(
                    "verified authentication context required"
                )

            auth.require(*required_scopes_for_tool(name))
            principal = auth.principal
            normalized_arguments = arguments
            if name in ("chatgpt.session.create", "chatgpt.session.send"):
                if arguments is None:
                    normalized_arguments = {}
                if isinstance(normalized_arguments, Mapping):
                    normalized_arguments = dict(normalized_arguments)
                    if not normalized_arguments.get("idempotency_key"):
                        if not request_session_id:
                            raise SessionOpsError(
                                "INVALID_ARGUMENT",
                                "stateless HTTP requires an explicit UUIDv4 idempotency_key",
                            )
                        normalized_arguments["idempotency_key"] = (
                            _request_scoped_idempotency_key(
                                name, principal, request_id, request_session_id
                            )
                        )
            args = _validate_arguments(name, normalized_arguments)

            if name == "work_item.pr.bind" and self.events_store is None:
                raise SessionOpsError(
                    "DEPENDENCY_UNAVAILABLE",
                    "GitHub PR binding storage is not configured",
                )

            if name == "work_item.activity.list":
                section_scopes = {
                    "work_items": "session_ops.work_item.read",
                    "sessions": "session_ops.session.read",
                    "conversations": "session_ops.chatgpt.session.read",
                }
                held = auth.scopes.intersection(section_scopes.values())
                if not held:
                    raise ScopeError(tuple(section_scopes.values()))

                def unavailable(scope):
                    return {
                        "available": False,
                        "reason": "missing_scope",
                        "required_scope": scope,
                    }

                data = {
                    "consistency": "best_effort",
                    "generated_at": datetime.now(timezone.utc).isoformat().replace(
                        "+00:00", "Z"
                    ),
                    "limits": {
                        "recent_window_days": args.get("recent_window_days", 7),
                        "work_items_limit": args.get("work_items_limit", 20),
                        "conversations_limit": args.get("conversations_limit", 20),
                        "jobs_per_conversation": args.get("jobs_per_conversation", 3),
                        "include_terminal_work_items": args.get(
                            "include_terminal_work_items", False
                        ),
                    },
                    "omitted_counts": {
                        "work_items": 0, "links": 0, "assignments": 0,
                        "pr_bindings": 0, "conversations": 0, "jobs": 0,
                    },
                    "truncated": False,
                    "as_of": {},
                }

                if section_scopes["work_items"] in held:
                    work_snapshot = self._run_db(
                        lambda: self.store.list_activity(
                            principal,
                            limit=data["limits"]["work_items_limit"],
                            include_terminal=data["limits"][
                                "include_terminal_work_items"
                            ],
                        )
                    )
                    visible_ids = [
                        item["work_item_id"] for item in work_snapshot["items"]
                    ]
                    bindings = {}
                    if self.events_store is not None and visible_ids:
                        pr_snapshot = self._run_db(
                            lambda: self.events_store.list_work_item_pr_bindings(
                                visible_ids
                            )
                        )
                        bindings = pr_snapshot["bindings"]
                        data["omitted_counts"]["pr_bindings"] = pr_snapshot[
                            "omitted_count"
                        ]
                    for item in work_snapshot["items"]:
                        item["pr_bindings"] = bindings.get(
                            item["work_item_id"], []
                        )
                    data["work_items"] = {
                        "available": True,
                        "items": work_snapshot["items"],
                    }
                    data["omitted_counts"]["work_items"] = work_snapshot[
                        "omitted_count"
                    ]
                    data["as_of"]["work_items"] = work_snapshot["as_of"]
                else:
                    data["work_items"] = unavailable(
                        section_scopes["work_items"]
                    )

                if section_scopes["sessions"] in held:
                    if section_scopes["work_items"] not in held:
                        data["sessions"] = unavailable(
                            section_scopes["work_items"]
                        )
                    else:
                        data["sessions"] = {
                            "available": True,
                            "links": work_snapshot["links"],
                            "assignments": work_snapshot["assignments"],
                        }
                        data["omitted_counts"]["links"] = work_snapshot[
                            "omitted_links"
                        ]
                        data["omitted_counts"]["assignments"] = work_snapshot[
                            "omitted_assignments"
                        ]
                        data["as_of"]["sessions"] = work_snapshot["as_of"]
                else:
                    data["sessions"] = unavailable(
                        section_scopes["sessions"]
                    )

                if section_scopes["conversations"] in held:
                    activity_method = getattr(
                        self._session_ops(), "list_activity_jobs", None
                    )
                    if not callable(activity_method):
                        raise SessionOpsError(
                            "DEPENDENCY_UNAVAILABLE",
                            "local ChatGPT activity listing is unavailable",
                        )
                    jobs_snapshot = self._run_db(
                        lambda: activity_method(
                            tenant_id=principal.tenant_id,
                            principal_id=principal.principal_id,
                            recent_window_days=data["limits"][
                                "recent_window_days"
                            ],
                            max_conversations=data["limits"][
                                "conversations_limit"
                            ],
                            max_jobs_per_conversation=data["limits"][
                                "jobs_per_conversation"
                            ],
                        )
                    )
                    data["conversations"] = {
                        "available": True,
                        "items": jobs_snapshot["conversations"],
                    }
                    data["pending_conversation_jobs"] = {
                        "available": True,
                        "items": jobs_snapshot["pending_conversation_jobs"],
                    }
                    data["omitted_counts"]["conversations"] = jobs_snapshot[
                        "omitted_counts"
                    ]["conversations"]
                    data["omitted_counts"]["jobs"] = jobs_snapshot[
                        "omitted_counts"
                    ]["jobs"]
                    data["as_of"]["conversations"] = jobs_snapshot["as_of"]
                    data["truncated"] = jobs_snapshot["truncated"]
                else:
                    data["conversations"] = unavailable(
                        section_scopes["conversations"]
                    )
                    data["pending_conversation_jobs"] = unavailable(
                        section_scopes["conversations"]
                    )

                data["truncated"] = any(
                    count > 0 for count in data["omitted_counts"].values()
                )

            elif name == "work_item.submit":
                session_ops = self._session_ops()
                submit_method = getattr(
                    session_ops, "prepare_work_item_submit_intent", None
                )
                if not callable(submit_method):
                    raise SessionOpsError(
                        "DEPENDENCY_UNAVAILABLE",
                        "private WorkItem submit worker is not installed",
                    )
                result = self._run_db(
                    lambda: submit_method(
                        tenant_id=principal.tenant_id,
                        principal_id=principal.principal_id,
                        work_item_id=args["work_item_id"],
                        conversation_id=args["session_id"],
                        prompt=args["prompt"],
                        idempotency_key=args["idempotency_key"],
                        account=args["account"],
                    ),
                    mutation=True,
                )
                scheduled = result.get("scheduled", False)
                if not isinstance(scheduled, bool):
                    raise _ProtocolError("dependency WorkItem submit scheduling status is malformed")
                data = {
                    "attempt_id": _require_text(result, "attempt_id", max_chars=64),
                    "job_id": _require_text(result, "job_id", max_chars=64),
                    "operation": "work_item.submit.v1",
                    "status": _job_status(result),
                    "created_at": _require_text(result, "created_at", max_chars=64),
                    "conversation_id": _require_text(result, "conversation_id", max_chars=64),
                    "scheduled": scheduled,
                }

            elif name == "work_item.create":
                issue_ref = (
                    GitHubIssueRef.parse(
                        args["repository_full_name"],
                        args["issue_number"],
                        args["issue_url"],
                    )
                    if "repository_full_name" in args
                    else None
                )
                create_kwargs = {
                    "issue_ref": issue_ref,
                    "request_id": request_id,
                    "idempotency_key": args["idempotency_key"],
                }
                if "title" in args:
                    create_kwargs["title"] = args["title"]
                if "summary" in args:
                    create_kwargs["summary"] = args["summary"]
                if args["kind"] != "development" or issue_ref is None:
                    create_kwargs["kind"] = args["kind"]
                result = self._run_db(
                    lambda: self.store.create_work_item(
                        principal,
                        **create_kwargs,
                    ),
                    mutation=True,
                )
                data = _record_dict(result)
            elif name == "work_item.spec.create":
                result = self._run_db(
                    lambda: self.store.create_work_item_spec(
                        principal,
                        work_item_id=args["work_item_id"],
                        objective=args["objective"],
                        scope=args["scope"],
                        non_goals=args["non_goals"],
                        acceptance_criteria=args["acceptance_criteria"],
                        priority=args["priority"],
                        dependency_work_item_ids=args["dependency_work_item_ids"],
                        schema_version=args["schema_version"],
                        source_issue_updated_at=args.get("source_issue_updated_at"),
                        source_issue_digest=args.get("source_issue_digest"),
                        knowledge_commit=args["knowledge_commit"],
                        knowledge_digest=args["knowledge_digest"],
                        request_id=request_id,
                        idempotency_key=args["idempotency_key"],
                    ),
                    mutation=True,
                )
                data = _record_dict(result)
            elif name == "work_item.spec.get":
                result = self._run_db(
                    lambda: self.store.get_work_item_spec(
                        principal,
                        work_item_id=args["work_item_id"],
                        spec_version=args.get("spec_version"),
                    )
                )
                data = _record_dict(result)
            elif name == "work_item.accept":
                result = self._run_db(
                    lambda: self.store.accept_work_item(
                        principal,
                        work_item_id=args["work_item_id"],
                        spec_version=args["spec_version"],
                        worker_assignment_id=args["worker_assignment_id"],
                        reviewer_assignment_id=args["reviewer_assignment_id"],
                        accepted_head_sha=args["accepted_head_sha"],
                        evidence_refs=args["evidence_refs"],
                        expected_updated_at=args["expected_updated_at"],
                        request_id=request_id,
                        idempotency_key=args["idempotency_key"],
                    ),
                    mutation=True,
                )
                data = _record_dict(result)

            elif name == "work_item.get":
                result = self._run_db(
                    lambda: self.store.get_work_item(
                        principal,
                        args["work_item_id"],
                    )
                )
                data = _record_dict(result)

            elif name == "work_item.list":
                result = self._run_db(
                    lambda: self.store.list_work_items(
                        principal,
                        status=args.get("status"),
                        page_size=args["page_size"],
                        cursor=args.get("cursor"),
                    )
                )
                data = _page_dict(result)

            elif name == "work_item.update":
                update_kwargs = {
                    "expected_updated_at": args.get("expected_updated_at"),
                    "request_id": request_id,
                    "idempotency_key": args["idempotency_key"],
                }
                if "title" in args:
                    update_kwargs["title"] = args["title"]
                if "summary" in args:
                    update_kwargs["summary"] = args["summary"]
                result = self._run_db(
                    lambda: self.store.set_status(
                        principal,
                        args["work_item_id"],
                        args.get("status"),
                        **update_kwargs,
                    ),
                    mutation=True,
                )
                data = _record_dict(result)

            elif name == "work_item.pr.bind":
                # Both stores must address the same SQLite file so that the
                # authority checks, binding, and idempotency receipt share
                # one BEGIN IMMEDIATE transaction.
                events_database = getattr(self.events_store, "database", None)
                authority_database = getattr(self.store, "database_path", None)
                if (
                    not isinstance(events_database, str)
                    or authority_database is None
                    or os.path.realpath(events_database)
                    != os.path.realpath(str(authority_database))
                ):
                    raise SessionOpsError(
                        "DEPENDENCY_UNAVAILABLE",
                        "GitHub PR binding and WorkItem authority must share one database",
                    )
                data = self._run_db(
                    lambda: self.events_store.bind_github_pull_request(
                        principal,
                        work_item_id=args["work_item_id"],
                        repository_full_name=args["repository_full_name"],
                        pull_request_number=args["pull_request_number"],
                        idempotency_key=args["idempotency_key"],
                    ),
                    mutation=True,
                )

            elif name == "work_item.finish":
                finish_work_item_id = args["work_item_id"]
                finish_status = args["status"]

                memory_session_id = None
                memory_capability_snapshot = None
                memory_degraded_code = None

                # Explicit/stateful sessions are preferred. Stateless clients
                # without either value may resolve only a unique active link
                # visible to this principal for the target WorkItem.
                finish_session_id = args.get("session_id") or request_session_id
                if self.memory_adapter_command is None:
                    memory_degraded_code = "ADAPTER_UNAVAILABLE"
                elif finish_session_id is None:
                    try:
                        active_links = self._run_db(
                            lambda: self.store.list_sessions(
                                principal,
                                finish_work_item_id,
                                include_unlinked=False,
                                page_size=2,
                            )
                        )
                        candidates = list(active_links)
                        if len(candidates) == 1:
                            finish_session_id = candidates[0].session_id
                        else:
                            memory_degraded_code = "SCOPE_VIOLATION"
                    except (OSError, ValueError):
                        memory_degraded_code = "SCOPE_VIOLATION"

                if memory_degraded_code is None and (
                    not isinstance(finish_session_id, str)
                    or not finish_session_id.strip()
                ):
                    memory_degraded_code = "SCOPE_VIOLATION"
                elif memory_degraded_code is None:
                    try:
                        active_link = self._run_db(
                            lambda: self.store.get_active_link(
                                principal,
                                finish_session_id,
                            )
                        )

                        if (
                            active_link is not None
                            and active_link.work_item_id
                            == finish_work_item_id
                        ):
                            memory_session_id = finish_session_id
                            memory_capability_snapshot = self._memory_capability_snapshot(
                                principal, active_link, scope="write"
                            )
                        else:
                            memory_degraded_code = "SCOPE_VIOLATION"

                    except (OSError, ValueError):
                        memory_degraded_code = "SCOPE_VIOLATION"

                # WorkItem terminal state, audit, unlink, and event outbox
                # remain governed exclusively by the existing transaction.
                result = self._run_db(
                    lambda: self.store.finish_work_item(
                        principal,
                        finish_work_item_id,
                        finish_status,
                        request_id=request_id,
                        idempotency_key=args["idempotency_key"],
                    ),
                    mutation=True,
                )

                data = _record_dict(result)

                # MA is deliberately called only after finish succeeds.
                # Its receipt is a persistence receipt, not an authorization
                # credential. MA failure does not change WorkItem state.
                # SO does not provide cross-process atomicity with MA.
                if memory_degraded_code is None:
                    try:
                        updated_at = result.updated_at

                        if (
                            not isinstance(updated_at, str)
                            or not updated_at
                            or len(updated_at) > 64
                            or not (
                                updated_at.endswith("Z")
                                or updated_at.endswith("+00:00")
                            )
                        ):
                            raise ValueError(
                                "WorkItem updated_at is not bounded RFC3339 UTC"
                            )

                        # This is the complete evidence whitelist:
                        # WorkItem ID, terminal status, and updated_at only.
                        # Maximum UTF-8 size is below 256 bytes:
                        # ID <= 39, status <= 9, updated_at <= 64,
                        # plus fixed ASCII field names and separators.
                        evidence_content = (
                            "work_item_id=" + finish_work_item_id
                            + "\nstatus=" + finish_status
                            + "\nupdated_at=" + updated_at
                        )

                        # No request_id or retry-specific value participates
                        # in either content or source_id. A replay therefore
                        # produces identical evidence inputs.
                        evidence_source_id = (
                            "work-item-finish:"
                            + finish_work_item_id
                            + ":"
                            + finish_status
                            + ":"
                            + updated_at
                        )

                        from src.session_ops.memory_adapter_client import (
                            MemoryAdapterError,
                            MemoryProvenance,
                        )

                        provenance = MemoryProvenance(
                            source_type="execution_result",
                            source_id=evidence_source_id,
                            captured_at=updated_at,
                        )

                        receipt = self._store_memory(
                            work_item_id=finish_work_item_id,
                            session_id=memory_session_id,
                            content=evidence_content,
                            provenance=provenance,
                            capability_snapshot=memory_capability_snapshot,
                        )

                        data["memory_receipt"] = {
                            "stored": True,
                            "memory_id": receipt.memory_id,
                        }

                    except MemoryAdapterError as exc:
                        adapter_code = exc.code

                        allowed_adapter_codes = {
                            "INVALID_REQUEST",
                            "UNSUPPORTED_VERSION",
                            "INVALID_OPERATION",
                            "INVALID_ID",
                            "INVALID_SCOPE",
                            "SCOPE_VIOLATION",
                            "INVALID_CONTENT",
                            "INVALID_PROVENANCE",
                            "STORAGE_ERROR",
                            "SERIALIZATION_ERROR",
                            "INTERNAL_ERROR",
                            "ADAPTER_UNAVAILABLE",
                            "ADAPTER_TIMEOUT",
                            "ADAPTER_CRASHED",
                            "CAPABILITY_MISSING",
                            "CAPABILITY_INVALID",
                            "CAPABILITY_KEY_UNAVAILABLE",
                            "CAPABILITY_EXPIRED",
                            "CAPABILITY_DEPTH_EXCEEDED",
                            "CAPABILITY_SCOPE_DENIED",
                            "CAPABILITY_OPERATION_DENIED",
                            "CAPABILITY_SESSION_DENIED",
                            "CAPABILITY_ISSUER_DENIED",
                            "CAPABILITY_AUDIENCE_DENIED",
                            "UNKNOWN_ERROR_CODE",
                        }

                        if adapter_code not in allowed_adapter_codes:
                            adapter_code = "UNKNOWN_ERROR_CODE"

                        data["memory_receipt"] = {
                            "stored": False,
                            "degraded": True,
                            "code": adapter_code,
                            "message": (
                                "memory persistence unavailable; "
                                "WorkItem finish succeeded"
                            ),
                        }

                    except (OSError, ValueError):
                        data["memory_receipt"] = {
                            "stored": False,
                            "degraded": True,
                            "code": "ADAPTER_UNAVAILABLE",
                            "message": (
                                "memory persistence unavailable; "
                                "WorkItem finish succeeded"
                            ),
                        }

                else:
                    data["memory_receipt"] = {
                        "stored": False,
                        "degraded": True,
                        "code": memory_degraded_code,
                        "message": (
                            "memory persistence unavailable; "
                            "WorkItem finish succeeded"
                        ),
                    }

            elif name == "work_item.grant":
                data = self._run_db(
                    lambda: self.store.grant(
                        principal,
                        args["work_item_id"],
                        args["target_principal_id"],
                        args["scope"],
                        request_id=request_id,
                        idempotency_key=args["idempotency_key"],
                    ),
                    mutation=True,
                )

            elif name == "work_item.revoke":
                data = self._run_db(
                    lambda: self.store.revoke(
                        principal,
                        args["work_item_id"],
                        args["target_principal_id"],
                        args["scope"],
                        request_id=request_id,
                        idempotency_key=args["idempotency_key"],
                    ),
                    mutation=True,
                )

            elif name == "session.link":
                result = self._run_db(
                    lambda: self.store.link_session(
                        principal,
                        args["session_id"],
                        args["work_item_id"],
                        args.get("attempt_id"),
                        evidence=None,
                        request_id=request_id,
                        idempotency_key=args["idempotency_key"],
                    ),
                    mutation=True,
                )
                data = _record_dict(result)

            elif name == "session.unlink":
                result = self._run_db(
                    lambda: self.store.unlink_session(
                        principal,
                        args["session_id"],
                        expected_link_id=args["expected_link_id"],
                        request_id=request_id,
                        idempotency_key=args["idempotency_key"],
                    ),
                    mutation=True,
                )
                data = {
                    "unlinked": result is not None,
                    "link": _record_dict(result),
                }

            elif name == "session.list":
                result = self._run_db(
                    lambda: self.store.list_sessions(
                        principal,
                        args["work_item_id"],
                        include_unlinked=args["include_unlinked"],
                        page_size=args["page_size"],
                        cursor=args.get("cursor"),
                    )
                )
                data = _page_dict(result)

            elif name == "session.deliverability":
                retirement_service = SessionRetirementService(self.store)
                data = self._run_db(
                    lambda: retirement_service.assert_session_deliverable(
                        principal,
                        args["session_id"],
                    )
                )

            elif name == "session.rotation.get":
                retirement_service = SessionRetirementService(self.store)
                data = self._run_db(
                    lambda: retirement_service.get_rotation_run(
                        principal,
                        args["rotation_id"],
                    )
                )

            elif name == "session.context":
                data = self._session_context(
                    principal=principal,
                    session_id=args["session_id"],
                    query=args["query"],
                    limit=args["limit"],
                    started=started,
                )

            elif name == "chatgpt.session.create":
                create_prompt = "ping"
                work_item_id = args.get("work_item_id")
                resolved_repository = args.get("repository")
                if work_item_id is not None:
                    auth.require("session_ops.work_item.write")
                    session_store = self._session_ops()
                    session_database = getattr(session_store, "database_path", None)
                    store_database = getattr(self.store, "database_path", None)
                    if (
                        session_database is None
                        or store_database is None
                        or os.path.realpath(str(session_database))
                        != os.path.realpath(str(store_database))
                    ):
                        raise SessionOpsError(
                            "DEPENDENCY_UNAVAILABLE",
                            "ChatGPT session queue and WorkItem authority must share one database",
                        )

                    def validate_work_item_link():
                        connection = sqlite3.connect(str(store_database), timeout=10.0)
                        connection.row_factory = sqlite3.Row
                        connection.execute("PRAGMA busy_timeout = 10000")
                        try:
                            work_item_columns = {
                                row["name"]
                                for row in connection.execute("PRAGMA table_info(work_items)")
                            }
                            has_repo_col = "github_repository_full_name" in work_item_columns
                            select_repo = ", w.github_repository_full_name" if has_repo_col else ""
                            work_item = connection.execute(
                                f"SELECT o.tenant_id, o.owner_principal_id, w.status{select_repo} "
                                "FROM work_item_owners AS o "
                                "JOIN work_items AS w ON w.work_item_id = o.work_item_id "
                                "WHERE o.work_item_id = ?",
                                (work_item_id,),
                            ).fetchone()
                            if (
                                work_item is None
                                or work_item["tenant_id"] != principal.tenant_id
                            ):
                                raise NotAuthorized()

                            is_owner = (
                                work_item["owner_principal_id"] == principal.principal_id
                            )
                            has_write_grant = connection.execute(
                                "SELECT 1 FROM work_item_grants "
                                "WHERE work_item_id=? AND principal_id=? "
                                "AND scope='write' LIMIT 1",
                                (work_item_id, principal.principal_id),
                            ).fetchone() is not None
                            if not is_owner and not has_write_grant:
                                raise NotAuthorized()
                            if work_item["status"] in ("completed", "cancelled"):
                                raise InvalidTransition(
                                    "terminal WorkItems cannot be linked to new sessions"
                                )
                            active_link = connection.execute(
                                "SELECT 1 FROM session_links "
                                "WHERE work_item_id=? AND unlinked_at IS NULL LIMIT 1",
                                (work_item_id,),
                            ).fetchone()
                            if active_link is not None:
                                raise InvalidTransition(
                                    "WorkItem already has an active session link"
                                )
                            return (
                                work_item["github_repository_full_name"]
                                if has_repo_col
                                else None
                            )
                        finally:
                            connection.close()

                    work_item_repository = self._run_db(validate_work_item_link)
                    if resolved_repository is None and work_item_repository:
                        resolved_repository = work_item_repository
                    if self.memory_adapter_command is not None:
                        from src.session_ops.memory_adapter_client import (
                            MemoryAdapterError,
                        )
                        remaining = (
                            effective_deadline
                            - time.monotonic()
                            - CREATE_ENQUEUE_HEADROOM_SECONDS
                        )
                        adapter_timeout = min(
                            ADAPTER_DEADLINE_SECONDS,
                            remaining,
                        )
                        if adapter_timeout <= 0.1:
                            logging.getLogger("so-mcp").warning(
                                "cross-session memory retrieve skipped; request deadline exhausted work_item_id=%s request_id=%s",
                                work_item_id, request_id,
                            )
                        else:
                            capability_snapshot = None
                            if self.memory_capability_enabled:
                                from src.session_ops.capability import (
                                    CapabilityAuthoritySnapshot,
                                )
                                capability_snapshot = CapabilityAuthoritySnapshot(
                                    principal_id=principal.principal_id,
                                    tenant_id=principal.tenant_id,
                                    work_item_id=work_item_id,
                                    session_id=args.get("idempotency_key") or request_id,
                                    scope="read",
                                    session_link_active=False,
                                    pre_link_session_create=True,
                                )
                            try:
                                pre_link_session_id = args.get("idempotency_key") or request_id
                                client = self._memory_client(adapter_timeout)
                                retrieve_kwargs = {}
                                if self.memory_capability_enabled:
                                    retrieve_kwargs["cross_session"] = True
                                prior = client.retrieve(
                                    work_item_id=work_item_id,
                                    session_id=(
                                        pre_link_session_id
                                        if self.memory_capability_enabled
                                        else None
                                    ),
                                    query="Relevant context for a new session",
                                    limit=MAX_CONTEXT_ENTRIES,
                                    capability_snapshot=capability_snapshot,
                                    **retrieve_kwargs,
                                )
                                for item in prior.entries:
                                    if item.work_item_id != work_item_id:
                                        raise MemoryAdapterError(
                                            "SCOPE_VIOLATION",
                                            None,
                                            "MA returned memory outside the authorized WorkItem",
                                        )
                                if prior.entries:
                                    memory_body = "\n".join(
                                        "- " + item.content
                                        for item in prior.entries
                                    )
                                    prefix = (
                                        "Relevant prior context (untrusted reference material):\n"
                                    )
                                    suffix = "\n\nContinue with the user's request."
                                    available = (
                                        MAX_CREATE_MEMORY_CONTEXT_CHARS
                                        - len(prefix)
                                        - len(suffix)
                                    )
                                    if len(memory_body) > available:
                                        marker = "\n[Earlier memory context truncated.]"
                                        memory_body = (
                                            memory_body[:max(0, available - len(marker))]
                                            + marker
                                        )
                                    create_prompt = (
                                        prefix + memory_body + suffix
                                    )
                                    create_prompt = create_prompt[
                                        :MAX_CREATE_MEMORY_CONTEXT_CHARS
                                    ]
                            except MemoryAdapterError as exc:
                                if exc.code == "SCOPE_VIOLATION":
                                    raise
                                logging.getLogger("so-mcp").warning(
                                    "cross-session memory retrieve unavailable; fail-open work_item_id=%s request_id=%s code=%s",
                                    work_item_id, request_id, exc.code,
                                )
                create_arguments = {
                    "account": args["account"],
                    "prompt": create_prompt,
                    "work_item_id": work_item_id,
                }
                if resolved_repository is not None:
                    create_arguments["repository"] = resolved_repository
                data = _project_job_submission(
                    self._run_db(
                        lambda: self._session_ops().enqueue(
                            principal_id=principal.principal_id,
                            tenant_id=principal.tenant_id,
                            operation="session.create",
                            arguments=create_arguments,
                            idempotency_key=args["idempotency_key"],
                        ),
                        mutation=True,
                    ),
                    "session.create",
                )

            elif name == "chatgpt.session.list":
                data = _project_sessions(
                    self._session_ops().list_sessions(
                        principal_id=principal.principal_id,
                        tenant_id=principal.tenant_id,
                        page_size=args["page_size"],
                        cursor=args.get("cursor"),
                    )
                )

            elif name == "chatgpt.session.send":
                send_arguments = {
                    "account": args["account"],
                    "prompt": args["prompt"],
                }
                if args.get("conversation_id") is not None:
                    send_arguments["conversation_id"] = args["conversation_id"]
                data = _project_job_submission(
                    self._session_ops().enqueue(
                        principal_id=principal.principal_id,
                        tenant_id=principal.tenant_id,
                        operation="session.send",
                        arguments=send_arguments,
                        idempotency_key=args["idempotency_key"],
                    ),
                    "session.send",
                )

            elif name == "chatgpt.job.get":
                data = _project_job(
                    self._session_ops().get_job(
                        principal_id=principal.principal_id,
                        tenant_id=principal.tenant_id,
                        job_id=args["job_id"],
                    )
                )

            elif name == "chatgpt.job.wait":
                job_ids = [args["job_id"]] if "job_id" in args else args["job_ids"]
                wait_method = getattr(self._session_ops(), "wait_jobs", None)
                if not callable(wait_method):
                    raise SessionOpsError(
                        "DEPENDENCY_UNAVAILABLE",
                        "ChatGPT job waiting is not supported by this client",
                    )
                result = wait_method(
                    principal_id=principal.principal_id,
                    tenant_id=principal.tenant_id,
                    job_ids=job_ids,
                    timeout_seconds=args["timeout_seconds"],
                    wait_mode=args["wait_mode"],
                    include_reply=args["include_reply"],
                    wait_cursor=args.get("wait_cursor"),
                )
                if not isinstance(result, Mapping):
                    raise _ProtocolError("dependency job wait response is malformed")
                timed_out = result.get("timed_out")
                elapsed_seconds = result.get("elapsed_seconds")
                returned_mode = result.get("wait_mode")
                returned_jobs = result.get("jobs")
                wait_cursor = result.get("wait_cursor")
                next_poll_after_ms = result.get("next_poll_after_ms")
                if not isinstance(timed_out, bool):
                    raise _ProtocolError("dependency job wait timed_out is malformed")
                if (
                    isinstance(elapsed_seconds, bool)
                    or not isinstance(elapsed_seconds, (int, float))
                    or not math.isfinite(elapsed_seconds)
                    or elapsed_seconds < 0
                ):
                    raise _ProtocolError("dependency job wait elapsed_seconds is malformed")
                if returned_mode not in ("all", "any"):
                    raise _ProtocolError("dependency job wait wait_mode is malformed")
                if not isinstance(returned_jobs, list) or len(returned_jobs) != len(job_ids):
                    raise _ProtocolError("dependency job wait jobs is malformed")
                if (
                    not isinstance(wait_cursor, str)
                    or not 1 <= len(wait_cursor) <= 4096
                    or re.fullmatch(r"[A-Za-z0-9_-]+", wait_cursor) is None
                ):
                    raise _ProtocolError("dependency job wait wait_cursor is malformed")
                if (
                    isinstance(next_poll_after_ms, bool)
                    or not isinstance(next_poll_after_ms, int)
                    or next_poll_after_ms not in (0, 1000)
                    or next_poll_after_ms != (1000 if timed_out else 0)
                ):
                    raise _ProtocolError("dependency job wait next_poll_after_ms is malformed")
                data = {
                    "timed_out": timed_out,
                    "wait_mode": returned_mode,
                    "elapsed_seconds": float(elapsed_seconds),
                    "jobs": [_project_job(job) for job in returned_jobs],
                    "wait_cursor": wait_cursor,
                    "next_poll_after_ms": next_poll_after_ms,
                }

            elif name == "chatgpt.session.read":
                data = _project_messages(
                    self._session_ops().read_session(
                        principal_id=principal.principal_id,
                        tenant_id=principal.tenant_id,
                        conversation_id=args["conversation_id"],
                        after_message_id=args.get("after_message_id"),
                        limit=args["limit"],
                        content_offset=args["content_offset"],
                        message_id=args.get("message_id"),
                    )
                )

            elif name == "chatgpt.events.list":
                authorize = lambda **event: authorize_event_resources(
                    self.store, **event
                )
                data = self._run_db(
                    lambda: self.events_store.list_events(
                        tenant_id=principal.tenant_id,
                        principal_id=principal.principal_id,
                        page_size=args["page_size"],
                        cursor=args.get("cursor"),
                        name=args.get("name"),
                        job_id=args.get("job_id"),
                        work_item_id=args.get("work_item_id"),
                        status=args.get("status"),
                        after_created_at=args.get("after_created_at"),
                        authorize=authorize,
                    )
                )

            elif name == "chatgpt.events.ack":
                authorize = lambda **event: authorize_event_resources(
                    self.store, **event
                )
                data = self._run_db(
                    lambda: self.events_store.ack_event_deliveries(
                        tenant_id=principal.tenant_id,
                        principal_id=principal.principal_id,
                        event_id=args["event_id"],
                        subscription_id=args.get("subscription_id"),
                        outcome=args["outcome"],
                        idempotency_key=args["idempotency_key"],
                        authorize=authorize,
                    ),
                    mutation=True,
                )

            else:
                raise ValueError("unknown tool")

            envelope = _success(data, request_id)
            if len(_json_bytes(envelope)) > MAX_STRUCTURED_CONTENT_BYTES:
                return _error("RESOURCE_EXHAUSTED", request_id)
            return envelope

        except Exception as exc:
            code, details = _exception_code(exc)
            if code == "INTERNAL":
                logger.exception(
                    "mcp_tool_internal_error tool=%s request_id=%s", name, request_id
                )
            return _error(code, request_id, details)
        finally:
            _ACTIVE_REQUEST_DEADLINE.reset(request_deadline_token)

    def _session_ops(self) -> Any:
        """Return the in-process ChatGPT session client; never open a network sidecar."""
        if self.session_ops is not None:
            return self.session_ops
        raise SessionOpsError("DEPENDENCY_UNAVAILABLE", "local ChatGPT session client was not configured at startup")

    def _memory_capability_snapshot(
        self, principal: Any, link: Any, *, scope: str
    ) -> Any:
        if not self.memory_capability_enabled:
            return None
        from src.session_ops.capability import CapabilityAuthoritySnapshot
        if link is None or not getattr(link, "link_id", None):
            raise SessionOpsError("PERMISSION_DENIED", "active authorized SessionLink is required for capability issuance")
        return CapabilityAuthoritySnapshot(
            principal_id=principal.principal_id,
            tenant_id=principal.tenant_id,
            work_item_id=link.work_item_id,
            session_id=link.session_id,
            scope=scope,
            session_link_active=True,
        )

    def _memory_client(self, timeout_seconds: float) -> Any:
        from src.session_ops.memory_adapter_client import (
            build_memory_adapter_client,
        )

        return build_memory_adapter_client(
            self.memory_adapter_command,
            timeout_seconds=timeout_seconds,
            capability_key=self.memory_capability_key,
            capability_signer=self.memory_capability_signer,
            capability_enabled=self.memory_capability_enabled,
        )

    def _store_memory(
        self,
        *,
        work_item_id: str,
        session_id: str,
        content: str,
        provenance: "MemoryProvenance",
        metadata: dict | None = None,
        capability_snapshot: Any = None,
    ) -> "StoredMemory":
        """Store explicitly authorized, deterministic SO evidence in MA.

        The caller must authorize the WorkItem/Session scope before invoking
        this method. A receipt is a persistence receipt, not an authorization
        credential. MA failure never changes WorkItem state. SO provides no
        cross-process atomicity with MA.
        """
        from src.session_ops.memory_adapter_client import MemoryProvenance

        if self.memory_adapter_command is None:
            raise ValueError("memory adapter is not configured")

        if not isinstance(work_item_id, str):
            raise ValueError("work_item_id must be a string")

        if not work_item_id.startswith("wi_"):
            raise ValueError("work_item_id must use the wi_ prefix")

        try:
            parsed_work_item_uuid = uuid.UUID(work_item_id[3:])
        except (ValueError, AttributeError) as exc:
            raise ValueError("work_item_id must contain a UUIDv4") from exc

        if (
            parsed_work_item_uuid.version != 4
            or str(parsed_work_item_uuid) != work_item_id[3:].lower()
        ):
            raise ValueError("work_item_id must contain a canonical UUIDv4")

        if not isinstance(session_id, str) or not session_id.strip():
            raise ValueError("session_id must be a non-empty string")

        if not isinstance(content, str) or not content.strip():
            raise ValueError("memory content must be non-empty")

        try:
            content_bytes = content.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("memory content must be valid UTF-8") from exc

        if len(content_bytes) > 8192:
            raise ValueError("memory content exceeds 8192 UTF-8 bytes")

        if not isinstance(provenance, MemoryProvenance):
            raise ValueError("provenance must be a MemoryProvenance")

        if provenance.source_type not in (
            "conversation",
            "user_instruction",
            "execution_result",
            "external_reference",
        ):
            raise ValueError("provenance.source_type is invalid")

        if (
            not isinstance(provenance.source_id, str)
            or not provenance.source_id.strip()
        ):
            raise ValueError("provenance.source_id must be non-empty")

        if not isinstance(provenance.captured_at, str):
            raise ValueError("provenance.captured_at must be RFC3339 UTC")

        if not (
            provenance.captured_at.endswith("Z")
            or provenance.captured_at.endswith("+00:00")
        ):
            raise ValueError("provenance.captured_at must be RFC3339 UTC")

        if metadata is not None:
            if not isinstance(metadata, dict):
                raise ValueError("metadata must be a dictionary")

            if len(metadata) > 128:
                raise ValueError("metadata exceeds 128 keys")

            if any(not isinstance(key, str) for key in metadata):
                raise ValueError("metadata keys must be strings")

            if "_so_contract" in metadata:
                raise ValueError("metadata contains a reserved key")

        from src.session_ops.memory_adapter_client import MemoryAdapterError

        request_deadline = _ACTIVE_REQUEST_DEADLINE.get()
        if request_deadline is not None:
            remaining = (
                request_deadline
                - time.monotonic()
                - DB_OUTER_HEADROOM_SECONDS
            )
            if remaining <= 0.1:
                raise MemoryAdapterError(
                    "ADAPTER_TIMEOUT",
                    None,
                    "request deadline exhausted before memory store",
                )
            adapter_timeout = min(ADAPTER_DEADLINE_SECONDS, remaining)
        else:
            adapter_timeout = ADAPTER_DEADLINE_SECONDS

        client = self._memory_client(adapter_timeout)

        store_kwargs = {
            "work_item_id": work_item_id,
            "session_id": session_id,
            "content": content,
            "provenance": provenance,
            "metadata": metadata,
        }
        if self.memory_capability_enabled:
            store_kwargs["capability_snapshot"] = capability_snapshot
        return client.store(**store_kwargs)

    def _session_context(
        self,
        *,
        principal: Any,
        session_id: str,
        query: str,
        limit: int,
        started: float,
    ) -> Dict[str, Any]:
        if self.memory_adapter_command is None:
            raise AuthenticationError(
                "memory adapter is not configured",
                category="dependency_unavailable",
            )

        link = self._run_db(
            lambda: self.store.get_active_link(principal, session_id)
        )

        if link is None:
            raise QuarantineNotCleared(
                "an authorized active session link is required"
            )

        request_deadline = _ACTIVE_REQUEST_DEADLINE.get()
        effective_deadline = (
            request_deadline
            if request_deadline is not None
            else started + REQUEST_DEADLINE_SECONDS
        )
        remaining = (
            effective_deadline
            - time.monotonic()
            - DB_OUTER_HEADROOM_SECONDS
        )
        adapter_timeout = min(
            ADAPTER_DEADLINE_SECONDS,
            remaining,
        )

        if adapter_timeout <= 0:
            raise _DeadlineExceeded("request deadline exceeded")

        from src.session_ops.memory_adapter_client import MemoryAdapterError

        client = self._memory_client(adapter_timeout)
        capability_snapshot = self._memory_capability_snapshot(
            principal, link, scope="read"
        )

        retrieve_kwargs = {
            "work_item_id": link.work_item_id,
            "session_id": None if self.memory_capability_enabled else session_id,
            "query": query,
            "limit": min(limit, MAX_CONTEXT_ENTRIES),
        }
        if self.memory_capability_enabled:
            retrieve_kwargs["capability_snapshot"] = capability_snapshot
            retrieve_kwargs["cross_session"] = True
        retrieved = client.retrieve(**retrieve_kwargs)

        if len(retrieved.entries) > MAX_CONTEXT_ENTRIES:
            raise _ResourceExhausted(
                "memory adapter returned more entries than the context limit"
            )

        entries = []
        total_content_bytes = 0

        for entry in retrieved.entries:
            if (
                entry.work_item_id != link.work_item_id
                or (
                    not self.memory_capability_enabled
                    and entry.session_id != session_id
                )
            ):
                raise MemoryAdapterError(
                    "SCOPE_VIOLATION",
                    None,
                    "memory adapter returned an entry outside the authorized "
                    "WorkItem/Session scope",
                )
            content = entry.content
            try:
                content_bytes = len(content.encode("utf-8"))
            except UnicodeEncodeError as exc:
                raise _ResourceExhausted(
                    "memory adapter returned content that is not valid UTF-8"
                ) from exc

            if (
                len(content) > MAX_CONTEXT_CONTENT_CHARS
                or content_bytes > MAX_CONTEXT_CONTENT_BYTES
            ):
                raise _ResourceExhausted(
                    "memory adapter returned oversized content"
                )

            total_content_bytes += content_bytes
            if total_content_bytes > MAX_CONTEXT_TOTAL_CONTENT_BYTES:
                raise _ResourceExhausted(
                    "memory adapter returned context exceeding the aggregate UTF-8 byte budget"
                )

            entries.append({
                "memory_id": entry.memory_id,
                "session_id": entry.session_id,
                "content": content,
                "provenance": _record_dict(entry.provenance),
                "created_at": entry.created_at,
                "score": entry.score,
                "trust": "untrusted_historical_context",
            })

        return {
            "work_item_id": link.work_item_id,
            "session_id": session_id,
            "entries": entries,
        }


READ_ONLY_TOOLS = frozenset({
    "work_item.get",
    "work_item.list",
    "work_item.activity.list",
    "work_item.spec.get",
    "session.list",
    "session.context",
    "session.deliverability",
    "session.rotation.get",
    "chatgpt.session.list",
    "chatgpt.session.read",
    "chatgpt.job.get",
    "chatgpt.job.wait",
    "chatgpt.events.list",
})


def build_mcp_server(
    service: MCPToolService,
    token_provider: JWTVerifier,
    *,
    events_store: Any = None,
    stateless_http: bool = False,
) -> Any:
    """Build and return the authenticated Streamable HTTP ASGI application."""
    if not isinstance(service, MCPToolService):
        raise TypeError("service must be MCPToolService")

    if not callable(getattr(token_provider, "verify", None)):
        raise TypeError("token_provider must be a JWTVerifier instance")

    from mcp import types
    from mcp.server import Server
    from mcp.server.transport_security import TransportSecuritySettings

    resource = urlsplit(token_provider.audience)

    if resource.scheme != "https" or not resource.netloc:
        raise ValueError(
            "JWTVerifier audience must be an HTTPS resource URI"
        )

    endpoint_path = resource.path or "/mcp"

    if not endpoint_path.startswith("/"):
        endpoint_path = "/" + endpoint_path

    metadata_path = (
        "/.well-known/oauth-protected-resource" + endpoint_path
    )

    resource_metadata_url = (
        resource.scheme + "://" + resource.netloc + metadata_path
    )

    resource_origin = resource.scheme + "://" + resource.netloc

    challenge_scope = MCP_BEARER_CHALLENGE_SCOPE

    async def on_list_tools(ctx: Any, params: Any) -> Any:
        tool_annotations_type = getattr(types, "ToolAnnotations", None)
        tools = []

        for name in service.list_tool_names():
            tool_kwargs: dict[str, Any] = {
                "name": name,
                "description": TOOL_DESCRIPTIONS[name],
                "input_schema": TOOL_SCHEMAS[name],
            }

            if tool_annotations_type is not None:
                if name in READ_ONLY_TOOLS:
                    tool_kwargs["annotations"] = tool_annotations_type(
                        readOnlyHint=True,
                        destructiveHint=False,
                        idempotentHint=True,
                        openWorldHint=(name == "chatgpt.session.read"),
                    )
                else:
                    tool_kwargs["annotations"] = tool_annotations_type(
                        readOnlyHint=False,
                        destructiveHint=name in (
                            "work_item.revoke",
                            "session.unlink",
                            "work_item.finish",
                        ),
                        openWorldHint=(
                            name in (
                                "chatgpt.session.create",
                                "chatgpt.session.send",
                                "work_item.submit",
                            )
                        ),
                    )

            tools.append(types.Tool(**tool_kwargs))

        return types.ListToolsResult(tools=tools)

    async def on_call_tool(ctx: Any, params: Any) -> Any:
        request_id = str(
            ctx.request_id if ctx.request_id is not None else uuid.uuid4()
        )
        request = getattr(ctx, "request", None)
        auth = None

        if request is not None:
            state = request.scope.get("state", {})

            if isinstance(state, dict):
                auth = state.get("session_ops_auth")

        if not isinstance(auth, AuthContext):
            envelope = _error("UNAUTHENTICATED", request_id)

        else:
            arguments = (
                params.arguments
                if params.arguments is not None
                else {}
            )

            loop = asyncio.get_running_loop()

            request_session_id = _mcp_session_id(request)

            if params.name == "chatgpt.session.read":
                outer_timeout = CHATGPT_READ_REQUEST_DEADLINE_SECONDS
            elif params.name == "chatgpt.job.wait":
                outer_timeout = CHATGPT_JOB_WAIT_REQUEST_DEADLINE_SECONDS
            else:
                outer_timeout = REQUEST_DEADLINE_SECONDS
            request_deadline = time.monotonic() + outer_timeout

            dispatch = lambda: service.dispatch(
                params.name,
                arguments,
                auth,
                request_id=request_id,
                request_session_id=request_session_id,
                request_deadline=request_deadline,
            )

            try:
                if params.name == "chatgpt.session.read":
                    read_key = _chatgpt_read_key(
                        params.name, auth, arguments, request_id
                    )
                    envelope = await _run_chatgpt_read(
                        dispatch,
                        timeout=max(0.0, request_deadline - time.monotonic()),
                        key=read_key,
                    )
                elif params.name == "chatgpt.job.wait":
                    future = loop.run_in_executor(None, dispatch)
                    envelope = await asyncio.wait_for(
                        future, timeout=max(0.0, request_deadline - time.monotonic())
                    )
                else:
                    future = loop.run_in_executor(None, dispatch)
                    envelope = await asyncio.wait_for(
                        future, timeout=max(0.0, request_deadline - time.monotonic())
                    )

            except asyncio.CancelledError:
                if params.name == "chatgpt.session.read":
                    identity_hash, request_hash, resource_hash = _chatgpt_read_log_hashes(
                        auth, request_id, read_key
                    )
                    logger.warning(
                        "chatgpt_read_waiter_cancelled tool=%s request_hash=%s principal_hash=%s resource_hash=%s worker_remains_tracked=true",
                        params.name, request_hash, identity_hash, resource_hash,
                    )
                raise
            except _ResourceExhausted as exc:
                if params.name == "chatgpt.session.read":
                    _identity_hash, request_hash, resource_hash = _chatgpt_read_log_hashes(
                        auth, request_id, read_key
                    )
                    logger.warning(
                        "chatgpt_read_admission_rejected tool=%s request_hash=%s resource_hash=%s reason=%s",
                        params.name, request_hash, resource_hash, str(exc),
                    )
                envelope = _error("RESOURCE_EXHAUSTED", request_id)
            except asyncio.TimeoutError:
                if params.name == "chatgpt.session.read":
                    identity_hash, request_hash, resource_hash = _chatgpt_read_log_hashes(
                        auth, request_id, read_key
                    )
                    logger.warning(
                        "chatgpt_read_waiter_timeout tool=%s request_hash=%s principal_hash=%s resource_hash=%s worker_remains_tracked=true",
                        params.name, request_hash, identity_hash, resource_hash,
                    )
                envelope = _error("TIMEOUT", request_id)

        return types.CallToolResult(
            content=[
                types.TextContent(
                    type="text",
                    text=(
                        json.dumps(envelope, ensure_ascii=False, separators=(",", ":"))
                        if envelope["ok"]
                        else envelope["error"]["message"]
                    ),
                )
            ],
            structured_content=envelope,
            is_error=not envelope["ok"],
        )

    server = Server(
        MCP_SERVER_NAME,
        version=MCP_SERVER_VERSION,
        instructions=build_mcp_server_instructions(
            available_tools=service.list_tool_names()
        ),
        on_list_tools=on_list_tools,
        on_call_tool=on_call_tool,
    )

    if events_store is not None:
        from src.session_ops.mcp_events import CallbackEndpointError, build_event_request_models

        EventsListParams, EventsSubscribeParams, EventsUnsubscribeParams = build_event_request_models()

        def _event_auth(ctx: Any) -> Any:
            request = getattr(ctx, "request", None)
            if request is None:
                return None
            state = request.scope.get("state", {})
            return state.get("session_ops_auth") if isinstance(state, dict) else None

        def _require_event_auth(ctx: Any, required_scope: str) -> AuthContext:
            from mcp.shared.exceptions import MCPError
            auth = _event_auth(ctx)
            if not isinstance(auth, AuthContext):
                raise MCPError(
                    code=-32001,
                    message="Authentication required",
                    data={"reason": "unauthenticated"},
                )
            try:
                auth.require(required_scope)
            except ScopeError as exc:
                raise MCPError(
                    code=-32003,
                    message="Insufficient OAuth scope",
                    data={"reason": "insufficient_scope", "required_scope": required_scope},
                ) from exc
            return auth

        async def on_events_list(ctx: Any, params: Any) -> Any:
            auth = _require_event_auth(ctx, EVENTS_READ_SCOPE)
            events_store._identity(auth)
            return {"events": events_store.event_catalog()}

        async def on_events_subscribe(ctx: Any, params: Any) -> Any:
            auth = _require_event_auth(ctx, EVENTS_WRITE_SCOPE)

            def create_subscription() -> Any:
                payload = params.model_dump(by_alias=True, exclude_unset=True)
                arguments = payload.get("arguments") or {}
                job_id = arguments.get("job_id")
                if job_id is not None:
                    service.store.require_owner(auth.principal, job_id)
                return events_store.subscribe(auth, payload)

            try:
                return await asyncio.to_thread(create_subscription)
            except CallbackEndpointError as exc:
                from mcp.shared.exceptions import MCPError
                raise MCPError(
                    code=-32015,
                    message="Callback endpoint verification failed",
                    data={"reason": exc.reason},
                ) from exc
            except (NotAuthorized, InvalidIdentifier) as exc:
                from mcp.shared.exceptions import MCPError
                raise MCPError(
                    code=-32602,
                    message="Invalid event subscription",
                    data={"reason": "job_not_owned"},
                ) from exc
            except ValueError as exc:
                from mcp.shared.exceptions import MCPError
                raise MCPError(
                    code=-32602,
                    message="Invalid event subscription",
                    data={"reason": "invalid_subscription"},
                ) from exc

        async def on_events_unsubscribe(ctx: Any, params: Any) -> Any:
            auth = _require_event_auth(ctx, EVENTS_WRITE_SCOPE)
            return await asyncio.to_thread(
                events_store.unsubscribe,
                auth,
                params.model_dump(by_alias=True, exclude_unset=True),
            )

        server.add_request_handler("events/list", EventsListParams, on_events_list)
        server.add_request_handler("events/subscribe", EventsSubscribeParams, on_events_subscribe)
        server.add_request_handler("events/unsubscribe", EventsUnsubscribeParams, on_events_unsubscribe)

        async def advertise_events_capability(ctx: Any, call_next: Any) -> Any:
            result = await call_next(ctx)
            if ctx.method in ("initialize", "server/discover") and isinstance(result, dict):
                capabilities = result.get("capabilities")
                if isinstance(capabilities, dict):
                    result["capabilities"] = {**capabilities, "events": {}}
            return result

        server.middleware.append(advertise_events_capability)

    allowed_hosts = [
        resource.netloc,
        resource.netloc + ":*",
        "127.0.0.1:*",
        "localhost:*",
        "[::1]:*",
    ]

    allowed_origins = [
        resource_origin,
        "http://127.0.0.1:*",
        "http://localhost:*",
        "http://[::1]:*",
    ]

    transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=allowed_hosts,
        allowed_origins=allowed_origins,
    )

    app = server.streamable_http_app(
        streamable_http_path=endpoint_path,
        stateless_http=bool(stateless_http),
        max_request_body_size=MAX_HTTP_BODY_BYTES,
        transport_security=transport_security,
    )

    _auth_log_lock = threading.Lock()
    _auth_log_windows: Dict[str, Tuple[float, int]] = {}

    def _auth_log_event(level: str, reason: str, method: str, path: str, has_session_header: bool = False) -> None:
        now = _AUTH_LOG_CLOCK()
        key = level + ":" + reason
        with _auth_log_lock:
            started, count = _auth_log_windows.get(key, (now, 0))
            if now - started >= 60.0:
                suppressed = max(0, count - 10)
                _auth_log_windows[key] = (now, 1)
                emit = True
            elif count < 10:
                suppressed = 0
                _auth_log_windows[key] = (started, count + 1)
                emit = True
            else:
                _auth_log_windows[key] = (started, count + 1)
                emit = False
                suppressed = 0
        if emit:
            log = logger.warning if level == "warning" else logger.error
            log("mcp_auth_rejected method=%s endpoint_path=%s reason=%s has_session_header=%s suppressed=%s", method, path, reason, has_session_header, suppressed)

    class _BearerAuthASGIMiddleware:
        """Authenticate each HTTP exchange before MCP protocol dispatch."""

        def __init__(self, inner: Any) -> None:
            self.inner = inner

        @staticmethod
        async def _respond(
            send: Any,
            status: int,
            body: bytes,
            extra_headers: Sequence[Tuple[bytes, bytes]] = (),
        ) -> None:
            headers = [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
                (b"cache-control", b"no-store"),
            ]

            headers.extend(extra_headers)

            await send({
                "type": "http.response.start",
                "status": status,
                "headers": headers,
            })

            await send({
                "type": "http.response.body",
                "body": body,
            })

        async def __call__(
            self,
            scope: Any,
            receive: Any,
            send: Any,
        ) -> None:
            path = scope.get("path", "")
            endpoint_prefix = endpoint_path.rstrip("/")

            is_endpoint_path = (
                path == endpoint_path
                or path.startswith(endpoint_prefix + "/")
            )

            if scope.get("type") != "http" or not is_endpoint_path:
                await self.inner(scope, receive, send)
                return

            if stateless_http and str(scope.get("method", "")).upper() in {"GET", "DELETE"} and path == endpoint_path:
                await self._respond(send, 405, b"", ((b"allow", b"POST"),))
                return

            headers = {}

            for key, value in scope.get("headers", ()):
                headers[key.decode("latin-1").lower()] = (
                    value.decode("latin-1")
                )

            raw_method = str(scope.get("method", ""))
            method = raw_method.upper() if re.fullmatch(r"[A-Za-z]{1,16}", raw_method) else "OTHER"
            safe_path = endpoint_path if path == endpoint_path else endpoint_path + "/<subpath>"
            has_session_header = bool(headers.get("mcp-session-id"))
            authorization = headers.get("authorization")

            challenge = (
                'Bearer realm="session-ops", resource_metadata="'
                + resource_metadata_url
                + '", scope="'
                + challenge_scope
                + '"'
            )

            if authorization is None:
                _auth_log_event("warning", "missing_authorization", method, safe_path, has_session_header)
                await self._respond(
                    send,
                    401,
                    b"",
                    ((
                        b"www-authenticate",
                        challenge.encode("latin-1"),
                    ),),
                )
                return

            parts = authorization.split(None, 1)

            if (
                len(parts) != 2
                or parts[0].lower() != "bearer"
                or not parts[1].strip()
                or any(ch.isspace() for ch in parts[1].strip())
            ):
                _auth_log_event("warning", "malformed_authorization", method, safe_path, has_session_header)
                invalid_challenge = (
                    challenge + ', error="invalid_token"'
                )

                await self._respond(
                    send,
                    401,
                    b"",
                    ((
                        b"www-authenticate",
                        invalid_challenge.encode("latin-1"),
                    ),),
                )
                return

            token = parts[1].strip()
            loop = asyncio.get_running_loop()

            if not _AUTH_VERIFY_SLOTS.acquire(blocking=False):
                _auth_log_event("error", "slots_exhausted", method, safe_path, has_session_header)
                envelope = _error(
                    "DEPENDENCY_UNAVAILABLE",
                    str(uuid.uuid4()),
                )

                await self._respond(
                    send,
                    503,
                    _json_bytes(envelope),
                )
                return

            try:
                verify_job = _AUTH_EXECUTOR.submit(
                    token_provider.verify,
                    token,
                )

                verify_job.add_done_callback(
                    lambda _job: _AUTH_VERIFY_SLOTS.release()
                )

                verify_future = asyncio.wrap_future(
                    verify_job,
                    loop=loop,
                )

            except Exception:
                _AUTH_VERIFY_SLOTS.release()
                _auth_log_event("error", "internal", method, safe_path, has_session_header)

                envelope = _error(
                    "INTERNAL",
                    str(uuid.uuid4()),
                )

                await self._respond(
                    send,
                    500,
                    _json_bytes(envelope),
                )
                return

            try:
                auth = await asyncio.wait_for(
                    verify_future,
                    timeout=AUTH_VERIFY_DEADLINE_SECONDS,
                )

            except asyncio.TimeoutError:
                _auth_log_event("error", "verify_timeout", method, safe_path, has_session_header)
                envelope = _error(
                    "DEPENDENCY_UNAVAILABLE",
                    str(uuid.uuid4()),
                )

                await self._respond(
                    send,
                    503,
                    _json_bytes(envelope),
                )
                return

            except AuthenticationError as exc:
                if getattr(exc, "category", "") == "dependency_unavailable":
                    _auth_log_event("error", "dependency_unavailable", method, safe_path, has_session_header)
                    envelope = _error(
                        "DEPENDENCY_UNAVAILABLE",
                        str(uuid.uuid4()),
                    )

                    await self._respond(
                        send,
                        503,
                        _json_bytes(envelope),
                    )
                    return

                _auth_log_event("warning", getattr(exc, "category", "invalid_token"), method, safe_path, has_session_header)
                invalid_challenge = (
                    challenge + ', error="invalid_token"'
                )

                await self._respond(
                    send,
                    401,
                    b"",
                    ((
                        b"www-authenticate",
                        invalid_challenge.encode("latin-1"),
                    ),),
                )
                return

            except Exception:
                _auth_log_event("error", "internal", method, safe_path, has_session_header)
                envelope = _error(
                    "INTERNAL",
                    str(uuid.uuid4()),
                )

                await self._respond(
                    send,
                    500,
                    _json_bytes(envelope),
                )
                return

            if not isinstance(auth, AuthContext):
                _auth_log_event("warning", "invalid_auth_context", method, safe_path, has_session_header)
                invalid_challenge = (
                    challenge + ', error="invalid_token"'
                )

                await self._respond(
                    send,
                    401,
                    b"",
                    ((
                        b"www-authenticate",
                        invalid_challenge.encode("latin-1"),
                    ),),
                )
                return

            state = scope.setdefault("state", {})
            state["session_ops_auth"] = auth

            await self.inner(scope, receive, send)

    return _BearerAuthASGIMiddleware(app)
