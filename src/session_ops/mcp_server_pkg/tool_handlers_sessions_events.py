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

_UNSET = object()
MAX_EXPLICIT_PROMPT_CHARS = 32768
_VALID_PROVIDERS = ('auto', 'chatgpt', 'gemini')
_VALID_ROUTING_POLICIES = ('chatgpt_only', 'gemini_only', 'gemini_first')

def _is_gemini_routing_wired(session_store: Any) -> bool:
    if getattr(session_store, '_gemini_router', None) is not None:
        return True
    gemini_cfg = getattr(session_store, '_gemini_config', None)
    return gemini_cfg is not None and bool(getattr(gemini_cfg, 'enabled', False))

def _resolve_default_routing_policy(session_store: Any) -> str:
    gemini_cfg = getattr(session_store, '_gemini_config', None)
    default_policy = getattr(gemini_cfg, 'default_routing_policy', None) if gemini_cfg is not None else None
    if default_policy is None:
        default_policy = getattr(session_store, 'default_routing_policy', None)
    if default_policy is None:
        default_policy = (os.environ.get('SO_MCP_DEFAULT_ROUTING_POLICY') or '').strip() or 'chatgpt_only'
    if not isinstance(default_policy, str) or default_policy not in _VALID_ROUTING_POLICIES:
        raise SessionOpsError('INVALID_ARGUMENT', f'invalid default_routing_policy: {default_policy!r}')
    return default_policy

def _guard_gemini_routing_args(session_store: Any, args: Mapping[str, Any]) -> None:
    provider = args.get('provider')
    routing_policy = args.get('routing_policy')
    if provider is not None and (not isinstance(provider, str) or provider not in _VALID_PROVIDERS):
        raise SessionOpsError('INVALID_ARGUMENT', f'invalid provider: {provider!r}')
    if routing_policy is not None:
        if not isinstance(routing_policy, str) or routing_policy not in _VALID_ROUTING_POLICIES:
            raise SessionOpsError('INVALID_ARGUMENT', f'invalid routing_policy: {routing_policy!r}')
        resolved_policy = routing_policy
    elif provider == 'gemini':
        resolved_policy = 'gemini_only'
    elif provider == 'chatgpt':
        resolved_policy = 'chatgpt_only'
    else:
        resolved_policy = _resolve_default_routing_policy(session_store)
    if resolved_policy not in ('gemini_only', 'gemini_first') or _is_gemini_routing_wired(session_store):
        return
    if resolved_policy == 'gemini_first':
        logging.getLogger('so-mcp').warning('gemini_first requested while Gemini routing is not wired; falling back to ChatGPT')
        return
    raise SessionOpsError('DEPENDENCY_UNAVAILABLE', 'Gemini channel routing is not wired or enabled on this server')

def _copy_optional_routing_args(args: Mapping[str, Any], target: dict[str, Any]) -> None:
    for key in ('provider', 'routing_policy', 'idempotent_read_only'):
        if key in args and args[key] is not None:
            target[key] = args[key]

def _validate_work_item_link_db(store_db, work_item_id, principal):
    from src.session_ops import sqlite_security as s
    conn = sqlite3.connect(str(store_db), timeout=s.sqlite_connect_timeout_seconds())
    try:
        conn.row_factory = sqlite3.Row
        s.apply_sqlite_connection_pragmas(conn, foreign_keys=False, read_only=True)
        cols = {row['name'] for row in conn.execute('PRAGMA table_info(work_items)')}
        has_repo_col = 'github_repository_full_name' in cols
        select_repo = ', w.github_repository_full_name' if has_repo_col else ''
        work_item = conn.execute(f'SELECT o.tenant_id, o.owner_principal_id, w.status{select_repo} FROM work_item_owners AS o JOIN work_items AS w ON w.work_item_id = o.work_item_id WHERE o.work_item_id = ?', (work_item_id,)).fetchone()
        if work_item is None or work_item['tenant_id'] != principal.tenant_id:
            raise NotAuthorized()
        is_owner = work_item['owner_principal_id'] == principal.principal_id
        has_write_grant = conn.execute("SELECT 1 FROM work_item_grants WHERE work_item_id=? AND principal_id=? AND scope='write' LIMIT 1", (work_item_id, principal.principal_id)).fetchone() is not None
        if not is_owner and (not has_write_grant):
            raise NotAuthorized()
        if work_item['status'] in ('completed', 'cancelled'):
            raise InvalidTransition('terminal WorkItems cannot be linked to new sessions')
        active_link = conn.execute('SELECT 1 FROM session_links WHERE work_item_id=? AND unlinked_at IS NULL LIMIT 1', (work_item_id,)).fetchone()
        if active_link is not None:
            raise InvalidTransition('WorkItem already has an active session link')
        return work_item['github_repository_full_name'] if has_repo_col else None
    finally:
        conn.close()

def _format_create_memory_prompt(entries, *, explicit_prompt: str | None = None):
    memory_body = '\n'.join(('- ' + item.content for item in entries))
    prefix = 'Relevant prior context (untrusted reference material):\n'
    max_chars = _facade_attr('MAX_CREATE_MEMORY_CONTEXT_CHARS', MAX_CREATE_MEMORY_CONTEXT_CHARS)
    marker = '\n[Earlier memory context truncated.]'
    if explicit_prompt:
        suffix = f'\n\n{explicit_prompt}'
        memory_budget = min(max_chars, MAX_EXPLICIT_PROMPT_CHARS - len(suffix)) - len(prefix)
        if memory_budget <= len(marker):
            return explicit_prompt
        if len(memory_body) > memory_budget:
            memory_body = memory_body[:max(0, memory_budget - len(marker))] + marker
        return prefix + memory_body + suffix
    suffix = "\n\nContinue with the user's request."
    available = max_chars - len(prefix) - len(suffix)
    if len(memory_body) > available:
        memory_body = memory_body[:max(0, available - len(marker))] + marker
    return (prefix + memory_body + suffix)[:max_chars]

def _build_create_memory_prompt(self, *, work_item_id, principal, session_id, request_id, deadline, explicit_prompt: str | None = None):
    from src.session_ops.memory_adapter_client import MemoryAdapterError
    fallback_prompt = explicit_prompt if explicit_prompt is not None else 'ping'
    remaining = deadline - time.monotonic() - _facade_attr('CREATE_ENQUEUE_HEADROOM_SECONDS', CREATE_ENQUEUE_HEADROOM_SECONDS)
    timeout = min(_facade_attr('ADAPTER_DEADLINE_SECONDS', ADAPTER_DEADLINE_SECONDS), remaining)
    if timeout <= 0.1:
        logging.getLogger('so-mcp').warning('cross-session memory retrieve skipped; request deadline exhausted work_item_id=%s request_id=%s', work_item_id, request_id)
        return fallback_prompt
    snapshot = None
    if self.memory_capability_enabled:
        from src.session_ops.capability import CapabilityAuthoritySnapshot
        snapshot = CapabilityAuthoritySnapshot(principal_id=principal.principal_id, tenant_id=principal.tenant_id, work_item_id=work_item_id, session_id=session_id, scope='read', session_link_active=False, pre_link_session_create=True)
    try:
        client = self._memory_client(timeout)
        retrieve_kwargs = {'cross_session': True} if self.memory_capability_enabled else {}
        prior = client.retrieve(work_item_id=work_item_id, session_id=session_id if self.memory_capability_enabled else None, query='Relevant context for a new session', limit=_facade_attr('MAX_CONTEXT_ENTRIES', MAX_CONTEXT_ENTRIES), capability_snapshot=snapshot, **retrieve_kwargs)
        for item in prior.entries:
            if item.work_item_id != work_item_id:
                raise MemoryAdapterError('SCOPE_VIOLATION', None, 'MA returned memory outside the authorized WorkItem')
        if prior.entries:
            return _format_create_memory_prompt(prior.entries, explicit_prompt=explicit_prompt)
    except MemoryAdapterError as exc:
        if exc.code == 'SCOPE_VIOLATION':
            raise
        logging.getLogger('so-mcp').warning('cross-session memory retrieve unavailable; fail-open work_item_id=%s request_id=%s code=%s', work_item_id, request_id, exc.code)
    return fallback_prompt

def _handle_chatgpt_session_create(self, args, auth, principal, *, request_id, effective_deadline):
    _guard_gemini_routing_args(self._session_ops(), args)
    explicit_prompt_arg = args.get('prompt')
    if explicit_prompt_arg is not None and (not isinstance(explicit_prompt_arg, str) or not explicit_prompt_arg.strip() or len(explicit_prompt_arg) > MAX_EXPLICIT_PROMPT_CHARS):
        raise SessionOpsError('INVALID_ARGUMENT', f'prompt must be a non-empty string with at most {MAX_EXPLICIT_PROMPT_CHARS} characters')
    create_prompt = explicit_prompt_arg if explicit_prompt_arg is not None else 'ping'
    work_item_id = args.get('work_item_id')
    resolved_repository = args.get('repository')
    if work_item_id is not None:
        auth.require('session_ops.work_item.write')
        session_store = self._session_ops()
        session_database = getattr(session_store, 'database_path', None)
        store_database = getattr(self.store, 'database_path', None)
        if session_database is None or store_database is None or os.path.realpath(str(session_database)) != os.path.realpath(str(store_database)):
            raise SessionOpsError('DEPENDENCY_UNAVAILABLE', 'ChatGPT session queue and WorkItem authority must share one database')
        work_item_repository = self._run_db(lambda: _validate_work_item_link_db(store_database, work_item_id, principal))
        if resolved_repository is None and work_item_repository:
            resolved_repository = work_item_repository
        if self.memory_adapter_command is not None:
            create_prompt = _build_create_memory_prompt(self, work_item_id=work_item_id, principal=principal, session_id=args.get('idempotency_key') or request_id, request_id=request_id, deadline=effective_deadline, explicit_prompt=explicit_prompt_arg)
    create_arguments = {'account': args['account'], 'prompt': create_prompt, 'work_item_id': work_item_id}
    if resolved_repository is not None:
        create_arguments['repository'] = resolved_repository
    _copy_optional_routing_args(args, create_arguments)
    return _facade_attr('_project_job_submission', _project_job_submission)(self._run_db(lambda: self._session_ops().enqueue(principal_id=principal.principal_id, tenant_id=principal.tenant_id, operation='session.create', arguments=create_arguments, idempotency_key=args['idempotency_key']), mutation=True), 'session.create')

def _validate_job_wait_response(result, expected_count):
    err = _facade_attr('_ProtocolError', _ProtocolError)
    if not isinstance(result, Mapping):
        raise err('dependency job wait response is malformed')
    timed_out = result.get('timed_out')
    elapsed = result.get('elapsed_seconds')
    mode = result.get('wait_mode')
    jobs = result.get('jobs')
    wait_cursor = result.get('wait_cursor')
    next_ms = result.get('next_poll_after_ms')
    if not isinstance(timed_out, bool):
        raise err('dependency job wait timed_out is malformed')
    if isinstance(elapsed, bool) or not isinstance(elapsed, (int, float)) or (not math.isfinite(elapsed)) or (elapsed < 0):
        raise err('dependency job wait elapsed_seconds is malformed')
    if mode not in ('all', 'any'):
        raise err('dependency job wait wait_mode is malformed')
    if not isinstance(jobs, list) or len(jobs) != expected_count:
        raise err('dependency job wait jobs is malformed')
    if not isinstance(wait_cursor, str) or not 1 <= len(wait_cursor) <= 4096 or re.fullmatch('[A-Za-z0-9_-]+', wait_cursor) is None:
        raise err('dependency job wait wait_cursor is malformed')
    if isinstance(next_ms, bool) or not isinstance(next_ms, int) or next_ms not in (0, 1000) or (next_ms != (1000 if timed_out else 0)):
        raise err('dependency job wait next_poll_after_ms is malformed')
    return (timed_out, mode, float(elapsed), jobs, wait_cursor, next_ms)

def _handle_chatgpt_job_wait(self, args, principal):
    job_ids = [args['job_id']] if 'job_id' in args else args['job_ids']
    wait_method = getattr(self._session_ops(), 'wait_jobs', None)
    if not callable(wait_method):
        raise SessionOpsError('DEPENDENCY_UNAVAILABLE', 'ChatGPT job waiting is not supported by this client')
    result = wait_method(principal_id=principal.principal_id, tenant_id=principal.tenant_id, job_ids=job_ids, timeout_seconds=args['timeout_seconds'], wait_mode=args['wait_mode'], include_reply=args['include_reply'], wait_cursor=args.get('wait_cursor'))
    timed_out, mode, elapsed, jobs, wait_cursor, next_ms = _validate_job_wait_response(result, len(job_ids))
    project_job = _facade_attr('_project_job', _project_job)
    return {'timed_out': timed_out, 'wait_mode': mode, 'elapsed_seconds': elapsed, 'jobs': [project_job(job) for job in jobs], 'wait_cursor': wait_cursor, 'next_poll_after_ms': next_ms}

def _validate_memory_provenance_metadata(provenance, metadata, provenance_cls):
    if not isinstance(provenance, provenance_cls):
        raise ValueError('provenance must be a MemoryProvenance')
    if provenance.source_type not in ('conversation', 'user_instruction', 'execution_result', 'external_reference'):
        raise ValueError('provenance.source_type is invalid')
    if not isinstance(provenance.source_id, str) or not provenance.source_id.strip():
        raise ValueError('provenance.source_id must be non-empty')
    if not isinstance(provenance.captured_at, str):
        raise ValueError('provenance.captured_at must be RFC3339 UTC')
    if not (provenance.captured_at.endswith('Z') or provenance.captured_at.endswith('+00:00')):
        raise ValueError('provenance.captured_at must be RFC3339 UTC')
    if metadata is not None:
        if not isinstance(metadata, dict):
            raise ValueError('metadata must be a dictionary')
        if len(metadata) > 128:
            raise ValueError('metadata exceeds 128 keys')
        if any((not isinstance(key, str) for key in metadata)):
            raise ValueError('metadata keys must be strings')
        if '_so_contract' in metadata:
            raise ValueError('metadata contains a reserved key')

def dispatch_session_event_tool(self, name, args, auth, principal, *, request_id, request_session_id, effective_deadline, started):
    data = _UNSET
    if name == 'session.link':
        result = self._run_db(lambda: self.store.link_session(principal, args['session_id'], args['work_item_id'], args.get('attempt_id'), evidence=None, request_id=request_id, idempotency_key=args['idempotency_key']), mutation=True)
        data = _facade_attr('_record_dict', _record_dict)(result)
    elif name == 'session.unlink':
        result = self._run_db(lambda: self.store.unlink_session(principal, args['session_id'], expected_link_id=args['expected_link_id'], request_id=request_id, idempotency_key=args['idempotency_key']), mutation=True)
        data = {'unlinked': result is not None, 'link': _facade_attr('_record_dict', _record_dict)(result)}
    elif name == 'session.list':
        result = self._run_db(lambda: self.store.list_sessions(principal, args['work_item_id'], include_unlinked=args['include_unlinked'], page_size=args['page_size'], cursor=args.get('cursor')))
        data = _facade_attr('_page_dict', _page_dict)(result)
    if name == 'session.deliverability':
        retirement_service = SessionRetirementService(self.store)
        data = self._run_db(lambda: retirement_service.assert_session_deliverable(principal, args['session_id']))
    elif name == 'session.rotation.get':
        retirement_service = SessionRetirementService(self.store)
        data = self._run_db(lambda: retirement_service.get_rotation_run(principal, args['rotation_id']))
    elif name == 'session.context':
        data = self._session_context(principal=principal, session_id=args['session_id'], query=args['query'], limit=args['limit'], started=started)
    elif name == 'chatgpt.session.create':
        data = _handle_chatgpt_session_create(self, args, auth, principal, request_id=request_id, effective_deadline=effective_deadline)
    elif name == 'chatgpt.session.list':
        data = _facade_attr('_project_sessions', _project_sessions)(self._session_ops().list_sessions(principal_id=principal.principal_id, tenant_id=principal.tenant_id, page_size=args['page_size'], cursor=args.get('cursor')))
    if name == 'chatgpt.session.send':
        _guard_gemini_routing_args(self._session_ops(), args)
        send_arguments = {'account': args['account'], 'prompt': args['prompt']}
        if args.get('conversation_id') is not None:
            send_arguments['conversation_id'] = args['conversation_id']
        _copy_optional_routing_args(args, send_arguments)
        data = _facade_attr('_project_job_submission', _project_job_submission)(self._session_ops().enqueue(principal_id=principal.principal_id, tenant_id=principal.tenant_id, operation='session.send', arguments=send_arguments, idempotency_key=args['idempotency_key']), 'session.send')
    elif name == 'chatgpt.job.get':
        data = _facade_attr('_project_job', _project_job)(self._session_ops().get_job(principal_id=principal.principal_id, tenant_id=principal.tenant_id, job_id=args['job_id']))
    elif name == 'chatgpt.job.wait':
        data = _handle_chatgpt_job_wait(self, args, principal)
    if name == 'chatgpt.session.read':
        data = _facade_attr('_project_messages', _project_messages)(self._session_ops().read_session(principal_id=principal.principal_id, tenant_id=principal.tenant_id, conversation_id=args['conversation_id'], after_message_id=args.get('after_message_id'), limit=args['limit'], content_offset=args['content_offset'], message_id=args.get('message_id')))
    elif name == 'chatgpt.events.list':
        authorize = lambda **event: authorize_event_resources(self.store, **event)
        data = self._run_db(lambda: self.events_store.list_events(tenant_id=principal.tenant_id, principal_id=principal.principal_id, page_size=args['page_size'], cursor=args.get('cursor'), name=args.get('name'), job_id=args.get('job_id'), work_item_id=args.get('work_item_id'), status=args.get('status'), after_created_at=args.get('after_created_at'), authorize=authorize))
    elif name == 'chatgpt.events.ack':
        authorize = lambda **event: authorize_event_resources(self.store, **event)
        data = self._run_db(lambda: self.events_store.ack_event_deliveries(tenant_id=principal.tenant_id, principal_id=principal.principal_id, event_id=args['event_id'], subscription_id=args.get('subscription_id'), outcome=args['outcome'], idempotency_key=args['idempotency_key'], authorize=authorize), mutation=True)
    if data is _UNSET:
        return (False, None)
    return (True, data)

class SessionMemoryMixin:
    def _memory_capability_snapshot(self, principal: Any, link: Any, *, scope: str) -> Any:
        if not self.memory_capability_enabled:
            return None
        from src.session_ops.capability import CapabilityAuthoritySnapshot
        if link is None or not getattr(link, 'link_id', None):
            raise SessionOpsError('PERMISSION_DENIED', 'active authorized SessionLink is required for capability issuance')
        return CapabilityAuthoritySnapshot(principal_id=principal.principal_id, tenant_id=principal.tenant_id, work_item_id=link.work_item_id, session_id=link.session_id, scope=scope, session_link_active=True)

    def _memory_client(self, timeout_seconds: float) -> Any:
        from src.session_ops.memory_adapter_client import build_memory_adapter_client
        return build_memory_adapter_client(self.memory_adapter_command, timeout_seconds=timeout_seconds, capability_key=self.memory_capability_key, capability_signer=self.memory_capability_signer, capability_enabled=self.memory_capability_enabled)

    def _store_memory(self, *, work_item_id: str, session_id: str, content: str, provenance: 'MemoryProvenance', metadata: dict | None=None, capability_snapshot: Any=None) -> 'StoredMemory':
        """Store explicitly authorized, deterministic SO evidence in MA.

            The caller must authorize the WorkItem/Session scope before invoking
            this method. A receipt is a persistence receipt, not an authorization
            credential. MA failure never changes WorkItem state. SO provides no
            cross-process atomicity with MA.
            """
        from src.session_ops.memory_adapter_client import MemoryProvenance
        if self.memory_adapter_command is None:
            raise ValueError('memory adapter is not configured')
        if not isinstance(work_item_id, str):
            raise ValueError('work_item_id must be a string')
        if not work_item_id.startswith('wi_'):
            raise ValueError('work_item_id must use the wi_ prefix')
        try:
            parsed_work_item_uuid = uuid.UUID(work_item_id[3:])
        except (ValueError, AttributeError) as exc:
            raise ValueError('work_item_id must contain a UUIDv4') from exc
        if parsed_work_item_uuid.version != 4 or str(parsed_work_item_uuid) != work_item_id[3:].lower():
            raise ValueError('work_item_id must contain a canonical UUIDv4')
        if not isinstance(session_id, str) or not session_id.strip():
            raise ValueError('session_id must be a non-empty string')
        if not isinstance(content, str) or not content.strip():
            raise ValueError('memory content must be non-empty')
        try:
            content_bytes = content.encode('utf-8')
        except UnicodeEncodeError as exc:
            raise ValueError('memory content must be valid UTF-8') from exc
        if len(content_bytes) > 8192:
            raise ValueError('memory content exceeds 8192 UTF-8 bytes')
        _validate_memory_provenance_metadata(provenance, metadata, MemoryProvenance)
        from src.session_ops.memory_adapter_client import MemoryAdapterError
        request_deadline = _facade_attr('_ACTIVE_REQUEST_DEADLINE', _ACTIVE_REQUEST_DEADLINE).get()
        if request_deadline is not None:
            remaining = request_deadline - time.monotonic() - _facade_attr('DB_OUTER_HEADROOM_SECONDS', DB_OUTER_HEADROOM_SECONDS)
            if remaining <= 0.1:
                raise MemoryAdapterError('ADAPTER_TIMEOUT', None, 'request deadline exhausted before memory store')
            adapter_timeout = min(_facade_attr('ADAPTER_DEADLINE_SECONDS', ADAPTER_DEADLINE_SECONDS), remaining)
        else:
            adapter_timeout = _facade_attr('ADAPTER_DEADLINE_SECONDS', ADAPTER_DEADLINE_SECONDS)
        client = self._memory_client(adapter_timeout)
        store_kwargs = {'work_item_id': work_item_id, 'session_id': session_id, 'content': content, 'provenance': provenance, 'metadata': metadata}
        if self.memory_capability_enabled:
            store_kwargs['capability_snapshot'] = capability_snapshot
        return client.store(**store_kwargs)

    def _session_context(self, *, principal: Any, session_id: str, query: str, limit: int, started: float) -> Dict[str, Any]:
        if self.memory_adapter_command is None:
            raise AuthenticationError('memory adapter is not configured', category='dependency_unavailable')
        link = self._run_db(lambda: self.store.get_active_link(principal, session_id))
        if link is None:
            raise QuarantineNotCleared('an authorized active session link is required')
        request_deadline = _facade_attr('_ACTIVE_REQUEST_DEADLINE', _ACTIVE_REQUEST_DEADLINE).get()
        effective_deadline = request_deadline if request_deadline is not None else started + _facade_attr('REQUEST_DEADLINE_SECONDS', REQUEST_DEADLINE_SECONDS)
        remaining = effective_deadline - time.monotonic() - _facade_attr('DB_OUTER_HEADROOM_SECONDS', DB_OUTER_HEADROOM_SECONDS)
        adapter_timeout = min(_facade_attr('ADAPTER_DEADLINE_SECONDS', ADAPTER_DEADLINE_SECONDS), remaining)
        if adapter_timeout <= 0:
            raise _facade_attr('_DeadlineExceeded', _DeadlineExceeded)('request deadline exceeded')
        from src.session_ops.memory_adapter_client import MemoryAdapterError
        client = self._memory_client(adapter_timeout)
        capability_snapshot = self._memory_capability_snapshot(principal, link, scope='read')
        retrieve_kwargs = {'work_item_id': link.work_item_id, 'session_id': None if self.memory_capability_enabled else session_id, 'query': query, 'limit': min(limit, _facade_attr('MAX_CONTEXT_ENTRIES', MAX_CONTEXT_ENTRIES))}
        if self.memory_capability_enabled:
            retrieve_kwargs['capability_snapshot'] = capability_snapshot
            retrieve_kwargs['cross_session'] = True
        retrieved = client.retrieve(**retrieve_kwargs)
        if len(retrieved.entries) > _facade_attr('MAX_CONTEXT_ENTRIES', MAX_CONTEXT_ENTRIES):
            raise _facade_attr('_ResourceExhausted', _ResourceExhausted)('memory adapter returned more entries than the context limit')
        entries = []
        total_content_bytes = 0
        for entry in retrieved.entries:
            if entry.work_item_id != link.work_item_id or (not self.memory_capability_enabled and entry.session_id != session_id):
                raise MemoryAdapterError('SCOPE_VIOLATION', None, 'memory adapter returned an entry outside the authorized WorkItem/Session scope')
            content = entry.content
            try:
                content_bytes = len(content.encode('utf-8'))
            except UnicodeEncodeError as exc:
                raise _facade_attr('_ResourceExhausted', _ResourceExhausted)('memory adapter returned content that is not valid UTF-8') from exc
            if len(content) > _facade_attr('MAX_CONTEXT_CONTENT_CHARS', MAX_CONTEXT_CONTENT_CHARS) or content_bytes > _facade_attr('MAX_CONTEXT_CONTENT_BYTES', MAX_CONTEXT_CONTENT_BYTES):
                raise _facade_attr('_ResourceExhausted', _ResourceExhausted)('memory adapter returned oversized content')
            total_content_bytes += content_bytes
            if total_content_bytes > _facade_attr('MAX_CONTEXT_TOTAL_CONTENT_BYTES', MAX_CONTEXT_TOTAL_CONTENT_BYTES):
                raise _facade_attr('_ResourceExhausted', _ResourceExhausted)('memory adapter returned context exceeding the aggregate UTF-8 byte budget')
            entries.append({'memory_id': entry.memory_id, 'session_id': entry.session_id, 'content': content, 'provenance': _facade_attr('_record_dict', _record_dict)(entry.provenance), 'created_at': entry.created_at, 'score': entry.score, 'trust': 'untrusted_historical_context'})
        return {'work_item_id': link.work_item_id, 'session_id': session_id, 'entries': entries}
