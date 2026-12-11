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
    _CHATGPT_JOB_WAIT_EXECUTOR,
    _CHATGPT_JOB_WAIT_SLOTS,
    _CHATGPT_JOB_WAIT_WORKERS,
    _DB_EXECUTOR,
    _DB_SLOTS,
    _DeadlineExceeded,
    _FAST_TOOL_EXECUTOR,
    _IndeterminateOperation,
    _ProtocolError,
    _ResourceExhausted,
    _bounded_chatgpt_read_workers,
    _bounded_chatgpt_job_wait_workers,
    _chatgpt_read_key,
    _chatgpt_read_log_hashes,
    _run_chatgpt_read,
    _run_chatgpt_job_wait,
    _submit_chatgpt_read,
    _submit_chatgpt_job_wait,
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

from src.session_ops.mcp_server_pkg.projections import (
    JOB_STATUSES,
    MESSAGE_ROLES,
    _detail,
    _exception_code,
    _job_status,
    _optional_int,
    _optional_text,
    _page_dict,
    _project_job,
    _project_job_submission,
    _project_messages,
    _project_sessions,
    _read_bool_env,
    _record_dict,
    _require_object,
    _require_text,
)

def _facade_attr(name, default):
    import sys
    facade = sys.modules.get('src.session_ops.mcp_server')
    if facade is None:
        return default
    return getattr(facade, name, default)

def build_mcp_server(service: MCPToolService, token_provider: JWTVerifier, *, events_store: Any=None, stateless_http: bool=False) -> Any:
    """Build and return the authenticated Streamable HTTP ASGI application."""
    if not isinstance(service, _facade_attr('MCPToolService', None)):
        raise TypeError('service must be MCPToolService')
    if not callable(getattr(token_provider, 'verify', None)):
        raise TypeError('token_provider must be a JWTVerifier instance')
    from mcp import types
    from mcp.server import Server
    from mcp.server.transport_security import TransportSecuritySettings
    resource = urlsplit(token_provider.audience)
    if resource.scheme != 'https' or not resource.netloc:
        raise ValueError('JWTVerifier audience must be an HTTPS resource URI')
    endpoint_path = resource.path or '/mcp'
    if not endpoint_path.startswith('/'):
        endpoint_path = '/' + endpoint_path
    metadata_path = '/.well-known/oauth-protected-resource' + endpoint_path
    resource_metadata_url = resource.scheme + '://' + resource.netloc + metadata_path
    resource_origin = resource.scheme + '://' + resource.netloc
    challenge_scope = MCP_BEARER_CHALLENGE_SCOPE

    async def on_list_tools(ctx: Any, params: Any) -> Any:
        tool_annotations_type = getattr(types, 'ToolAnnotations', None)
        tools = []
        for name in service.list_tool_names():
            tool_kwargs: dict[str, Any] = {'name': name, 'description': _facade_attr('TOOL_DESCRIPTIONS', TOOL_DESCRIPTIONS)[name], 'input_schema': _facade_attr('TOOL_SCHEMAS', TOOL_SCHEMAS)[name]}
            if tool_annotations_type is not None:
                if name in _facade_attr('READ_ONLY_TOOLS', READ_ONLY_TOOLS):
                    tool_kwargs['annotations'] = tool_annotations_type(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=name == 'chatgpt.session.read')
                else:
                    tool_kwargs['annotations'] = tool_annotations_type(readOnlyHint=False, destructiveHint=name in ('work_item.revoke', 'session.unlink', 'work_item.finish'), openWorldHint=name in ('chatgpt.session.create', 'chatgpt.session.send', 'work_item.submit'))
            tools.append(types.Tool(**tool_kwargs))
        return types.ListToolsResult(tools=tools)

    async def on_call_tool(ctx: Any, params: Any) -> Any:
        request_id = str(ctx.request_id if ctx.request_id is not None else uuid.uuid4())
        request = getattr(ctx, 'request', None)
        auth = None
        if request is not None:
            state = request.scope.get('state', {})
            if isinstance(state, dict):
                auth = state.get('session_ops_auth')
        if not isinstance(auth, AuthContext):
            envelope = _facade_attr('_error', _error)('UNAUTHENTICATED', request_id)
        else:
            arguments = params.arguments if params.arguments is not None else {}
            loop = asyncio.get_running_loop()
            request_session_id = _facade_attr('_mcp_session_id', _mcp_session_id)(request)
            if params.name == 'chatgpt.session.read':
                outer_timeout = _facade_attr('CHATGPT_READ_REQUEST_DEADLINE_SECONDS', CHATGPT_READ_REQUEST_DEADLINE_SECONDS)
            elif params.name == 'chatgpt.job.wait':
                outer_timeout = _facade_attr('CHATGPT_JOB_WAIT_REQUEST_DEADLINE_SECONDS', CHATGPT_JOB_WAIT_REQUEST_DEADLINE_SECONDS)
            else:
                outer_timeout = _facade_attr('REQUEST_DEADLINE_SECONDS', REQUEST_DEADLINE_SECONDS)
            request_deadline = time.monotonic() + outer_timeout
            dispatch = lambda: service.dispatch(params.name, arguments, auth, request_id=request_id, request_session_id=request_session_id, request_deadline=request_deadline)
            try:
                if params.name == 'chatgpt.session.read':
                    read_key = _facade_attr('_chatgpt_read_key', _chatgpt_read_key)(params.name, auth, arguments, request_id)
                    envelope = await _facade_attr('_run_chatgpt_read', _run_chatgpt_read)(dispatch, timeout=max(0.0, request_deadline - time.monotonic()), key=read_key)
                elif params.name == 'chatgpt.job.wait':
                    envelope = await _facade_attr('_run_chatgpt_job_wait', _run_chatgpt_job_wait)(dispatch, timeout=max(0.0, request_deadline - time.monotonic()))
                else:
                    fast_tool_executor = _facade_attr('_FAST_TOOL_EXECUTOR', _FAST_TOOL_EXECUTOR)
                    future = loop.run_in_executor(fast_tool_executor, dispatch)
                    envelope = await asyncio.wait_for(future, timeout=max(0.0, request_deadline - time.monotonic()))
            except asyncio.CancelledError:
                if params.name == 'chatgpt.session.read':
                    identity_hash, request_hash, resource_hash = _facade_attr('_chatgpt_read_log_hashes', _chatgpt_read_log_hashes)(auth, request_id, read_key)
                    _facade_attr('logger', logger).warning('chatgpt_read_waiter_cancelled tool=%s request_hash=%s principal_hash=%s resource_hash=%s worker_remains_tracked=true', params.name, request_hash, identity_hash, resource_hash)
                elif params.name == 'chatgpt.job.wait':
                    _facade_attr('logger', logger).warning('chatgpt_job_wait_waiter_cancelled tool=%s worker_remains_tracked=true', params.name)
                raise
            except _facade_attr('_ResourceExhausted', _ResourceExhausted) as exc:
                if params.name == 'chatgpt.session.read':
                    _identity_hash, request_hash, resource_hash = _facade_attr('_chatgpt_read_log_hashes', _chatgpt_read_log_hashes)(auth, request_id, read_key)
                    _facade_attr('logger', logger).warning('chatgpt_read_admission_rejected tool=%s request_hash=%s resource_hash=%s reason=%s', params.name, request_hash, resource_hash, str(exc))
                elif params.name == 'chatgpt.job.wait':
                    _facade_attr('logger', logger).warning('chatgpt_job_wait_admission_rejected tool=%s reason=%s', params.name, str(exc))
                envelope = _facade_attr('_error', _error)('RESOURCE_EXHAUSTED', request_id, _facade_attr('_detail', _detail)(_facade_attr('_redact', _redact)(str(exc))))
            except asyncio.TimeoutError:
                if params.name == 'chatgpt.session.read':
                    identity_hash, request_hash, resource_hash = _facade_attr('_chatgpt_read_log_hashes', _chatgpt_read_log_hashes)(auth, request_id, read_key)
                    _facade_attr('logger', logger).warning('chatgpt_read_waiter_timeout tool=%s request_hash=%s principal_hash=%s resource_hash=%s worker_remains_tracked=true', params.name, request_hash, identity_hash, resource_hash)
                elif params.name == 'chatgpt.job.wait':
                    _facade_attr('logger', logger).warning('chatgpt_job_wait_waiter_timeout tool=%s worker_remains_tracked=true', params.name)
                envelope = _facade_attr('_error', _error)('TIMEOUT', request_id)
        if envelope['ok']:
            text_content = json.dumps(envelope, ensure_ascii=False, separators=(',', ':'))
        else:
            err = envelope['error']
            msg = err['message']
            detail = err.get('details', {}).get('detail') if isinstance(err.get('details'), dict) else None
            text_content = f'{msg}: {detail}' if isinstance(detail, str) and detail and detail not in msg else msg
        return types.CallToolResult(content=[types.TextContent(type='text', text=text_content)], structured_content=envelope, is_error=not envelope['ok'])
    server = Server(_facade_attr('MCP_SERVER_NAME', MCP_SERVER_NAME), version=_facade_attr('MCP_SERVER_VERSION', MCP_SERVER_VERSION), instructions=_facade_attr('build_mcp_server_instructions', build_mcp_server_instructions)(available_tools=service.list_tool_names()), on_list_tools=on_list_tools, on_call_tool=on_call_tool)
    if events_store is not None:
        from src.session_ops.mcp_events import CallbackEndpointError, build_event_request_models
        EventsListParams, EventsSubscribeParams, EventsUnsubscribeParams = build_event_request_models()

        def _event_auth(ctx: Any) -> Any:
            request = getattr(ctx, 'request', None)
            if request is None:
                return None
            state = request.scope.get('state', {})
            return state.get('session_ops_auth') if isinstance(state, dict) else None

        def _require_event_auth(ctx: Any, required_scope: str) -> AuthContext:
            from mcp.shared.exceptions import MCPError
            auth = _event_auth(ctx)
            if not isinstance(auth, AuthContext):
                raise MCPError(code=-32001, message='Authentication required', data={'reason': 'unauthenticated'})
            try:
                auth.require(required_scope)
            except ScopeError as exc:
                raise MCPError(code=-32003, message='Insufficient OAuth scope', data={'reason': 'insufficient_scope', 'required_scope': required_scope}) from exc
            return auth

        async def on_events_list(ctx: Any, params: Any) -> Any:
            auth = _require_event_auth(ctx, EVENTS_READ_SCOPE)
            events_store._identity(auth)
            return {'events': events_store.event_catalog()}

        async def on_events_subscribe(ctx: Any, params: Any) -> Any:
            auth = _require_event_auth(ctx, EVENTS_WRITE_SCOPE)

            def create_subscription() -> Any:
                payload = params.model_dump(by_alias=True, exclude_unset=True)
                arguments = payload.get('arguments') or {}
                job_id = arguments.get('job_id')
                if job_id is not None:
                    service.store.require_owner(auth.principal, job_id)
                return events_store.subscribe(auth, payload)
            try:
                return await asyncio.to_thread(create_subscription)
            except CallbackEndpointError as exc:
                from mcp.shared.exceptions import MCPError
                raise MCPError(code=-32015, message='Callback endpoint verification failed', data={'reason': exc.reason}) from exc
            except (NotAuthorized, InvalidIdentifier) as exc:
                from mcp.shared.exceptions import MCPError
                raise MCPError(code=-32602, message='Invalid event subscription', data={'reason': 'job_not_owned'}) from exc
            except ValueError as exc:
                from mcp.shared.exceptions import MCPError
                raise MCPError(code=-32602, message='Invalid event subscription', data={'reason': 'invalid_subscription'}) from exc

        async def on_events_unsubscribe(ctx: Any, params: Any) -> Any:
            auth = _require_event_auth(ctx, EVENTS_WRITE_SCOPE)
            return await asyncio.to_thread(events_store.unsubscribe, auth, params.model_dump(by_alias=True, exclude_unset=True))
        server.add_request_handler('events/list', EventsListParams, on_events_list)
        server.add_request_handler('events/subscribe', EventsSubscribeParams, on_events_subscribe)
        server.add_request_handler('events/unsubscribe', EventsUnsubscribeParams, on_events_unsubscribe)

        async def advertise_events_capability(ctx: Any, call_next: Any) -> Any:
            result = await call_next(ctx)
            if ctx.method in ('initialize', 'server/discover') and isinstance(result, dict):
                capabilities = result.get('capabilities')
                if isinstance(capabilities, dict):
                    result['capabilities'] = {**capabilities, 'events': {}}
            return result
        server.middleware.append(advertise_events_capability)
    allowed_hosts = [resource.netloc, resource.netloc + ':*', '127.0.0.1:*', 'localhost:*', '[::1]:*']
    allowed_origins = [resource_origin, 'http://127.0.0.1:*', 'http://localhost:*', 'http://[::1]:*']
    transport_security = TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=allowed_hosts, allowed_origins=allowed_origins)
    app = server.streamable_http_app(streamable_http_path=endpoint_path, stateless_http=bool(stateless_http), max_request_body_size=_facade_attr('MAX_HTTP_BODY_BYTES', MAX_HTTP_BODY_BYTES), transport_security=transport_security)
    _auth_log_lock = threading.Lock()
    _auth_log_windows: Dict[str, Tuple[float, int]] = {}

    def _auth_log_event(level: str, reason: str, method: str, path: str, has_session_header: bool=False) -> None:
        now = _facade_attr('_AUTH_LOG_CLOCK', _AUTH_LOG_CLOCK)()
        key = level + ':' + reason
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
            log = _facade_attr('logger', logger).warning if level == 'warning' else _facade_attr('logger', logger).error
            log('mcp_auth_rejected method=%s endpoint_path=%s reason=%s has_session_header=%s suppressed=%s', method, path, reason, has_session_header, suppressed)

    class _BearerAuthASGIMiddleware:
        """Authenticate each HTTP exchange before MCP protocol dispatch."""

        def __init__(self, inner: Any) -> None:
            self.inner = inner

        @staticmethod
        async def _respond(send: Any, status: int, body: bytes, extra_headers: Sequence[Tuple[bytes, bytes]]=()) -> None:
            headers = [(b'content-type', b'application/json'), (b'content-length', str(len(body)).encode('ascii')), (b'cache-control', b'no-store')]
            headers.extend(extra_headers)
            await send({'type': 'http.response.start', 'status': status, 'headers': headers})
            await send({'type': 'http.response.body', 'body': body})

        async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
            path = scope.get('path', '')
            endpoint_prefix = endpoint_path.rstrip('/')
            is_endpoint_path = path == endpoint_path or path.startswith(endpoint_prefix + '/')
            if scope.get('type') != 'http' or not is_endpoint_path:
                await self.inner(scope, receive, send)
                return
            if stateless_http and str(scope.get('method', '')).upper() in {'GET', 'DELETE'} and (path == endpoint_path):
                await self._respond(send, 405, b'', ((b'allow', b'POST'),))
                return
            headers = {}
            for key, value in scope.get('headers', ()):
                headers[key.decode('latin-1').lower()] = value.decode('latin-1')
            raw_method = str(scope.get('method', ''))
            method = raw_method.upper() if re.fullmatch('[A-Za-z]{1,16}', raw_method) else 'OTHER'
            safe_path = endpoint_path if path == endpoint_path else endpoint_path + '/<subpath>'
            has_session_header = bool(headers.get('mcp-session-id'))
            authorization = headers.get('authorization')
            challenge = 'Bearer realm="session-ops", resource_metadata="' + resource_metadata_url + '", scope="' + challenge_scope + '"'
            if authorization is None:
                _auth_log_event('warning', 'missing_authorization', method, safe_path, has_session_header)
                await self._respond(send, 401, b'', ((b'www-authenticate', challenge.encode('latin-1')),))
                return
            parts = authorization.split(None, 1)
            if len(parts) != 2 or parts[0].lower() != 'bearer' or (not parts[1].strip()) or any((ch.isspace() for ch in parts[1].strip())):
                _auth_log_event('warning', 'malformed_authorization', method, safe_path, has_session_header)
                invalid_challenge = challenge + ', error="invalid_token"'
                await self._respond(send, 401, b'', ((b'www-authenticate', invalid_challenge.encode('latin-1')),))
                return
            token = parts[1].strip()
            loop = asyncio.get_running_loop()
            if not _facade_attr('_AUTH_VERIFY_SLOTS', _AUTH_VERIFY_SLOTS).acquire(blocking=False):
                _auth_log_event('error', 'slots_exhausted', method, safe_path, has_session_header)
                envelope = _facade_attr('_error', _error)('DEPENDENCY_UNAVAILABLE', str(uuid.uuid4()))
                await self._respond(send, 503, _facade_attr('_json_bytes', _json_bytes)(envelope))
                return
            try:
                verify_job = _facade_attr('_AUTH_EXECUTOR', _AUTH_EXECUTOR).submit(token_provider.verify, token)
                verify_job.add_done_callback(lambda _job: _facade_attr('_AUTH_VERIFY_SLOTS', _AUTH_VERIFY_SLOTS).release())
                verify_future = asyncio.wrap_future(verify_job, loop=loop)
            except Exception:
                _facade_attr('_AUTH_VERIFY_SLOTS', _AUTH_VERIFY_SLOTS).release()
                _auth_log_event('error', 'internal', method, safe_path, has_session_header)
                envelope = _facade_attr('_error', _error)('INTERNAL', str(uuid.uuid4()))
                await self._respond(send, 500, _facade_attr('_json_bytes', _json_bytes)(envelope))
                return
            try:
                auth = await asyncio.wait_for(verify_future, timeout=_facade_attr('AUTH_VERIFY_DEADLINE_SECONDS', AUTH_VERIFY_DEADLINE_SECONDS))
            except asyncio.TimeoutError:
                _auth_log_event('error', 'verify_timeout', method, safe_path, has_session_header)
                envelope = _facade_attr('_error', _error)('DEPENDENCY_UNAVAILABLE', str(uuid.uuid4()))
                await self._respond(send, 503, _facade_attr('_json_bytes', _json_bytes)(envelope))
                return
            except AuthenticationError as exc:
                if getattr(exc, 'category', '') == 'dependency_unavailable':
                    _auth_log_event('error', 'dependency_unavailable', method, safe_path, has_session_header)
                    envelope = _facade_attr('_error', _error)('DEPENDENCY_UNAVAILABLE', str(uuid.uuid4()))
                    await self._respond(send, 503, _facade_attr('_json_bytes', _json_bytes)(envelope))
                    return
                _auth_log_event('warning', getattr(exc, 'category', 'invalid_token'), method, safe_path, has_session_header)
                invalid_challenge = challenge + ', error="invalid_token"'
                await self._respond(send, 401, b'', ((b'www-authenticate', invalid_challenge.encode('latin-1')),))
                return
            except Exception:
                _auth_log_event('error', 'internal', method, safe_path, has_session_header)
                envelope = _facade_attr('_error', _error)('INTERNAL', str(uuid.uuid4()))
                await self._respond(send, 500, _facade_attr('_json_bytes', _json_bytes)(envelope))
                return
            if not isinstance(auth, AuthContext):
                _auth_log_event('warning', 'invalid_auth_context', method, safe_path, has_session_header)
                invalid_challenge = challenge + ', error="invalid_token"'
                await self._respond(send, 401, b'', ((b'www-authenticate', invalid_challenge.encode('latin-1')),))
                return
            state = scope.setdefault('state', {})
            state['session_ops_auth'] = auth
            await self.inner(scope, receive, send)
    return _BearerAuthASGIMiddleware(app)
