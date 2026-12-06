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

from src.session_ops.mcp_server_pkg.executors import (
    ADAPTER_DEADLINE_SECONDS,
    AUTH_VERIFY_DEADLINE_SECONDS,
    CHATGPT_JOB_WAIT_REQUEST_DEADLINE_SECONDS,
    CHATGPT_READ_REQUEST_DEADLINE_SECONDS,
    DB_DEADLINE_SECONDS,
    DB_OUTER_HEADROOM_SECONDS,
    REQUEST_DEADLINE_SECONDS,
    _ACTIVE_REQUEST_DEADLINE,
    _AUTH_EXECUTOR,
    _AUTH_LOG_CLOCK,
    _AUTH_VERIFY_MAX_INFLIGHT,
    _AUTH_VERIFY_SLOTS,
    _AUTH_VERIFY_WORKERS,
    _CHATGPT_READ_EXECUTOR,
    _CHATGPT_READ_INFLIGHT_KEYS,
    _CHATGPT_READ_INFLIGHT_LOCK,
    _CHATGPT_READ_SLOTS,
    _CHATGPT_READ_WORKERS,
    _DB_EXECUTOR,
    _DB_SLOTS,
    _DeadlineExceeded,
    _IndeterminateOperation,
    _ProtocolError,
    _ResourceExhausted,
    _bounded_chatgpt_read_workers,
    _chatgpt_read_key,
    _chatgpt_read_log_hashes,
    _run_chatgpt_read,
    _submit_chatgpt_read,
    logger,
)

from src.session_ops.mcp_server_pkg.redaction_validation import (
    JWT_MIN_TOTAL_CHARS,
    MAX_ARGUMENT_ERRORS,
    MAX_DETAIL_CHARS,
    MAX_REDACT_INPUT_CHARS,
    _ArgumentError,
    _ENTROPY,
    _ENTROPY_CLASSES,
    _HAS_BASE64_SYMBOL,
    _HAS_DIGIT,
    _HAS_UPPER,
    _JWT,
    _KEY_NAME,
    _KV_BARE,
    _KV_QUOTED,
    _REDACTIONS,
    _SEPARATOR,
    _argument_details,
    _check_value,
    _error,
    _field_path,
    _json_bytes,
    _mask_entropy,
    _mask_jwt,
    _mcp_session_id,
    _redact,
    _request_scoped_idempotency_key,
    _success,
    _validate_arguments,
)

def _facade_attr(name, default):
    import sys
    facade = sys.modules.get('src.session_ops.mcp_server')
    if facade is None:
        return default
    return getattr(facade, name, default)

def _record_dict(value: Any) -> Any:
    if value is None:
        return None
    if is_dataclass(value):
        return asdict(value)
    if isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(key): _facade_attr('_record_dict', _record_dict)(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_facade_attr('_record_dict', _record_dict)(item) for item in value]
    return str(value)

def _page_dict(page: Any) -> Dict[str, Any]:
    return {'items': [_facade_attr('_record_dict', _record_dict)(item) for item in page], 'next_cursor': getattr(page, 'next_cursor', None)}
JOB_STATUSES = ('queued', 'running', 'succeeded', 'failed')
MESSAGE_ROLES = ('user', 'assistant')

def _require_object(payload: Any) -> Mapping[str, Any]:
    if not isinstance(payload, Mapping):
        raise _facade_attr('_ProtocolError', _ProtocolError)('dependency response must be an object')
    return payload

def _require_text(payload: Mapping[str, Any], key: str, *, max_chars: int=1024) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value or len(value) > max_chars:
        raise _facade_attr('_ProtocolError', _ProtocolError)('dependency response field %s is invalid' % key)
    return value

def _optional_text(payload: Mapping[str, Any], key: str, *, max_chars: int=1024) -> Optional[str]:
    value = payload.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > max_chars:
        raise _facade_attr('_ProtocolError', _ProtocolError)('dependency response field %s is invalid' % key)
    return value

def _optional_int(payload: Mapping[str, Any], key: str) -> Optional[int]:
    value = payload.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise _facade_attr('_ProtocolError', _ProtocolError)('dependency response field %s is invalid' % key)
    return value

def _job_status(payload: Mapping[str, Any]) -> str:
    status = payload.get('status')
    if status not in _facade_attr('JOB_STATUSES', JOB_STATUSES):
        raise _facade_attr('_ProtocolError', _ProtocolError)('dependency response job status is invalid')
    return status

def _project_job_submission(payload: Any, operation: str) -> Dict[str, Any]:
    payload = _facade_attr('_require_object', _require_object)(payload)
    projected = {'job_id': _facade_attr('_require_text', _require_text)(payload, 'job_id', max_chars=64), 'operation': operation, 'status': _facade_attr('_job_status', _job_status)(payload), 'created_at': _facade_attr('_require_text', _require_text)(payload, 'created_at', max_chars=64)}
    if operation == 'session.send':
        projected['conversation_id'] = _facade_attr('_optional_text', _optional_text)(payload, 'conversation_id', max_chars=64)
    return projected

def _project_job(payload: Any) -> Dict[str, Any]:
    payload = _facade_attr('_require_object', _require_object)(payload)
    terminal_version = payload.get('terminal_version')
    if isinstance(terminal_version, bool) or not isinstance(terminal_version, int) or terminal_version < 0:
        raise _facade_attr('_ProtocolError', _ProtocolError)('dependency job terminal_version is malformed')
    result = payload.get('result')
    if result is not None:
        result = _facade_attr('_require_object', _require_object)(result)
        receipt_durable = result.get('receipt_durable', False)
        if not isinstance(receipt_durable, bool):
            raise _facade_attr('_ProtocolError', _ProtocolError)('dependency job receipt_durable is malformed')
        reply_sha256 = _facade_attr('_optional_text', _optional_text)(result, 'reply_sha256', max_chars=64)
        if reply_sha256 is not None and (not re.fullmatch('[0-9a-f]{64}', reply_sha256)):
            raise _facade_attr('_ProtocolError', _ProtocolError)('dependency job reply_sha256 is malformed')
        result = {'message_id': _facade_attr('_optional_text', _optional_text)(result, 'message_id', max_chars=256), 'assistant_message_count': _facade_attr('_optional_int', _optional_int)(result, 'assistant_message_count'), 'response_chars': _facade_attr('_optional_int', _optional_int)(result, 'response_chars'), 'turn_id': _facade_attr('_optional_text', _optional_text)(result, 'turn_id', max_chars=64), 'reply_state': _facade_attr('_optional_text', _optional_text)(result, 'reply_state', max_chars=32), 'reply_source': _facade_attr('_optional_text', _optional_text)(result, 'reply_source', max_chars=32), 'reply_chars': _facade_attr('_optional_int', _optional_int)(result, 'reply_chars'), 'reply_sha256': reply_sha256, 'receipt_durable': receipt_durable, 'receipt_version': _facade_attr('_optional_int', _optional_int)(result, 'receipt_version')}
    error = payload.get('error')
    if error is not None:
        error = _facade_attr('_require_object', _require_object)(error)
        retryable = error.get('retryable')
        if not isinstance(retryable, bool):
            raise _facade_attr('_ProtocolError', _ProtocolError)('dependency job error is malformed')
        error = {'code': _facade_attr('_require_text', _require_text)(error, 'code', max_chars=64), 'retryable': retryable}
    outcome_unknown = payload.get('outcome_unknown', False)
    if not isinstance(outcome_unknown, bool):
        raise _facade_attr('_ProtocolError', _ProtocolError)('dependency job outcome_unknown is malformed')
    if outcome_unknown and error is not None:
        error['retryable'] = False
    projected = {'job_id': _facade_attr('_require_text', _require_text)(payload, 'job_id', max_chars=64), 'operation': _facade_attr('_require_text', _require_text)(payload, 'operation', max_chars=32), 'status': _facade_attr('_job_status', _job_status)(payload), 'terminal_version': terminal_version, 'conversation_id': _facade_attr('_optional_text', _optional_text)(payload, 'conversation_id', max_chars=64), 'created_at': _facade_attr('_require_text', _require_text)(payload, 'created_at', max_chars=64), 'started_at': _facade_attr('_optional_text', _optional_text)(payload, 'started_at', max_chars=64), 'completed_at': _facade_attr('_optional_text', _optional_text)(payload, 'completed_at', max_chars=64), 'result': result, 'error': error, 'outcome_unknown': outcome_unknown}
    if 'latest_reply' in payload:
        latest_reply = payload['latest_reply']
        reply_truncated = payload.get('latest_reply_truncated', payload.get('reply_truncated', False))
        if not isinstance(latest_reply, str) or len(latest_reply) > 32768:
            raise _facade_attr('_ProtocolError', _ProtocolError)('dependency job latest_reply is malformed')
        if not isinstance(reply_truncated, bool):
            raise _facade_attr('_ProtocolError', _ProtocolError)('dependency job reply_truncated is malformed')
        projected['latest_reply'] = latest_reply
        projected['reply_truncated'] = reply_truncated
        projected['latest_reply_truncated'] = reply_truncated
    if 'phase' in payload:
        projected['phase'] = _facade_attr('_optional_text', _optional_text)(payload, 'phase', max_chars=32)
    if 'elapsed_seconds' in payload:
        elapsed_seconds = _facade_attr('_optional_int', _optional_int)(payload, 'elapsed_seconds')
        if elapsed_seconds is not None and elapsed_seconds < 0:
            raise _facade_attr('_ProtocolError', _ProtocolError)('dependency job elapsed_seconds is malformed')
        projected['elapsed_seconds'] = elapsed_seconds
    if 'age_seconds' in payload:
        age_seconds = _facade_attr('_optional_int', _optional_int)(payload, 'age_seconds')
        if age_seconds is not None and age_seconds < 0:
            raise _facade_attr('_ProtocolError', _ProtocolError)('dependency job age_seconds is malformed')
        projected['age_seconds'] = age_seconds
    if 'harvest_attempts' in payload:
        harvest_attempts = _facade_attr('_optional_int', _optional_int)(payload, 'harvest_attempts')
        if harvest_attempts is not None and harvest_attempts < 0:
            raise _facade_attr('_ProtocolError', _ProtocolError)('dependency job harvest_attempts is malformed')
        projected['harvest_attempts'] = harvest_attempts
    if 'rate_limit_deferrals' in payload:
        deferrals = _facade_attr('_optional_int', _optional_int)(payload, 'rate_limit_deferrals')
        if deferrals is not None and deferrals < 0:
            raise _facade_attr('_ProtocolError', _ProtocolError)('dependency job rate_limit_deferrals is malformed')
        projected['rate_limit_deferrals'] = deferrals
    if 'next_harvest_at' in payload:
        projected['next_harvest_at'] = _facade_attr('_optional_text', _optional_text)(payload, 'next_harvest_at', max_chars=64)
    if 'worker_heartbeat_stale' in payload:
        stale = payload['worker_heartbeat_stale']
        if stale is not None and (not isinstance(stale, bool)):
            raise _facade_attr('_ProtocolError', _ProtocolError)('dependency job worker_heartbeat_stale is malformed')
        projected['worker_heartbeat_stale'] = stale
    if 'account_cooldown_remaining_seconds' in payload:
        cooldown_rem = payload['account_cooldown_remaining_seconds']
        if cooldown_rem is not None:
            if isinstance(cooldown_rem, bool) or not isinstance(cooldown_rem, (int, float)) or (not math.isfinite(cooldown_rem)) or (cooldown_rem < 0):
                raise _facade_attr('_ProtocolError', _ProtocolError)('dependency job account_cooldown_remaining_seconds is malformed')
            cooldown_rem = round(float(cooldown_rem), 1)
        projected['account_cooldown_remaining_seconds'] = cooldown_rem
    if 'stall_warning' in payload:
        stall_warning = payload['stall_warning']
        if not isinstance(stall_warning, bool):
            raise _facade_attr('_ProtocolError', _ProtocolError)('dependency job stall_warning is malformed')
        projected['stall_warning'] = stall_warning
    if 'stall_reason' in payload:
        projected['stall_reason'] = _facade_attr('_optional_text', _optional_text)(payload, 'stall_reason', max_chars=64)
    return projected

def _project_sessions(payload: Any) -> Dict[str, Any]:
    payload = _facade_attr('_require_object', _require_object)(payload)
    items = payload.get('items')
    if not isinstance(items, list):
        raise _facade_attr('_ProtocolError', _ProtocolError)('dependency session list has no items')
    projected = []
    for item in items:
        item = _facade_attr('_require_object', _require_object)(item)
        projected.append({'conversation_id': _facade_attr('_require_text', _require_text)(item, 'conversation_id', max_chars=64), 'account': _facade_attr('_optional_text', _optional_text)(item, 'account', max_chars=32), 'created_at': _facade_attr('_optional_text', _optional_text)(item, 'created_at', max_chars=64), 'last_message_at': _facade_attr('_optional_text', _optional_text)(item, 'last_message_at', max_chars=64), 'message_count': _facade_attr('_optional_int', _optional_int)(item, 'message_count')})
    return {'items': projected, 'next_cursor': _facade_attr('_optional_text', _optional_text)(payload, 'next_cursor', max_chars=_facade_attr('MAX_CURSOR_CHARS', MAX_CURSOR_CHARS))}

def _project_messages(payload: Any) -> Dict[str, Any]:
    payload = _facade_attr('_require_object', _require_object)(payload)
    messages = payload.get('messages')
    if not isinstance(messages, list):
        raise _facade_attr('_ProtocolError', _ProtocolError)('dependency message list has no messages')
    projected = []
    for message in messages:
        message = _facade_attr('_require_object', _require_object)(message)
        role = message.get('role')
        if role not in _facade_attr('MESSAGE_ROLES', MESSAGE_ROLES):
            raise _facade_attr('_ProtocolError', _ProtocolError)('dependency message role is invalid')
        content = message.get('content')
        if not isinstance(content, str):
            raise _facade_attr('_ProtocolError', _ProtocolError)('dependency message content is invalid')
        projected_message = {'message_id': _facade_attr('_require_text', _require_text)(message, 'message_id', max_chars=256), 'role': role, 'content': content, 'created_at': _facade_attr('_optional_text', _optional_text)(message, 'created_at', max_chars=64)}
        if 'content_truncated' in message:
            truncated = message['content_truncated']
            if not isinstance(truncated, bool):
                raise _facade_attr('_ProtocolError', _ProtocolError)('dependency message content_truncated is malformed')
            projected_message['content_truncated'] = truncated
        if 'next_content_offset' in message:
            next_offset = _facade_attr('_optional_int', _optional_int)(message, 'next_content_offset')
            if next_offset is None or next_offset <= 0:
                raise _facade_attr('_ProtocolError', _ProtocolError)('dependency message next_content_offset is malformed')
            projected_message['next_content_offset'] = next_offset
        if projected_message.get('content_truncated') and 'next_content_offset' not in projected_message:
            raise _facade_attr('_ProtocolError', _ProtocolError)('truncated dependency message has no next_content_offset')
        if 'total_chars' in message:
            total_chars = _facade_attr('_optional_int', _optional_int)(message, 'total_chars')
            if total_chars is None or total_chars < 0:
                raise _facade_attr('_ProtocolError', _ProtocolError)('dependency message total_chars is malformed')
            projected_message['total_chars'] = total_chars
        if projected_message.get('content_truncated') and 'total_chars' not in projected_message:
            raise _facade_attr('_ProtocolError', _ProtocolError)('truncated dependency message has no total_chars')
        projected.append(projected_message)
    complete = payload.get('complete')
    if not isinstance(complete, bool):
        raise _facade_attr('_ProtocolError', _ProtocolError)('dependency did not report harvest completeness')
    result = {'conversation_id': _facade_attr('_require_text', _require_text)(payload, 'conversation_id', max_chars=64), 'messages': projected, 'next_after_message_id': _facade_attr('_optional_text', _optional_text)(payload, 'next_after_message_id', max_chars=256), 'complete': complete}
    if 'content_truncated' in payload:
        if not isinstance(payload['content_truncated'], bool):
            raise _facade_attr('_ProtocolError', _ProtocolError)('dependency content_truncated is malformed')
        result['content_truncated'] = payload['content_truncated']
    if 'total_chars' in payload:
        total_chars = _facade_attr('_optional_int', _optional_int)(payload, 'total_chars')
        if total_chars is None or total_chars < 0:
            raise _facade_attr('_ProtocolError', _ProtocolError)('dependency total_chars is malformed')
        result['total_chars'] = total_chars
    if 'content_message_id' in payload:
        result['content_message_id'] = _facade_attr('_require_text', _require_text)(payload, 'content_message_id', max_chars=256)
    if 'next_content_offset' in payload:
        next_offset = _facade_attr('_optional_int', _optional_int)(payload, 'next_content_offset')
        if next_offset is None or next_offset <= 0:
            raise _facade_attr('_ProtocolError', _ProtocolError)('dependency next_content_offset is malformed')
        result['next_content_offset'] = next_offset
    if 'next_content_offset' in result and ('content_message_id' not in result or 'total_chars' not in result):
        raise _facade_attr('_ProtocolError', _ProtocolError)('content pagination metadata is incomplete')
    return result

def _detail(detail: str) -> Dict[str, Any]:
    """Owner-frozen ``error.details`` shape for a real exception message."""
    return {'detail': detail} if detail else {}

def _exception_code(exc: BaseException) -> Tuple[str, Dict[str, Any]]:
    if isinstance(exc, _facade_attr('_ProtocolError', _ProtocolError)):
        return ('INTERNAL', {})
    if isinstance(exc, _facade_attr('_ArgumentError', _ArgumentError)):
        return ('INVALID_ARGUMENT', _facade_attr('_argument_details', _argument_details)(exc))
    if isinstance(exc, SessionOpsError):
        code = getattr(exc, 'code', None)
        detail = _facade_attr('_detail', _detail)(_facade_attr('_redact', _redact)(str(exc)))
        if code in _facade_attr('_ERROR_MESSAGES', _ERROR_MESSAGES):
            return (code, detail)
        return ('INTERNAL', detail)
    if isinstance(exc, AuthenticationError):
        if getattr(exc, 'category', '') == 'dependency_unavailable':
            return ('DEPENDENCY_UNAVAILABLE', {})
        return ('UNAUTHENTICATED', {})
    if isinstance(exc, ScopeError):
        return ('PERMISSION_DENIED', {'required_scopes': list(exc.required)})
    if isinstance(exc, NotAuthorized):
        return ('NOT_FOUND', {})
    if isinstance(exc, (QuarantineNotCleared, UnconfirmedSession)):
        return ('QUARANTINED_SESSION', {})
    if isinstance(exc, InvalidGitHubIssueRef):
        return ('INVALID_ARGUMENT', {})
    if isinstance(exc, InvalidWorkItemKind):
        return ('INVALID_ARGUMENT', {})
    if isinstance(exc, DuplicateGitHubIssueRef):
        return ('CONFLICT', {'reason': 'github_issue_already_linked', 'detail': _facade_attr('_detail', _detail)(_facade_attr('_redact', _redact)(str(exc)))})
    if isinstance(exc, (InvalidTransition, SessionAlreadyLinked)):
        return ('CONFLICT', _facade_attr('_detail', _detail)(_facade_attr('_redact', _redact)(str(exc))))
    if isinstance(exc, PrincipalDirectoryUnavailable):
        return ('DEPENDENCY_UNAVAILABLE', {})
    if isinstance(exc, (InvalidIdentifier, InvalidPrincipal, ValueError, TypeError)):
        return ('INVALID_ARGUMENT', {})
    if isinstance(exc, _facade_attr('_IndeterminateOperation', _IndeterminateOperation)):
        return ('INDETERMINATE', {'outcome': 'indeterminate', 'retry_with_same_idempotency_key': True})
    if isinstance(exc, _facade_attr('_ResourceExhausted', _ResourceExhausted)):
        return ('RESOURCE_EXHAUSTED', _facade_attr('_detail', _detail)(_facade_attr('_redact', _redact)(str(exc))))
    if isinstance(exc, _facade_attr('_DeadlineExceeded', _DeadlineExceeded)):
        return ('TIMEOUT', {})
    if isinstance(exc, sqlite3.OperationalError):
        message = str(exc).lower()
        if 'locked' in message or 'busy' in message:
            return ('RESOURCE_EXHAUSTED', {})
        return ('INTERNAL', {})
    adapter_code = getattr(exc, 'code', None)
    if adapter_code == 'ADAPTER_TIMEOUT':
        return ('TIMEOUT', {})
    if adapter_code in ('ADAPTER_UNAVAILABLE', 'ADAPTER_CRASHED'):
        return ('DEPENDENCY_UNAVAILABLE', {})
    if adapter_code == 'SCOPE_VIOLATION':
        return ('INTERNAL', {})
    if isinstance(exc, TimeoutError):
        return ('TIMEOUT', {})
    if isinstance(exc, AuthorityError):
        message = str(exc).lower()
        if 'indeterminate' in message:
            return ('INDETERMINATE', {'outcome': 'indeterminate', 'reconciliation_required': True})
        if 'changed' in message or 'conflict' in message:
            return ('CONFLICT', {})
        if 'operation receipt' in message:
            return ('INTERNAL', {})
        return ('INVALID_ARGUMENT', {})
    return ('INTERNAL', {})

def _read_bool_env(name: str, default: bool=False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    value = raw.strip().lower()
    if value in ('1', 'true', 'yes', 'on'):
        return True
    if value in ('0', 'false', 'no', 'off', ''):
        return False
    raise ValueError('%s must be a boolean' % name)
