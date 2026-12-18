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

def _facade_attr(name, default):
    import sys
    facade = sys.modules.get('src.session_ops.mcp_server')
    if facade is None:
        return default
    return getattr(facade, name, default)

_KEY_NAME = '(?:[a-z0-9]{1,16}[-_]){0,4}(?:token|password|passwd|secret|api[-_]?key|apikey|hmac|signature|authorization|cookie|key)'
_SEPARATOR = '\\s*(?::+=?|=>|=)\\s*'
_KV_QUOTED = re.compile('(?i)([\\"\']?' + _KEY_NAME + '[\\"\']?' + _SEPARATOR + ')([\\"\'])(?:(?!\\2).){0,2048}\\2')
_KV_BARE = re.compile('(?i)\\b(' + _KEY_NAME + ')' + _SEPARATOR + '(?!bearer\\b|basic\\b|digest\\b)[^\\s,;&\\"\'}\\]\\[]+')
_JWT = re.compile('(?<![A-Za-z0-9_-])[A-Za-z0-9_-]{8,1024}\\.[A-Za-z0-9_-]{8,1024}\\.[A-Za-z0-9_-]{1,1024}')
JWT_MIN_TOTAL_CHARS = 64

def _mask_jwt(match: 're.Match[str]') -> str:
    value = match.group(0)
    if len(value) >= _facade_attr('JWT_MIN_TOTAL_CHARS', JWT_MIN_TOTAL_CHARS) or value.startswith('eyJ'):
        return '[redacted]'
    return value
_ENTROPY = re.compile('[A-Za-z0-9+/=_~-]{32,}')
_ENTROPY_CLASSES = (re.compile('[A-Z]'), re.compile('[a-z]'), re.compile('[0-9]'))
_HAS_BASE64_SYMBOL = re.compile('[+/=~]')
_HAS_UPPER = re.compile('[A-Z]')
_HAS_DIGIT = re.compile('[0-9]')

def _mask_entropy(match: 're.Match[str]') -> str:
    """Mask a long opaque token, keeping long identifiers readable."""
    value = match.group(0)
    classes = sum((1 for pattern in _facade_attr('_ENTROPY_CLASSES', _ENTROPY_CLASSES) if pattern.search(value)))
    if classes < 2:
        return value
    if _facade_attr('_HAS_BASE64_SYMBOL', _HAS_BASE64_SYMBOL).search(value):
        return '[redacted]'
    if _facade_attr('_HAS_UPPER', _HAS_UPPER).search(value) and _facade_attr('_HAS_DIGIT', _HAS_DIGIT).search(value):
        return '[redacted]'
    return value
_REDACTIONS = ((re.compile('(?i)((?:[a-z][a-z0-9+.\\-]{0,15}:)?//)([^/@\\s]*)@'), '\\1[redacted]@'), (re.compile('(?i)\\b(https?://[^\\s?#]+)\\?[^\\s#\\"\']*'), '\\1?[redacted]'), (re.compile('(?i)\\b(bearer|basic|digest)\\s+[^\\s,;\\"\']+'), '\\1 [redacted]'), (_JWT, _mask_jwt), (_KV_QUOTED, lambda match: match.group(1) + match.group(2) + '[redacted]' + match.group(2)), (_KV_BARE, '\\1=[redacted]'), (_ENTROPY, _mask_entropy))
MAX_DETAIL_CHARS = 512
MAX_ARGUMENT_ERRORS = 10
MAX_REDACT_INPUT_CHARS = 8192

def _redact(text: str) -> str:
    """Strip credentials, URL query strings and excess length from text."""
    if not isinstance(text, str) or not text:
        return ''
    text = text[:_facade_attr('MAX_REDACT_INPUT_CHARS', MAX_REDACT_INPUT_CHARS)]
    for pattern, replacement in _facade_attr('_REDACTIONS', _REDACTIONS):
        text = pattern.sub(replacement, text)
    return text[:_facade_attr('MAX_DETAIL_CHARS', MAX_DETAIL_CHARS)]

def _json_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), sort_keys=True).encode('utf-8')

def _success(data: Any, request_id: str) -> Dict[str, Any]:
    return {'ok': True, 'data': data, 'meta': {'request_id': request_id, 'contract_version': '0.1'}}

def _error(code: str, request_id: str, details: Optional[Dict[str, Any]]=None) -> Dict[str, Any]:
    if code not in _facade_attr('_ERROR_MESSAGES', _ERROR_MESSAGES):
        code = 'INTERNAL'
    return {'ok': False, 'error': {'code': code, 'message': _facade_attr('_ERROR_MESSAGES', _ERROR_MESSAGES)[code], 'retryable': _facade_attr('_RETRYABLE', _RETRYABLE)[code], 'details': details or {}}, 'meta': {'request_id': request_id, 'contract_version': '0.1'}}

class _ArgumentError(ValueError):
    """A schema rejection that names the fields, never the supplied values."""

    def __init__(self, errors: Sequence[Mapping[str, str]]) -> None:
        self.errors = [dict(error) for error in list(errors)[:_facade_attr('MAX_ARGUMENT_ERRORS', MAX_ARGUMENT_ERRORS)]]
        super().__init__('; '.join(('%s: %s' % (error['field'], error['reason']) for error in self.errors)))

def _field_path(prefix: str, name: str) -> str:
    """Dotted path for nested arguments; flat schemas pass an empty prefix."""
    return name if not prefix else prefix + '.' + name

def _check_value(path: str, value: Any, rule: Mapping[str, Any], errors: list) -> None:
    """Record every constraint ``value`` breaks, without quoting ``value``."""
    expected = rule.get('type')
    if expected == 'string':
        if not isinstance(value, str):
            errors.append({'field': path, 'reason': 'type mismatch: expected string'})
            return
        minimum = rule.get('minLength', 0)
        if len(value) < minimum:
            errors.append({'field': path, 'reason': 'too short: minLength %d' % minimum})
        maximum = rule.get('maxLength')
        if maximum is not None and len(value) > maximum:
            errors.append({'field': path, 'reason': 'too long: maxLength %d' % maximum})
        if 'enum' in rule and value not in rule['enum']:
            errors.append({'field': path, 'reason': 'not in enum'})
        if 'pattern' in rule and re.fullmatch(rule['pattern'], value) is None:
            errors.append({'field': path, 'reason': 'does not match pattern %s' % rule['pattern']})
    elif expected == 'integer':
        if isinstance(value, bool) or not isinstance(value, int):
            errors.append({'field': path, 'reason': 'type mismatch: expected integer'})
            return
        if 'minimum' in rule and value < rule['minimum']:
            errors.append({'field': path, 'reason': 'below minimum %d' % rule['minimum']})
        if 'maximum' in rule and value > rule['maximum']:
            errors.append({'field': path, 'reason': 'above maximum %d' % rule['maximum']})
    elif expected == 'boolean':
        if not isinstance(value, bool):
            errors.append({'field': path, 'reason': 'type mismatch: expected boolean'})

def _argument_details(exc: _ArgumentError) -> Dict[str, Any]:
    """Owner shape: ``detail`` (first error) plus the full ``errors`` list."""
    errors = [{'field': _facade_attr('_redact', _redact)(error['field']), 'reason': _facade_attr('_redact', _redact)(error['reason'])} for error in exc.errors]
    if not errors:
        return {}
    return {'detail': '%s: %s' % (errors[0]['field'], errors[0]['reason']), 'errors': errors}

def _request_scoped_idempotency_key(name: str, principal: Any, request_id: str, session_id: Optional[str]=None) -> str:
    """Derive a deterministic UUID-shaped opaque key for an exact RPC replay.

    The first 16 bytes of SHA-256 over the request tuple are formatted with
    UUIDv4 version/variant bits for compatibility; the key is deterministic,
    not a randomly generated standards UUIDv4. Explicit caller keys remain
    preferred. Legacy connectors that omit the key
    still get transport-level deduplication: the same principal, MCP session,
    tool and JSON-RPC request id produce the same Sender idempotency key. A new
    JSON-RPC request id is a new user intent.
    """
    material = '\x00'.join((str(principal.tenant_id), str(principal.principal_id), str(session_id or ''), str(name), str(request_id))).encode('utf-8')
    digest = hashlib.sha256(material).digest()[:16]
    return str(uuid.UUID(bytes=digest, version=4))

def _mcp_session_id(request: Any) -> Optional[str]:
    """Return the Streamable HTTP session id, if this request has one."""
    scope = getattr(request, 'scope', None)
    if not isinstance(scope, Mapping):
        return None
    for header_name, header_value in scope.get('headers', ()):
        if isinstance(header_name, str):
            normalized_name = header_name.lower()
        else:
            normalized_name = bytes(header_name).lower().decode('ascii', 'ignore')
        if normalized_name == 'mcp-session-id':
            if isinstance(header_value, str):
                return header_value
            return bytes(header_value).decode('utf-8', 'replace')
    return None

def _validate_string_arg(value: Any, rule: Mapping[str, Any]) -> None:
    if not isinstance(value, str):
        raise ValueError('string argument required')
    if len(value) < rule.get('minLength', 0):
        raise ValueError('string argument too short')
    if len(value) > rule.get('maxLength', 2 ** 31):
        raise ValueError('string argument too long')
    if 'enum' in rule and value not in rule['enum']:
        raise ValueError('string argument is not an allowed value')
    if 'pattern' in rule and re.fullmatch(rule['pattern'], value) is None:
        raise ValueError('string argument has invalid format')

def _validate_integer_arg(value: Any, rule: Mapping[str, Any]) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError('integer argument required')
    if value < rule.get('minimum', value):
        raise ValueError('integer argument below minimum')
    if value > rule.get('maximum', value):
        raise ValueError('integer argument above maximum')

def _validate_number_arg(value: Any, rule: Mapping[str, Any]) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError('number argument required')
    if not math.isfinite(value):
        raise ValueError('number argument must be finite')
    if value < rule.get('minimum', value):
        raise ValueError('number argument below minimum')
    if value > rule.get('maximum', value):
        raise ValueError('number argument above maximum')

def _validate_boolean_arg(value: Any, _rule: Mapping[str, Any]) -> None:
    if not isinstance(value, bool):
        raise ValueError('boolean argument required')

def _validate_array_arg(value: Any, rule: Mapping[str, Any]) -> None:
    if not isinstance(value, list):
        raise ValueError('array argument required')
    if len(value) < rule.get('minItems', 0):
        raise ValueError('array argument has too few items')
    if len(value) > rule.get('maxItems', 2 ** 31):
        raise ValueError('array argument has too many items')
    for item in value:
        if not isinstance(item, str):
            raise ValueError('array item must be a string')
    if rule.get('uniqueItems') and len(value) != len(set(value)):
        raise ValueError('array argument contains duplicate items')
    pattern = rule.get('items', {}).get('pattern')
    if pattern is None:
        return
    for item in value:
        if re.fullmatch(pattern, item) is None:
            raise ValueError('array item has invalid format')

_ARG_TYPE_VALIDATORS: Dict[str, Any] = {
    'string': _validate_string_arg,
    'integer': _validate_integer_arg,
    'number': _validate_number_arg,
    'boolean': _validate_boolean_arg,
    'array': _validate_array_arg,
}

def _post_validate_session_list(supplied: Dict[str, Any]) -> None:
    if 'include_unlinked' not in supplied:
        supplied['include_unlinked'] = False

def _post_validate_session_context(supplied: Dict[str, Any]) -> None:
    if 'limit' not in supplied:
        supplied['limit'] = _facade_attr('MAX_CONTEXT_ENTRIES', MAX_CONTEXT_ENTRIES)
    if not supplied['query'].strip():
        raise ValueError('query must not be blank')

def _post_validate_activity_list(supplied: Dict[str, Any]) -> None:
    supplied.setdefault('recent_window_days', 7)
    supplied.setdefault('work_items_limit', 20)
    supplied.setdefault('conversations_limit', 20)
    supplied.setdefault('jobs_per_conversation', 3)
    supplied.setdefault('include_terminal_work_items', False)

def _post_validate_chatgpt_session_read(supplied: Dict[str, Any]) -> None:
    if 'limit' not in supplied:
        supplied['limit'] = 20
    supplied.setdefault('content_offset', 0)
    if supplied['content_offset'] > 0 and supplied['limit'] != 1:
        raise ValueError('content_offset > 0 requires limit=1')
    if supplied['content_offset'] > 0 and (not supplied.get('message_id')):
        raise ValueError('content_offset > 0 requires message_id')

def _post_validate_chatgpt_job_wait(supplied: Dict[str, Any]) -> None:
    supplied.setdefault('timeout_seconds', 180)
    supplied.setdefault('wait_mode', 'all')
    supplied.setdefault('include_reply', True)

def _post_validate_work_item_create(supplied: Dict[str, Any]) -> None:
    supplied.setdefault('kind', 'development')
    issue_fields = ('repository_full_name', 'issue_number', 'issue_url')
    present = [field in supplied for field in issue_fields]
    if any(present) and (not all(present)):
        raise ValueError('issue reference fields must be supplied together')
    if supplied['kind'] == 'development' and (not all(present)):
        raise ValueError('development WorkItems require a complete GitHub issue reference')

def _post_validate_work_item_update(supplied: Dict[str, Any]) -> None:
    if not any((field in supplied for field in ('status', 'title', 'summary'))):
        raise ValueError('at least one of status, title, or summary is required')

def _post_validate_work_item_spec_create(supplied: Dict[str, Any]) -> None:
    supplied.setdefault('dependency_work_item_ids', [])
    supplied.setdefault('schema_version', 1)

_TOOL_POST_VALIDATORS: Dict[str, Any] = {
    'session.list': _post_validate_session_list,
    'session.context': _post_validate_session_context,
    'work_item.activity.list': _post_validate_activity_list,
    'chatgpt.session.read': _post_validate_chatgpt_session_read,
    'chatgpt.job.wait': _post_validate_chatgpt_job_wait,
    'work_item.create': _post_validate_work_item_create,
    'work_item.update': _post_validate_work_item_update,
    'work_item.spec.create': _post_validate_work_item_spec_create,
}

def _validate_arguments(name: str, arguments: Any) -> Dict[str, Any]:
    tool_schemas = _facade_attr('TOOL_SCHEMAS', TOOL_SCHEMAS)
    if name not in tool_schemas:
        raise ValueError('unknown tool')
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, Mapping):
        raise ValueError('arguments must be an object')
    schema = tool_schemas[name]
    properties = schema['properties']
    supplied = dict(arguments)
    if name == 'chatgpt.job.wait' and ('job_id' in supplied) == ('job_ids' in supplied):
        raise ValueError('exactly one of job_id or job_ids must be provided')
    if any((key not in properties for key in supplied)):
        raise ValueError('unknown argument')
    for key in schema.get('required', ()):
        if key not in supplied:
            raise ValueError('required argument missing')
    for key, value in supplied.items():
        rule = properties[key]
        validator = _ARG_TYPE_VALIDATORS.get(rule.get('type'))
        if validator is not None:
            validator(value, rule)
    if 'page_size' in properties and 'page_size' not in supplied:
        supplied['page_size'] = _facade_attr('DEFAULT_PAGE_SIZE', DEFAULT_PAGE_SIZE)
    if 'account' in properties and 'account' not in supplied:
        supplied['account'] = 'auto'
    post_validator = _TOOL_POST_VALIDATORS.get(name)
    if post_validator is not None:
        post_validator(supplied)
    return supplied
