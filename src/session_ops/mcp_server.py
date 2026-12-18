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

from src.session_ops.mcp_server_pkg import schemas as _schemas
from src.session_ops.mcp_server_pkg import executors as _executors
from src.session_ops.mcp_server_pkg import redaction_validation as _redaction_validation
from src.session_ops.mcp_server_pkg import projections as _projections
from src.session_ops.mcp_server_pkg import tool_handlers_work_items as _tool_handlers_work_items
from src.session_ops.mcp_server_pkg import tool_handlers_sessions_events as _tool_handlers_sessions_events
from src.session_ops.mcp_server_pkg import asgi_builder as _asgi_builder

ADAPTER_DEADLINE_SECONDS = getattr(_executors, 'ADAPTER_DEADLINE_SECONDS')
AUTH_VERIFY_DEADLINE_SECONDS = getattr(_executors, 'AUTH_VERIFY_DEADLINE_SECONDS')
CHATGPT_JOB_WAIT_REQUEST_DEADLINE_SECONDS = getattr(_executors, 'CHATGPT_JOB_WAIT_REQUEST_DEADLINE_SECONDS')
CHATGPT_READ_REQUEST_DEADLINE_SECONDS = getattr(_executors, 'CHATGPT_READ_REQUEST_DEADLINE_SECONDS')
CREATE_ENQUEUE_HEADROOM_SECONDS = getattr(_schemas, 'CREATE_ENQUEUE_HEADROOM_SECONDS')
DB_DEADLINE_SECONDS = getattr(_executors, 'DB_DEADLINE_SECONDS')
DB_OUTER_HEADROOM_SECONDS = getattr(_executors, 'DB_OUTER_HEADROOM_SECONDS')
DEFAULT_PAGE_SIZE = getattr(_schemas, 'DEFAULT_PAGE_SIZE')
JOB_STATUSES = getattr(_projections, 'JOB_STATUSES')
JWT_MIN_TOTAL_CHARS = getattr(_redaction_validation, 'JWT_MIN_TOTAL_CHARS')
MAX_ARGUMENT_ERRORS = getattr(_redaction_validation, 'MAX_ARGUMENT_ERRORS')
MAX_CONTEXT_CONTENT_BYTES = getattr(_schemas, 'MAX_CONTEXT_CONTENT_BYTES')
MAX_CONTEXT_CONTENT_CHARS = getattr(_schemas, 'MAX_CONTEXT_CONTENT_CHARS')
MAX_CONTEXT_ENTRIES = getattr(_schemas, 'MAX_CONTEXT_ENTRIES')
MAX_CONTEXT_TOTAL_CONTENT_BYTES = getattr(_schemas, 'MAX_CONTEXT_TOTAL_CONTENT_BYTES')
MAX_CREATE_MEMORY_CONTEXT_CHARS = getattr(_schemas, 'MAX_CREATE_MEMORY_CONTEXT_CHARS')
MAX_CURSOR_CHARS = getattr(_schemas, 'MAX_CURSOR_CHARS')
MAX_DETAIL_CHARS = getattr(_redaction_validation, 'MAX_DETAIL_CHARS')
MAX_HTTP_BODY_BYTES = getattr(_schemas, 'MAX_HTTP_BODY_BYTES')
MAX_MCP_RESPONSE_BYTES = getattr(_schemas, 'MAX_MCP_RESPONSE_BYTES')
MAX_PAGE_SIZE = getattr(_schemas, 'MAX_PAGE_SIZE')
MAX_QUERY_BYTES = getattr(_schemas, 'MAX_QUERY_BYTES')
MAX_QUERY_CHARS = getattr(_schemas, 'MAX_QUERY_CHARS')
MAX_REDACT_INPUT_CHARS = getattr(_redaction_validation, 'MAX_REDACT_INPUT_CHARS')
MAX_STRUCTURED_CONTENT_BYTES = getattr(_schemas, 'MAX_STRUCTURED_CONTENT_BYTES')
MCP_SERVER_INSTRUCTIONS = getattr(_schemas, 'MCP_SERVER_INSTRUCTIONS')
MCP_SERVER_NAME = getattr(_schemas, 'MCP_SERVER_NAME')
MCP_SERVER_VERSION = getattr(_schemas, 'MCP_SERVER_VERSION')
MESSAGE_ROLES = getattr(_projections, 'MESSAGE_ROLES')
MIN_PAGE_SIZE = getattr(_schemas, 'MIN_PAGE_SIZE')
READ_ONLY_TOOLS = getattr(_schemas, 'READ_ONLY_TOOLS')
REQUEST_DEADLINE_SECONDS = getattr(_executors, 'REQUEST_DEADLINE_SECONDS')
SessionMemoryMixin = getattr(_tool_handlers_sessions_events, 'SessionMemoryMixin')
TOOL_DESCRIPTIONS = getattr(_schemas, 'TOOL_DESCRIPTIONS')
TOOL_SCHEMAS = getattr(_schemas, 'TOOL_SCHEMAS')
_ACCOUNT = getattr(_schemas, '_ACCOUNT')
_ACTIVE_REQUEST_DEADLINE = getattr(_executors, '_ACTIVE_REQUEST_DEADLINE')
_ASSIGNMENT_ID = getattr(_schemas, '_ASSIGNMENT_ID')
_ATTEMPT_ID = getattr(_schemas, '_ATTEMPT_ID')
_AUTH_EXECUTOR = getattr(_executors, '_AUTH_EXECUTOR')
_AUTH_LOG_CLOCK = getattr(_executors, '_AUTH_LOG_CLOCK')
_AUTH_VERIFY_MAX_INFLIGHT = getattr(_executors, '_AUTH_VERIFY_MAX_INFLIGHT')
_AUTH_VERIFY_SLOTS = getattr(_executors, '_AUTH_VERIFY_SLOTS')
_AUTH_VERIFY_WORKERS = getattr(_executors, '_AUTH_VERIFY_WORKERS')
_ArgumentError = getattr(_redaction_validation, '_ArgumentError')
_CHATGPT_READ_EXECUTOR = getattr(_executors, '_CHATGPT_READ_EXECUTOR')
_CHATGPT_READ_INFLIGHT_KEYS = getattr(_executors, '_CHATGPT_READ_INFLIGHT_KEYS')
_CHATGPT_READ_INFLIGHT_LOCK = getattr(_executors, '_CHATGPT_READ_INFLIGHT_LOCK')
_CHATGPT_READ_SLOTS = getattr(_executors, '_CHATGPT_READ_SLOTS')
_CHATGPT_READ_WORKERS = getattr(_executors, '_CHATGPT_READ_WORKERS')
_CHATGPT_JOB_WAIT_EXECUTOR = getattr(_executors, '_CHATGPT_JOB_WAIT_EXECUTOR')
_CHATGPT_JOB_WAIT_SLOTS = getattr(_executors, '_CHATGPT_JOB_WAIT_SLOTS')
_CHATGPT_JOB_WAIT_WORKERS = getattr(_executors, '_CHATGPT_JOB_WAIT_WORKERS')
_CURSOR = getattr(_schemas, '_CURSOR')
_DB_EXECUTOR = getattr(_executors, '_DB_EXECUTOR')
_DB_MUTATION_TOOLS = getattr(_schemas, '_DB_MUTATION_TOOLS')
_DB_SLOTS = getattr(_executors, '_DB_SLOTS')
_DeadlineExceeded = getattr(_executors, '_DeadlineExceeded')
_ENTROPY = getattr(_redaction_validation, '_ENTROPY')
_ENTROPY_CLASSES = getattr(_redaction_validation, '_ENTROPY_CLASSES')
_ERROR_MESSAGES = getattr(_schemas, '_ERROR_MESSAGES')
_FAST_TOOL_EXECUTOR = getattr(_executors, '_FAST_TOOL_EXECUTOR')
_FAST_TOOL_WORKERS = getattr(_executors, '_FAST_TOOL_WORKERS')
_GIT_SHA = getattr(_schemas, '_GIT_SHA')
_GRANT_SCOPE = getattr(_schemas, '_GRANT_SCOPE')
_HAS_BASE64_SYMBOL = getattr(_redaction_validation, '_HAS_BASE64_SYMBOL')
_HAS_DIGIT = getattr(_redaction_validation, '_HAS_DIGIT')
_HAS_UPPER = getattr(_redaction_validation, '_HAS_UPPER')
_ID = getattr(_schemas, '_ID')
_IDEMPOTENCY_KEY = getattr(_schemas, '_IDEMPOTENCY_KEY')
_IndeterminateOperation = getattr(_executors, '_IndeterminateOperation')
_JOB_ID = getattr(_schemas, '_JOB_ID')
_JWT = getattr(_redaction_validation, '_JWT')
_KEY_NAME = getattr(_redaction_validation, '_KEY_NAME')
_KV_BARE = getattr(_redaction_validation, '_KV_BARE')
_KV_QUOTED = getattr(_redaction_validation, '_KV_QUOTED')
_LINK_ID = getattr(_schemas, '_LINK_ID')
_MESSAGE_ID = getattr(_schemas, '_MESSAGE_ID')
_MUTABLE_WORK_ITEM_STATUS = getattr(_schemas, '_MUTABLE_WORK_ITEM_STATUS')
_PAGE_SIZE = getattr(_schemas, '_PAGE_SIZE')
_PROMPT = getattr(_schemas, '_PROMPT')
_ProtocolError = getattr(_executors, '_ProtocolError')
_READ_LIMIT = getattr(_schemas, '_READ_LIMIT')
_REDACTIONS = getattr(_redaction_validation, '_REDACTIONS')
_RETRYABLE = getattr(_schemas, '_RETRYABLE')
_ResourceExhausted = getattr(_executors, '_ResourceExhausted')
_SEPARATOR = getattr(_redaction_validation, '_SEPARATOR')
_SESSION_ID = getattr(_schemas, '_SESSION_ID')
_SHA256_HEX = getattr(_schemas, '_SHA256_HEX')
_STATUS = getattr(_schemas, '_STATUS')
_WORK_ITEM_ID = getattr(_schemas, '_WORK_ITEM_ID')
_argument_details = getattr(_redaction_validation, '_argument_details')
_bounded_chatgpt_read_workers = getattr(_executors, '_bounded_chatgpt_read_workers')
_bounded_chatgpt_job_wait_workers = getattr(_executors, '_bounded_chatgpt_job_wait_workers')
_bounded_fast_tool_workers = getattr(_executors, '_bounded_fast_tool_workers')
_chatgpt_read_key = getattr(_executors, '_chatgpt_read_key')
_chatgpt_read_log_hashes = getattr(_executors, '_chatgpt_read_log_hashes')
_check_value = getattr(_redaction_validation, '_check_value')
_detail = getattr(_projections, '_detail')
_error = getattr(_redaction_validation, '_error')
_exception_code = getattr(_projections, '_exception_code')
_field_path = getattr(_redaction_validation, '_field_path')
_job_status = getattr(_projections, '_job_status')
_json_bytes = getattr(_redaction_validation, '_json_bytes')
_mask_entropy = getattr(_redaction_validation, '_mask_entropy')
_mask_jwt = getattr(_redaction_validation, '_mask_jwt')
_mcp_session_id = getattr(_redaction_validation, '_mcp_session_id')
_object_schema = getattr(_schemas, '_object_schema')
_optional_int = getattr(_projections, '_optional_int')
_optional_text = getattr(_projections, '_optional_text')
_page_dict = getattr(_projections, '_page_dict')
_project_job = getattr(_projections, '_project_job')
_project_job_submission = getattr(_projections, '_project_job_submission')
_project_messages = getattr(_projections, '_project_messages')
_project_sessions = getattr(_projections, '_project_sessions')
_read_bool_env = getattr(_projections, '_read_bool_env')
_record_dict = getattr(_projections, '_record_dict')
_redact = getattr(_redaction_validation, '_redact')
_request_scoped_idempotency_key = getattr(_redaction_validation, '_request_scoped_idempotency_key')
_require_object = getattr(_projections, '_require_object')
_require_text = getattr(_projections, '_require_text')
_run_chatgpt_read = getattr(_executors, '_run_chatgpt_read')
_run_chatgpt_job_wait = getattr(_executors, '_run_chatgpt_job_wait')
_shutdown_executors = getattr(_executors, '_shutdown_executors')
_submit_chatgpt_read = getattr(_executors, '_submit_chatgpt_read')
_submit_chatgpt_job_wait = getattr(_executors, '_submit_chatgpt_job_wait')
_success = getattr(_redaction_validation, '_success')
_validate_arguments = getattr(_redaction_validation, '_validate_arguments')
build_mcp_server = getattr(_asgi_builder, 'build_mcp_server')
build_mcp_server_instructions = getattr(_schemas, 'build_mcp_server_instructions')
dispatch_session_event_tool = getattr(_tool_handlers_sessions_events, 'dispatch_session_event_tool')
dispatch_work_item_tool = getattr(_tool_handlers_work_items, 'dispatch_work_item_tool')
logger = getattr(_executors, 'logger')

from src.session_ops.mcp_server_pkg import tool_handlers_work_items as _work
from src.session_ops.mcp_server_pkg import tool_handlers_sessions_events as _sessions
from src.session_ops.mcp_server_pkg import asgi_builder as _asgi

class MCPToolService(SessionMemoryMixin):
    def __init__(self, store: Any, *, memory_adapter: Optional[Sequence[str]]=None, session_ops: Any=None, work_item_submit_enabled: Optional[bool]=None, events_store: Any=None, memory_capability_key: bytes | None=None, memory_capability_signer: Any=None, memory_capability_enabled: bool | None=None):
        if store is None:
            raise ValueError('SecureWorkItemStore is required')
        self.store = store
        self.events_store = events_store
        (
            self.memory_capability_enabled,
            self.memory_capability_key,
            self.memory_capability_signer,
        ) = self._resolve_memory_capability(
            memory_capability_enabled,
            memory_capability_key,
            memory_capability_signer,
        )
        self.memory_adapter_command = self._normalize_memory_adapter(memory_adapter)
        self.work_item_submit_enabled = self._resolve_work_item_submit_enabled(
            work_item_submit_enabled
        )
        self.session_ops = session_ops
        if self.session_ops is not None:
            self._validate_session_ops(self.session_ops)
            self.session_ops.memory_adapter_command = self.memory_adapter_command
            self.session_ops.memory_capability_key = self.memory_capability_key
            self.session_ops.memory_capability_signer = self.memory_capability_signer
            self.session_ops.memory_capability_enabled = self.memory_capability_enabled

    @staticmethod
    def _resolve_memory_capability(
        memory_capability_enabled: bool | None,
        memory_capability_key: bytes | None,
        memory_capability_signer: Any,
    ) -> Tuple[bool, bytes | None, Any]:
        from src.session_ops.memory_adapter_client import (
            load_capability_key_file,
            parse_capability_key_hex,
            resolve_memory_capability_enabled,
        )
        enabled = resolve_memory_capability_enabled(
            memory_capability_enabled,
            key=memory_capability_key,
            signer=memory_capability_signer,
        )
        if not enabled:
            return False, None, None
        if memory_capability_key is None and memory_capability_signer is None:
            raw_key = (os.environ.get('SO_MCP_MEMORY_CAPABILITY_KEY') or '').strip()
            if raw_key:
                memory_capability_key = parse_capability_key_hex(raw_key)
            else:
                key_file = (os.environ.get('SO_MCP_MEMORY_CAPABILITY_KEY_FILE') or '').strip()
                if key_file:
                    memory_capability_key = load_capability_key_file(key_file)
        if memory_capability_signer is not None and not callable(memory_capability_signer):
            raise ValueError('memory_capability_signer must be callable')
        if memory_capability_key is None and memory_capability_signer is None:
            raise ValueError('capability mode requires SO_MCP_MEMORY_CAPABILITY_KEY or a signer')
        if memory_capability_key is not None and (
            not isinstance(memory_capability_key, bytes) or len(memory_capability_key) < 32
        ):
            raise ValueError('memory capability signing key must contain at least 32 bytes')
        return True, memory_capability_key, memory_capability_signer

    @staticmethod
    def _normalize_memory_adapter(
        memory_adapter: Optional[Sequence[str]],
    ) -> Optional[Tuple[str, ...]]:
        if memory_adapter is None:
            return None
        if isinstance(memory_adapter, (str, bytes)):
            raise ValueError('memory_adapter must be a command sequence')
        command = tuple(memory_adapter)
        if not command or not all((isinstance(part, str) and part for part in command)):
            raise ValueError('memory_adapter command is invalid')
        return command

    @staticmethod
    def _resolve_work_item_submit_enabled(work_item_submit_enabled: Optional[bool]) -> bool:
        if work_item_submit_enabled is None:
            return _read_bool_env('SO_MCP_WORK_ITEM_SUBMIT_ENABLED', default=False)
        if isinstance(work_item_submit_enabled, bool):
            return work_item_submit_enabled
        raise ValueError('work_item_submit_enabled must be a boolean')

    def list_tool_names(self) -> Tuple[str, ...]:
        """Return only tools whose optional backing dependencies are configured."""
        return tuple((name for name in TOOL_SCHEMAS if (name != 'work_item.submit' or self.work_item_submit_enabled) and (name != 'work_item.pr.bind' or self.events_store is not None) and (name not in ('chatgpt.events.list', 'chatgpt.events.ack') or self.events_store is not None)))

    @staticmethod
    def _validate_session_ops(session_ops: Any) -> None:
        required_methods = ('enqueue', 'get_job', 'list_sessions', 'read_session')
        if not all((callable(getattr(session_ops, method, None)) for method in required_methods)):
            raise ValueError('session_ops client must implement the local Session Ops interface')

    @staticmethod
    def _run_db(function: Any, *, mutation: bool=False) -> Any:
        timeout = DB_DEADLINE_SECONDS
        request_deadline = _ACTIVE_REQUEST_DEADLINE.get()
        if request_deadline is not None:
            remaining = request_deadline - time.monotonic() - DB_OUTER_HEADROOM_SECONDS
            if remaining <= 0:
                raise _DeadlineExceeded('request deadline exceeded before database operation')
            timeout = min(timeout, remaining)
        if not _DB_SLOTS.acquire(blocking=False):
            raise _ResourceExhausted('database operation capacity is full')
        try:
            future = _DB_EXECUTOR.submit(function)
        except BaseException:
            _DB_SLOTS.release()
            raise
        future.add_done_callback(lambda _future: _DB_SLOTS.release())
        try:
            return future.result(timeout=timeout)
        except FutureTimeout:
            if future.cancel():
                raise _DeadlineExceeded('database operation cancelled before start')
            if future.done():
                return future.result()
            if mutation:
                raise _IndeterminateOperation('database mutation is still running after caller deadline')
            raise _DeadlineExceeded('database read exceeded deadline')

    def _session_ops(self) -> Any:
        """Return the in-process ChatGPT session client; never open a network sidecar."""
        if self.session_ops is not None:
            return self.session_ops
        raise SessionOpsError('DEPENDENCY_UNAVAILABLE', 'local ChatGPT session client was not configured at startup')

    def _check_tool_available(self, name: str) -> None:
        if name not in TOOL_SCHEMAS:
            raise ValueError("unknown tool")
        if name == "work_item.submit" and not self.work_item_submit_enabled:
            raise SessionOpsError("NOT_FOUND", "tool is not available")
        if name in ("chatgpt.events.list", "chatgpt.events.ack") and self.events_store is None:
            raise SessionOpsError("NOT_FOUND", "tool is not available")

    @staticmethod
    def _normalize_dispatch_arguments(
        name: str,
        arguments: Mapping[str, Any],
        principal: Any,
        request_id: str,
        request_session_id: Optional[str],
    ) -> Any:
        if name not in ("chatgpt.session.create", "chatgpt.session.send"):
            return arguments
        normalized_arguments: Any = {} if arguments is None else arguments
        if not isinstance(normalized_arguments, Mapping):
            return normalized_arguments
        normalized_arguments = dict(normalized_arguments)
        if normalized_arguments.get("idempotency_key"):
            return normalized_arguments
        if not request_session_id:
            raise SessionOpsError(
                "INVALID_ARGUMENT",
                "stateless HTTP requires an explicit UUIDv4 idempotency_key",
            )
        normalized_arguments["idempotency_key"] = _request_scoped_idempotency_key(
            name, principal, request_id, request_session_id
        )
        return normalized_arguments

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
            self._check_tool_available(name)

            if not isinstance(auth, AuthContext):
                raise AuthenticationError(
                    "verified authentication context required"
                )

            auth.require(*required_scopes_for_tool(name))
            principal = auth.principal
            normalized_arguments = self._normalize_dispatch_arguments(
                name, arguments, principal, request_id, request_session_id
            )
            args = _validate_arguments(name, normalized_arguments)

            if name == "work_item.pr.bind" and self.events_store is None:
                raise SessionOpsError(
                    "DEPENDENCY_UNAVAILABLE",
                    "GitHub PR binding storage is not configured",
                )

            handled, data = _work.dispatch_work_item_tool(
                self, name, args, auth, principal,
                request_id=request_id,
                request_session_id=request_session_id,
                effective_deadline=effective_deadline,
                started=started,
            )
            if not handled:
                handled, data = _sessions.dispatch_session_event_tool(
                    self, name, args, auth, principal,
                    request_id=request_id,
                    request_session_id=request_session_id,
                    effective_deadline=effective_deadline,
                    started=started,
                )
            if not handled:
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

build_mcp_server = _asgi.build_mcp_server
