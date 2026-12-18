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
        return await _handle_call_tool(service, types, ctx, params)
    server = Server(_facade_attr('MCP_SERVER_NAME', MCP_SERVER_NAME), version=_facade_attr('MCP_SERVER_VERSION', MCP_SERVER_VERSION), instructions=_facade_attr('build_mcp_server_instructions', build_mcp_server_instructions)(available_tools=service.list_tool_names()), on_list_tools=on_list_tools, on_call_tool=on_call_tool)
    if events_store is not None:
        from src.session_ops.mcp_events import build_event_request_models
        EventsListParams, EventsSubscribeParams, EventsUnsubscribeParams = build_event_request_models()

        def _event_auth(ctx: Any) -> Any:
            return _extract_request_auth(ctx)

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
            return await _handle_events_subscribe(service, events_store, _require_event_auth(ctx, EVENTS_WRITE_SCOPE), params)

        async def on_events_unsubscribe(ctx: Any, params: Any) -> Any:
            auth = _require_event_auth(ctx, EVENTS_WRITE_SCOPE)
            return await asyncio.to_thread(events_store.unsubscribe, auth, params.model_dump(by_alias=True, exclude_unset=True))
        server.add_request_handler('events/list', EventsListParams, on_events_list)
        server.add_request_handler('events/subscribe', EventsSubscribeParams, on_events_subscribe)
        server.add_request_handler('events/unsubscribe', EventsUnsubscribeParams, on_events_unsubscribe)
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
            await _bearer_auth_call(self.inner, self._respond, _auth_log_event, token_provider, endpoint_path, resource_metadata_url, challenge_scope, bool(stateless_http), scope, receive, send)
    return _BearerAuthASGIMiddleware(app)


def _extract_request_auth(ctx: Any) -> Any:
    request = getattr(ctx, 'request', None)
    if request is None:
        return None
    state = request.scope.get('state', {})
    return state.get('session_ops_auth') if isinstance(state, dict) else None


async def _handle_call_tool(service: MCPToolService, types: Any, ctx: Any, params: Any) -> Any:
    req_id = str(ctx.request_id if ctx.request_id is not None else uuid.uuid4())
    auth = _extract_request_auth(ctx)
    if not isinstance(auth, AuthContext):
        env = _facade_attr('_error', _error)('UNAUTHENTICATED', req_id)
    else:
        env = await _dispatch_tool_call(service, params, auth, getattr(ctx, 'request', None), req_id)
    if env['ok']:
        text = json.dumps(env, ensure_ascii=False, separators=(',', ':'))
    else:
        err = env['error']
        msg = err['message']
        detail = err.get('details', {}).get('detail') if isinstance(err.get('details'), dict) else None
        text = f'{msg}: {detail}' if isinstance(detail, str) and detail and detail not in msg else msg
    return types.CallToolResult(content=[types.TextContent(type='text', text=text)], structured_content=env, is_error=not env['ok'])


async def _dispatch_tool_call(service: MCPToolService, params: Any, auth: AuthContext, request: Any, req_id: str) -> Any:
    args = params.arguments if params.arguments is not None else {}
    loop = asyncio.get_running_loop()
    sid = _facade_attr('_mcp_session_id', _mcp_session_id)(request)
    if params.name == 'chatgpt.session.read':
        timeout = _facade_attr('CHATGPT_READ_REQUEST_DEADLINE_SECONDS', CHATGPT_READ_REQUEST_DEADLINE_SECONDS)
    elif params.name == 'chatgpt.job.wait':
        timeout = _facade_attr('CHATGPT_JOB_WAIT_REQUEST_DEADLINE_SECONDS', CHATGPT_JOB_WAIT_REQUEST_DEADLINE_SECONDS)
    else:
        timeout = _facade_attr('REQUEST_DEADLINE_SECONDS', REQUEST_DEADLINE_SECONDS)
    deadline = time.monotonic() + timeout
    dispatch = lambda: service.dispatch(params.name, args, auth, request_id=req_id, request_session_id=sid, request_deadline=deadline)
    is_read = params.name == 'chatgpt.session.read'
    is_job_wait = params.name == 'chatgpt.job.wait'
    read_key: Any = None
    try:
        if is_read:
            read_key = _facade_attr('_chatgpt_read_key', _chatgpt_read_key)(params.name, auth, args, req_id)
            return await _facade_attr('_run_chatgpt_read', _run_chatgpt_read)(dispatch, timeout=max(0.0, deadline - time.monotonic()), key=read_key)
        if is_job_wait:
            return await _facade_attr('_run_chatgpt_job_wait', _run_chatgpt_job_wait)(dispatch, timeout=max(0.0, deadline - time.monotonic()))
        fast_tool_executor = _facade_attr('_FAST_TOOL_EXECUTOR', _FAST_TOOL_EXECUTOR)
        return await asyncio.wait_for(loop.run_in_executor(fast_tool_executor, dispatch), timeout=max(0.0, deadline - time.monotonic()))
    except asyncio.CancelledError:
        if is_read:
            ih, rh, rsh = _facade_attr('_chatgpt_read_log_hashes', _chatgpt_read_log_hashes)(auth, req_id, read_key)
            _facade_attr('logger', logger).warning('chatgpt_read_waiter_cancelled tool=%s request_hash=%s principal_hash=%s resource_hash=%s worker_remains_tracked=true', params.name, rh, ih, rsh)
        elif is_job_wait:
            _facade_attr('logger', logger).warning('chatgpt_job_wait_waiter_cancelled tool=%s worker_remains_tracked=true', params.name)
        raise
    except _facade_attr('_ResourceExhausted', _ResourceExhausted) as exc:
        if is_read:
            _ih, rh, rsh = _facade_attr('_chatgpt_read_log_hashes', _chatgpt_read_log_hashes)(auth, req_id, read_key)
            _facade_attr('logger', logger).warning('chatgpt_read_admission_rejected tool=%s request_hash=%s resource_hash=%s reason=%s', params.name, rh, rsh, str(exc))
        elif is_job_wait:
            _facade_attr('logger', logger).warning('chatgpt_job_wait_admission_rejected tool=%s reason=%s', params.name, str(exc))
        return _facade_attr('_error', _error)('RESOURCE_EXHAUSTED', req_id, _facade_attr('_detail', _detail)(_facade_attr('_redact', _redact)(str(exc))))
    except asyncio.TimeoutError:
        if is_read:
            ih, rh, rsh = _facade_attr('_chatgpt_read_log_hashes', _chatgpt_read_log_hashes)(auth, req_id, read_key)
            _facade_attr('logger', logger).warning('chatgpt_read_waiter_timeout tool=%s request_hash=%s principal_hash=%s resource_hash=%s worker_remains_tracked=true', params.name, rh, ih, rsh)
        elif is_job_wait:
            _facade_attr('logger', logger).warning('chatgpt_job_wait_waiter_timeout tool=%s worker_remains_tracked=true', params.name)
        return _facade_attr('_error', _error)('TIMEOUT', req_id)


async def _handle_events_subscribe(service: MCPToolService, events_store: Any, auth: AuthContext, params: Any) -> Any:
    from src.session_ops.mcp_events import CallbackEndpointError
    from mcp.shared.exceptions import MCPError

    def create_subscription() -> Any:
        payload = params.model_dump(by_alias=True, exclude_unset=True)
        job_id = (payload.get('arguments') or {}).get('job_id')
        if job_id is not None:
            service.store.require_owner(auth.principal, job_id)
        return events_store.subscribe(auth, payload)
    try:
        return await asyncio.to_thread(create_subscription)
    except CallbackEndpointError as exc:
        raise MCPError(code=-32015, message='Callback endpoint verification failed', data={'reason': exc.reason}) from exc
    except (NotAuthorized, InvalidIdentifier) as exc:
        raise MCPError(code=-32602, message='Invalid event subscription', data={'reason': 'job_not_owned'}) from exc
    except ValueError as exc:
        raise MCPError(code=-32602, message='Invalid event subscription', data={'reason': 'invalid_subscription'}) from exc


async def advertise_events_capability(ctx: Any, call_next: Any) -> Any:
    result = await call_next(ctx)
    if ctx.method in ('initialize', 'server/discover') and isinstance(result, dict):
        capabilities = result.get('capabilities')
        if isinstance(capabilities, dict):
            result['capabilities'] = {**capabilities, 'events': {}}
    return result


async def _respond_auth_err(respond: Any, log_ev: Any, send: Any, status: int, code: str, reason: str, meta: Tuple[str, str, bool]) -> None:
    log_ev('error', reason, *meta)
    await respond(send, status, _facade_attr('_json_bytes', _json_bytes)(_facade_attr('_error', _error)(code, str(uuid.uuid4()))))


async def _respond_auth_401(respond: Any, log_ev: Any, send: Any, challenge: str, reason: str, meta: Tuple[str, str, bool], invalid: bool = True) -> None:
    log_ev('warning', reason, *meta)
    val = challenge + ', error="invalid_token"' if invalid else challenge
    await respond(send, 401, b'', ((b'www-authenticate', val.encode('latin-1')),))


async def _verify_bearer_token(respond: Any, log_ev: Any, provider: JWTVerifier, token: str, send: Any, challenge: str, meta: Tuple[str, str, bool]) -> Optional[AuthContext]:
    if not _facade_attr('_AUTH_VERIFY_SLOTS', _AUTH_VERIFY_SLOTS).acquire(blocking=False):
        await _respond_auth_err(respond, log_ev, send, 503, 'DEPENDENCY_UNAVAILABLE', 'slots_exhausted', meta)
        return None
    try:
        job = _facade_attr('_AUTH_EXECUTOR', _AUTH_EXECUTOR).submit(provider.verify, token)
        job.add_done_callback(lambda _j: _facade_attr('_AUTH_VERIFY_SLOTS', _AUTH_VERIFY_SLOTS).release())
        fut = asyncio.wrap_future(job, loop=asyncio.get_running_loop())
    except Exception:
        _facade_attr('_AUTH_VERIFY_SLOTS', _AUTH_VERIFY_SLOTS).release()
        await _respond_auth_err(respond, log_ev, send, 500, 'INTERNAL', 'internal', meta)
        return None
    try:
        auth = await asyncio.wait_for(fut, timeout=_facade_attr('AUTH_VERIFY_DEADLINE_SECONDS', AUTH_VERIFY_DEADLINE_SECONDS))
    except asyncio.TimeoutError:
        await _respond_auth_err(respond, log_ev, send, 503, 'DEPENDENCY_UNAVAILABLE', 'verify_timeout', meta)
        return None
    except AuthenticationError as exc:
        if getattr(exc, 'category', '') == 'dependency_unavailable':
            await _respond_auth_err(respond, log_ev, send, 503, 'DEPENDENCY_UNAVAILABLE', 'dependency_unavailable', meta)
            return None
        await _respond_auth_401(respond, log_ev, send, challenge, getattr(exc, 'category', 'invalid_token'), meta)
        return None
    except Exception:
        await _respond_auth_err(respond, log_ev, send, 500, 'INTERNAL', 'internal', meta)
        return None
    if not isinstance(auth, AuthContext):
        await _respond_auth_401(respond, log_ev, send, challenge, 'invalid_auth_context', meta)
        return None
    return auth


async def _bearer_auth_call(inner: Any, respond: Any, log_ev: Any, provider: JWTVerifier, ep: str, meta_url: str, scope_str: str, stateless: bool, scope: Any, receive: Any, send: Any) -> None:
    path = scope.get('path', '')
    if scope.get('type') != 'http' or not (path == ep or path.startswith(ep.rstrip('/') + '/')):
        await inner(scope, receive, send)
        return
    raw_m = str(scope.get('method', ''))
    if stateless and raw_m.upper() in {'GET', 'DELETE'} and path == ep:
        await respond(send, 405, b'', ((b'allow', b'POST'),))
        return
    headers = {k.decode('latin-1').lower(): v.decode('latin-1') for k, v in scope.get('headers', ())}
    meta = (raw_m.upper() if re.fullmatch('[A-Za-z]{1,16}', raw_m) else 'OTHER', ep if path == ep else ep + '/<subpath>', bool(headers.get('mcp-session-id')))
    authz = headers.get('authorization')
    challenge = f'Bearer realm="session-ops", resource_metadata="{meta_url}", scope="{scope_str}"'
    if authz is None:
        await _respond_auth_401(respond, log_ev, send, challenge, 'missing_authorization', meta, False)
        return
    parts = authz.split(None, 1)
    token = parts[1].strip() if len(parts) == 2 else ''
    if len(parts) != 2 or parts[0].lower() != 'bearer' or not token or any(ch.isspace() for ch in token):
        await _respond_auth_401(respond, log_ev, send, challenge, 'malformed_authorization', meta)
        return
    auth = await _verify_bearer_token(respond, log_ev, provider, token, send, challenge, meta)
    if auth is None:
        return
    scope.setdefault('state', {})['session_ops_auth'] = auth
    await inner(scope, receive, send)
