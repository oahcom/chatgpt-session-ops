"""MCP tool service and Streamable HTTP binding.

The service layer is independent of the MCP SDK. Only build_mcp_server()
imports the optional SDK.

Python source syntax: 3.11+
MCP SDK runtime: mcp==2.3.0
"""

from __future__ import annotations

import sys
from datetime import datetime, timezone
from contextvars import ContextVar
import asyncio
import atexit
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

from src.session_ops.mcp_server_pkg.schemas import (
    CREATE_ENQUEUE_HEADROOM_SECONDS,
    DEFAULT_PAGE_SIZE,
    MAX_CONTEXT_CONTENT_BYTES,
    MAX_CONTEXT_CONTENT_CHARS,
    MAX_CONTEXT_ENTRIES,
    MAX_CONTEXT_TOTAL_CONTENT_BYTES,
    MAX_CREATE_MEMORY_CONTEXT_CHARS,
    MAX_CURSOR_CHARS,
    MAX_HTTP_BODY_BYTES,
    MAX_MCP_RESPONSE_BYTES,
    MAX_PAGE_SIZE,
    MAX_QUERY_BYTES,
    MAX_QUERY_CHARS,
    MAX_STRUCTURED_CONTENT_BYTES,
    MCP_SERVER_INSTRUCTIONS,
    MCP_SERVER_NAME,
    MCP_SERVER_VERSION,
    MIN_PAGE_SIZE,
    READ_ONLY_TOOLS,
    TOOL_DESCRIPTIONS,
    TOOL_SCHEMAS,
    _ACCOUNT,
    _ASSIGNMENT_ID,
    _ATTEMPT_ID,
    _CURSOR,
    _DB_MUTATION_TOOLS,
    _ERROR_MESSAGES,
    _GIT_SHA,
    _GRANT_SCOPE,
    _ID,
    _IDEMPOTENCY_KEY,
    _JOB_ID,
    _LINK_ID,
    _MESSAGE_ID,
    _MUTABLE_WORK_ITEM_STATUS,
    _PAGE_SIZE,
    _PROMPT,
    _READ_LIMIT,
    _RETRYABLE,
    _SESSION_ID,
    _SHA256_HEX,
    _STATUS,
    _WORK_ITEM_ID,
    _object_schema,
    build_mcp_server_instructions,
)

def _facade_attr(name, default):
    import sys
    facade = sys.modules.get('src.session_ops.mcp_server')
    if facade is None:
        return default
    return getattr(facade, name, default)

DB_DEADLINE_SECONDS = 10.0
ADAPTER_DEADLINE_SECONDS = 8.0
DB_OUTER_HEADROOM_SECONDS = 0.5
REQUEST_DEADLINE_SECONDS = 12.0
CHATGPT_READ_REQUEST_DEADLINE_SECONDS = 20.0
CHATGPT_JOB_WAIT_REQUEST_DEADLINE_SECONDS = 260.0
_ACTIVE_REQUEST_DEADLINE: ContextVar[Optional[float]] = ContextVar('active_request_deadline', default=None)
AUTH_VERIFY_DEADLINE_SECONDS = 3.5
logger = logging.getLogger('src.session_ops.mcp_server')
_AUTH_LOG_CLOCK = time.monotonic
_DB_EXECUTOR = ThreadPoolExecutor(max_workers=8, thread_name_prefix='session-ops-db')
_DB_SLOTS = threading.BoundedSemaphore(16)
_AUTH_VERIFY_WORKERS = 4
_AUTH_VERIFY_MAX_INFLIGHT = 8
_AUTH_EXECUTOR = ThreadPoolExecutor(max_workers=_AUTH_VERIFY_WORKERS, thread_name_prefix='session-ops-auth')
_AUTH_VERIFY_SLOTS = threading.BoundedSemaphore(_AUTH_VERIFY_MAX_INFLIGHT)

def _bounded_env_workers(env_var: str, *, default: int, minimum: int, maximum: int) -> int:
    raw = os.environ.get(env_var, str(default)).strip()
    try:
        workers = int(raw)
    except (TypeError, ValueError, OverflowError):
        workers = default
    return max(minimum, min(maximum, workers))

def _bounded_chatgpt_read_workers() -> int:
    return _bounded_env_workers('SO_MCP_CHATGPT_READ_WORKERS', default=4, minimum=1, maximum=16)
_CHATGPT_READ_WORKERS = _bounded_chatgpt_read_workers()
_CHATGPT_READ_EXECUTOR = ThreadPoolExecutor(max_workers=_CHATGPT_READ_WORKERS, thread_name_prefix='session-ops-chatgpt-read')
_CHATGPT_READ_SLOTS = threading.BoundedSemaphore(_CHATGPT_READ_WORKERS)
_CHATGPT_READ_INFLIGHT_LOCK = threading.Lock()
_CHATGPT_READ_INFLIGHT_KEYS = set()

def _bounded_chatgpt_job_wait_workers() -> int:
    return _bounded_env_workers('SO_MCP_CHATGPT_JOB_WAIT_WORKERS', default=32, minimum=1, maximum=64)
_CHATGPT_JOB_WAIT_WORKERS = _bounded_chatgpt_job_wait_workers()
_CHATGPT_JOB_WAIT_EXECUTOR = ThreadPoolExecutor(max_workers=_CHATGPT_JOB_WAIT_WORKERS, thread_name_prefix='session-ops-job-wait')
_CHATGPT_JOB_WAIT_SLOTS = threading.BoundedSemaphore(_CHATGPT_JOB_WAIT_WORKERS)

def _bounded_fast_tool_workers() -> int:
    return _bounded_env_workers('SO_MCP_FAST_TOOL_WORKERS', default=16, minimum=1, maximum=64)
_FAST_TOOL_WORKERS = _bounded_fast_tool_workers()
_FAST_TOOL_EXECUTOR = ThreadPoolExecutor(max_workers=_FAST_TOOL_WORKERS, thread_name_prefix='session-ops-fast-tool')

def _shutdown_executors(*, wait: bool = False) -> None:
    """Best-effort, idempotent shutdown of all 5 module-level executors on process exit."""
    seen: set[int] = set()
    for attr_name, default_executor in (
        ('_CHATGPT_JOB_WAIT_EXECUTOR', _CHATGPT_JOB_WAIT_EXECUTOR),
        ('_FAST_TOOL_EXECUTOR', _FAST_TOOL_EXECUTOR),
        ('_CHATGPT_READ_EXECUTOR', _CHATGPT_READ_EXECUTOR),
        ('_AUTH_EXECUTOR', _AUTH_EXECUTOR),
        ('_DB_EXECUTOR', _DB_EXECUTOR),
    ):
        executor = _facade_attr(attr_name, default_executor)
        if executor is None or id(executor) in seen:
            continue
        seen.add(id(executor))
        shutdown = getattr(executor, 'shutdown', None)
        if callable(shutdown):
            try:
                shutdown(wait=wait, cancel_futures=True)
            except TypeError:
                try:
                    shutdown(wait=wait)
                except Exception:
                    pass
            except Exception:
                pass

atexit.register(_shutdown_executors)

class _DeadlineExceeded(Exception):
    pass

class _IndeterminateOperation(Exception):
    """A DB mutation is still running after its caller deadline."""

class _ResourceExhausted(Exception):
    """Bounded execution capacity is full."""

def _submit_chatgpt_read(function: Any, *, key: Any):
    """Submit one bounded single-flight read; admission is immediate."""
    with _facade_attr('_CHATGPT_READ_INFLIGHT_LOCK', _CHATGPT_READ_INFLIGHT_LOCK):
        if key in _facade_attr('_CHATGPT_READ_INFLIGHT_KEYS', _CHATGPT_READ_INFLIGHT_KEYS):
            raise _facade_attr('_ResourceExhausted', _ResourceExhausted)('the same ChatGPT read is already in flight')
        if not _facade_attr('_CHATGPT_READ_SLOTS', _CHATGPT_READ_SLOTS).acquire(blocking=False):
            raise _facade_attr('_ResourceExhausted', _ResourceExhausted)('ChatGPT read capacity is occupied')
        _facade_attr('_CHATGPT_READ_INFLIGHT_KEYS', _CHATGPT_READ_INFLIGHT_KEYS).add(key)
    try:
        future = _facade_attr('_CHATGPT_READ_EXECUTOR', _CHATGPT_READ_EXECUTOR).submit(function)
    except BaseException:
        with _facade_attr('_CHATGPT_READ_INFLIGHT_LOCK', _CHATGPT_READ_INFLIGHT_LOCK):
            _facade_attr('_CHATGPT_READ_INFLIGHT_KEYS', _CHATGPT_READ_INFLIGHT_KEYS).discard(key)
        _facade_attr('_CHATGPT_READ_SLOTS', _CHATGPT_READ_SLOTS).release()
        raise

    def release(_future):
        with _facade_attr('_CHATGPT_READ_INFLIGHT_LOCK', _CHATGPT_READ_INFLIGHT_LOCK):
            _facade_attr('_CHATGPT_READ_INFLIGHT_KEYS', _CHATGPT_READ_INFLIGHT_KEYS).discard(key)
        _facade_attr('_CHATGPT_READ_SLOTS', _CHATGPT_READ_SLOTS).release()
    future.add_done_callback(release)
    return future

def _chatgpt_read_key(tool_name: str, auth: AuthContext, arguments: Any, request_id: str):
    principal = auth.principal
    identity = (auth.issuer, auth.realm_namespace, auth.subject, principal.tenant_id, principal.principal_id)
    if tool_name == 'chatgpt.session.read':
        conversation_id = arguments.get('conversation_id') if isinstance(arguments, Mapping) else None
        if not isinstance(conversation_id, str) or not conversation_id:
            return (tool_name, *identity, 'invalid', request_id)
        return (tool_name, *identity, conversation_id)
    raise ValueError('tool is not a ChatGPT read')

def _chatgpt_read_log_hashes(auth: AuthContext, request_id: str, read_key: Any):
    identity_hash = hashlib.sha256('|'.join((auth.issuer, auth.realm_namespace, auth.subject, auth.principal.tenant_id, auth.principal.principal_id)).encode('utf-8')).hexdigest()[:16]
    request_hash = hashlib.sha256(str(request_id).encode('utf-8')).hexdigest()[:16]
    resource_hash = hashlib.sha256(repr(read_key).encode('utf-8')).hexdigest()[:16]
    return (identity_hash, request_hash, resource_hash)

async def _run_chatgpt_read(function: Any, *, timeout: float, key: Any):
    """Await a read without cancelling its tracked worker thread."""
    concurrent_future = _facade_attr('_submit_chatgpt_read', _submit_chatgpt_read)(function, key=key)
    async_future = asyncio.wrap_future(concurrent_future)
    return await asyncio.wait_for(asyncio.shield(async_future), timeout=timeout)

def _submit_chatgpt_job_wait(function: Any):
    """Submit one bounded chatgpt.job.wait onto its dedicated executor; admission is immediate."""
    slots = _facade_attr('_CHATGPT_JOB_WAIT_SLOTS', _CHATGPT_JOB_WAIT_SLOTS)
    if not slots.acquire(blocking=False):
        raise _facade_attr('_ResourceExhausted', _ResourceExhausted)('ChatGPT job wait capacity is occupied')
    try:
        future = _facade_attr('_CHATGPT_JOB_WAIT_EXECUTOR', _CHATGPT_JOB_WAIT_EXECUTOR).submit(function)
    except BaseException:
        slots.release()
        raise

    def release(_future):
        slots.release()
    future.add_done_callback(release)
    return future

async def _run_chatgpt_job_wait(function: Any, *, timeout: float):
    """Await a chatgpt.job.wait call without cancelling its tracked worker thread."""
    concurrent_future = _facade_attr('_submit_chatgpt_job_wait', _submit_chatgpt_job_wait)(function)
    async_future = asyncio.wrap_future(concurrent_future)
    return await asyncio.wait_for(asyncio.shield(async_future), timeout=timeout)

class _ProtocolError(Exception):
    pass
