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

def dispatch_session_event_tool(self, name, args, auth, principal, *, request_id, request_session_id, effective_deadline, started):
    request_deadline = effective_deadline
    if name == 'session.link':
        result = self._run_db(lambda: self.store.link_session(principal, args['session_id'], args['work_item_id'], args.get('attempt_id'), evidence=None, request_id=request_id, idempotency_key=args['idempotency_key']), mutation=True)
        data = _facade_attr('_record_dict', _record_dict)(result)
    elif name == 'session.unlink':
        result = self._run_db(lambda: self.store.unlink_session(principal, args['session_id'], expected_link_id=args['expected_link_id'], request_id=request_id, idempotency_key=args['idempotency_key']), mutation=True)
        data = {'unlinked': result is not None, 'link': _facade_attr('_record_dict', _record_dict)(result)}
    elif name == 'session.list':
        result = self._run_db(lambda: self.store.list_sessions(principal, args['work_item_id'], include_unlinked=args['include_unlinked'], page_size=args['page_size'], cursor=args.get('cursor')))
        data = _facade_attr('_page_dict', _page_dict)(result)
    elif name == 'session.deliverability':
        retirement_service = SessionRetirementService(self.store)
        data = self._run_db(lambda: retirement_service.assert_session_deliverable(principal, args['session_id']))
    elif name == 'session.rotation.get':
        retirement_service = SessionRetirementService(self.store)
        data = self._run_db(lambda: retirement_service.get_rotation_run(principal, args['rotation_id']))
    elif name == 'session.context':
        data = self._session_context(principal=principal, session_id=args['session_id'], query=args['query'], limit=args['limit'], started=started)
    elif name == 'chatgpt.session.create':
        create_prompt = args.get('prompt') or 'ping'
        work_item_id = args.get('work_item_id')
        resolved_repository = args.get('repository')
        if work_item_id is not None:
            auth.require('session_ops.work_item.write')
            session_store = self._session_ops()
            session_database = getattr(session_store, 'database_path', None)
            store_database = getattr(self.store, 'database_path', None)
            if session_database is None or store_database is None or os.path.realpath(str(session_database)) != os.path.realpath(str(store_database)):
                raise SessionOpsError('DEPENDENCY_UNAVAILABLE', 'ChatGPT session queue and WorkItem authority must share one database')

            def validate_work_item_link():
                connection = sqlite3.connect(str(store_database), timeout=10.0)
                connection.row_factory = sqlite3.Row
                connection.execute('PRAGMA busy_timeout = 10000')
                try:
                    work_item_columns = {row['name'] for row in connection.execute('PRAGMA table_info(work_items)')}
                    has_repo_col = 'github_repository_full_name' in work_item_columns
                    select_repo = ', w.github_repository_full_name' if has_repo_col else ''
                    work_item = connection.execute(f'SELECT o.tenant_id, o.owner_principal_id, w.status{select_repo} FROM work_item_owners AS o JOIN work_items AS w ON w.work_item_id = o.work_item_id WHERE o.work_item_id = ?', (work_item_id,)).fetchone()
                    if work_item is None or work_item['tenant_id'] != principal.tenant_id:
                        raise NotAuthorized()
                    is_owner = work_item['owner_principal_id'] == principal.principal_id
                    has_write_grant = connection.execute("SELECT 1 FROM work_item_grants WHERE work_item_id=? AND principal_id=? AND scope='write' LIMIT 1", (work_item_id, principal.principal_id)).fetchone() is not None
                    if not is_owner and (not has_write_grant):
                        raise NotAuthorized()
                    if work_item['status'] in ('completed', 'cancelled'):
                        raise InvalidTransition('terminal WorkItems cannot be linked to new sessions')
                    active_link = connection.execute('SELECT 1 FROM session_links WHERE work_item_id=? AND unlinked_at IS NULL LIMIT 1', (work_item_id,)).fetchone()
                    if active_link is not None:
                        raise InvalidTransition('WorkItem already has an active session link')
                    return work_item['github_repository_full_name'] if has_repo_col else None
                finally:
                    connection.close()
            work_item_repository = self._run_db(validate_work_item_link)
            if resolved_repository is None and work_item_repository:
                resolved_repository = work_item_repository
            if self.memory_adapter_command is not None:
                from src.session_ops.memory_adapter_client import MemoryAdapterError
                remaining = effective_deadline - time.monotonic() - _facade_attr('CREATE_ENQUEUE_HEADROOM_SECONDS', CREATE_ENQUEUE_HEADROOM_SECONDS)
                adapter_timeout = min(_facade_attr('ADAPTER_DEADLINE_SECONDS', ADAPTER_DEADLINE_SECONDS), remaining)
                if adapter_timeout <= 0.1:
                    logging.getLogger('so-mcp').warning('cross-session memory retrieve skipped; request deadline exhausted work_item_id=%s request_id=%s', work_item_id, request_id)
                else:
                    capability_snapshot = None
                    if self.memory_capability_enabled:
                        from src.session_ops.capability import CapabilityAuthoritySnapshot
                        capability_snapshot = CapabilityAuthoritySnapshot(principal_id=principal.principal_id, tenant_id=principal.tenant_id, work_item_id=work_item_id, session_id=args.get('idempotency_key') or request_id, scope='read', session_link_active=False, pre_link_session_create=True)
                    try:
                        pre_link_session_id = args.get('idempotency_key') or request_id
                        client = self._memory_client(adapter_timeout)
                        retrieve_kwargs = {}
                        if self.memory_capability_enabled:
                            retrieve_kwargs['cross_session'] = True
                        prior = client.retrieve(work_item_id=work_item_id, session_id=pre_link_session_id if self.memory_capability_enabled else None, query='Relevant context for a new session', limit=_facade_attr('MAX_CONTEXT_ENTRIES', MAX_CONTEXT_ENTRIES), capability_snapshot=capability_snapshot, **retrieve_kwargs)
                        for item in prior.entries:
                            if item.work_item_id != work_item_id:
                                raise MemoryAdapterError('SCOPE_VIOLATION', None, 'MA returned memory outside the authorized WorkItem')
                        if prior.entries:
                            memory_body = '\n'.join(('- ' + item.content for item in prior.entries))
                            prefix = 'Relevant prior context (untrusted reference material):\n'
                            explicit_prompt = args.get('prompt')
                            max_mem_chars = _facade_attr('MAX_CREATE_MEMORY_CONTEXT_CHARS', MAX_CREATE_MEMORY_CONTEXT_CHARS)
                            marker = '\n[Earlier memory context truncated.]'
                            if explicit_prompt:
                                suffix = f'\n\n{explicit_prompt}'
                                memory_budget = min(max_mem_chars, 32768 - len(suffix)) - len(prefix)
                                if memory_budget <= len(marker):
                                    create_prompt = explicit_prompt
                                else:
                                    if len(memory_body) > memory_budget:
                                        memory_body = memory_body[:max(0, memory_budget - len(marker))] + marker
                                    create_prompt = prefix + memory_body + suffix
                            else:
                                suffix = "\n\nContinue with the user's request."
                                available = max_mem_chars - len(prefix) - len(suffix)
                                if len(memory_body) > available:
                                    memory_body = memory_body[:max(0, available - len(marker))] + marker
                                create_prompt = (prefix + memory_body + suffix)[:max_mem_chars]
                    except MemoryAdapterError as exc:
                        if exc.code == 'SCOPE_VIOLATION':
                            raise
                        logging.getLogger('so-mcp').warning('cross-session memory retrieve unavailable; fail-open work_item_id=%s request_id=%s code=%s', work_item_id, request_id, exc.code)
        create_arguments = {'account': args['account'], 'prompt': create_prompt, 'work_item_id': work_item_id}
        if resolved_repository is not None:
            create_arguments['repository'] = resolved_repository
        for _opt_key in ('provider', 'routing_policy', 'idempotent_read_only'):
            if _opt_key in args and args[_opt_key] is not None:
                create_arguments[_opt_key] = args[_opt_key]
        data = _facade_attr('_project_job_submission', _project_job_submission)(self._run_db(lambda: self._session_ops().enqueue(principal_id=principal.principal_id, tenant_id=principal.tenant_id, operation='session.create', arguments=create_arguments, idempotency_key=args['idempotency_key']), mutation=True), 'session.create')
    elif name == 'chatgpt.session.list':
        data = _facade_attr('_project_sessions', _project_sessions)(self._session_ops().list_sessions(principal_id=principal.principal_id, tenant_id=principal.tenant_id, page_size=args['page_size'], cursor=args.get('cursor')))
    elif name == 'chatgpt.session.send':
        send_arguments = {'account': args['account'], 'prompt': args['prompt']}
        if args.get('conversation_id') is not None:
            send_arguments['conversation_id'] = args['conversation_id']
        for _opt_key in ('provider', 'routing_policy', 'idempotent_read_only'):
            if _opt_key in args and args[_opt_key] is not None:
                send_arguments[_opt_key] = args[_opt_key]
        data = _facade_attr('_project_job_submission', _project_job_submission)(self._session_ops().enqueue(principal_id=principal.principal_id, tenant_id=principal.tenant_id, operation='session.send', arguments=send_arguments, idempotency_key=args['idempotency_key']), 'session.send')
    elif name == 'chatgpt.job.get':
        data = _facade_attr('_project_job', _project_job)(self._session_ops().get_job(principal_id=principal.principal_id, tenant_id=principal.tenant_id, job_id=args['job_id']))
    elif name == 'chatgpt.job.wait':
        job_ids = [args['job_id']] if 'job_id' in args else args['job_ids']
        wait_method = getattr(self._session_ops(), 'wait_jobs', None)
        if not callable(wait_method):
            raise SessionOpsError('DEPENDENCY_UNAVAILABLE', 'ChatGPT job waiting is not supported by this client')
        result = wait_method(principal_id=principal.principal_id, tenant_id=principal.tenant_id, job_ids=job_ids, timeout_seconds=args['timeout_seconds'], wait_mode=args['wait_mode'], include_reply=args['include_reply'], wait_cursor=args.get('wait_cursor'))
        if not isinstance(result, Mapping):
            raise _facade_attr('_ProtocolError', _ProtocolError)('dependency job wait response is malformed')
        timed_out = result.get('timed_out')
        elapsed_seconds = result.get('elapsed_seconds')
        returned_mode = result.get('wait_mode')
        returned_jobs = result.get('jobs')
        wait_cursor = result.get('wait_cursor')
        next_poll_after_ms = result.get('next_poll_after_ms')
        if not isinstance(timed_out, bool):
            raise _facade_attr('_ProtocolError', _ProtocolError)('dependency job wait timed_out is malformed')
        if isinstance(elapsed_seconds, bool) or not isinstance(elapsed_seconds, (int, float)) or (not math.isfinite(elapsed_seconds)) or (elapsed_seconds < 0):
            raise _facade_attr('_ProtocolError', _ProtocolError)('dependency job wait elapsed_seconds is malformed')
        if returned_mode not in ('all', 'any'):
            raise _facade_attr('_ProtocolError', _ProtocolError)('dependency job wait wait_mode is malformed')
        if not isinstance(returned_jobs, list) or len(returned_jobs) != len(job_ids):
            raise _facade_attr('_ProtocolError', _ProtocolError)('dependency job wait jobs is malformed')
        if not isinstance(wait_cursor, str) or not 1 <= len(wait_cursor) <= 4096 or re.fullmatch('[A-Za-z0-9_-]+', wait_cursor) is None:
            raise _facade_attr('_ProtocolError', _ProtocolError)('dependency job wait wait_cursor is malformed')
        if isinstance(next_poll_after_ms, bool) or not isinstance(next_poll_after_ms, int) or next_poll_after_ms not in (0, 1000) or (next_poll_after_ms != (1000 if timed_out else 0)):
            raise _facade_attr('_ProtocolError', _ProtocolError)('dependency job wait next_poll_after_ms is malformed')
        data = {'timed_out': timed_out, 'wait_mode': returned_mode, 'elapsed_seconds': float(elapsed_seconds), 'jobs': [_facade_attr('_project_job', _project_job)(job) for job in returned_jobs], 'wait_cursor': wait_cursor, 'next_poll_after_ms': next_poll_after_ms}
    elif name == 'chatgpt.session.read':
        data = _facade_attr('_project_messages', _project_messages)(self._session_ops().read_session(principal_id=principal.principal_id, tenant_id=principal.tenant_id, conversation_id=args['conversation_id'], after_message_id=args.get('after_message_id'), limit=args['limit'], content_offset=args['content_offset'], message_id=args.get('message_id')))
    elif name == 'chatgpt.events.list':
        authorize = lambda **event: authorize_event_resources(self.store, **event)
        data = self._run_db(lambda: self.events_store.list_events(tenant_id=principal.tenant_id, principal_id=principal.principal_id, page_size=args['page_size'], cursor=args.get('cursor'), name=args.get('name'), job_id=args.get('job_id'), work_item_id=args.get('work_item_id'), status=args.get('status'), after_created_at=args.get('after_created_at'), authorize=authorize))
    elif name == 'chatgpt.events.ack':
        authorize = lambda **event: authorize_event_resources(self.store, **event)
        data = self._run_db(lambda: self.events_store.ack_event_deliveries(tenant_id=principal.tenant_id, principal_id=principal.principal_id, event_id=args['event_id'], subscription_id=args.get('subscription_id'), outcome=args['outcome'], idempotency_key=args['idempotency_key'], authorize=authorize), mutation=True)
    else:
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
        if not isinstance(provenance, MemoryProvenance):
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
