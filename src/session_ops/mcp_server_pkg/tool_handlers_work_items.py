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

def dispatch_work_item_tool(self, name, args, auth, principal, *, request_id, request_session_id, effective_deadline, started):
    request_deadline = effective_deadline
    if name == 'work_item.activity.list':
        return (True, _handle_work_item_activity_list(self, args, auth, principal))
    if name == 'work_item.submit':
        session_ops = self._session_ops()
        submit_method = getattr(session_ops, 'prepare_work_item_submit_intent', None)
        if not callable(submit_method):
            raise SessionOpsError('DEPENDENCY_UNAVAILABLE', 'private WorkItem submit worker is not installed')
        result = self._run_db(lambda: submit_method(tenant_id=principal.tenant_id, principal_id=principal.principal_id, work_item_id=args['work_item_id'], conversation_id=args['session_id'], prompt=args['prompt'], idempotency_key=args['idempotency_key'], account=args['account']), mutation=True)
        scheduled = result.get('scheduled', False)
        if not isinstance(scheduled, bool):
            raise _facade_attr('_ProtocolError', _ProtocolError)('dependency WorkItem submit scheduling status is malformed')
        data = {'attempt_id': _facade_attr('_require_text', _require_text)(result, 'attempt_id', max_chars=64), 'job_id': _facade_attr('_require_text', _require_text)(result, 'job_id', max_chars=64), 'operation': 'work_item.submit.v1', 'status': _facade_attr('_job_status', _job_status)(result), 'created_at': _facade_attr('_require_text', _require_text)(result, 'created_at', max_chars=64), 'conversation_id': _facade_attr('_require_text', _require_text)(result, 'conversation_id', max_chars=64), 'scheduled': scheduled}
        return (True, data)
    if name == 'work_item.create':
        issue_ref = GitHubIssueRef.parse(args['repository_full_name'], args['issue_number'], args['issue_url']) if 'repository_full_name' in args else None
        create_kwargs = {'issue_ref': issue_ref, 'request_id': request_id, 'idempotency_key': args['idempotency_key']}
        if 'title' in args:
            create_kwargs['title'] = args['title']
        if 'summary' in args:
            create_kwargs['summary'] = args['summary']
        if args['kind'] != 'development' or issue_ref is None:
            create_kwargs['kind'] = args['kind']
        result = self._run_db(lambda: self.store.create_work_item(principal, **create_kwargs), mutation=True)
        data = _facade_attr('_record_dict', _record_dict)(result)
        return (True, data)
    if name == 'work_item.spec.create':
        result = self._run_db(lambda: self.store.create_work_item_spec(principal, work_item_id=args['work_item_id'], objective=args['objective'], scope=args['scope'], non_goals=args['non_goals'], acceptance_criteria=args['acceptance_criteria'], priority=args['priority'], dependency_work_item_ids=args['dependency_work_item_ids'], schema_version=args['schema_version'], source_issue_updated_at=args.get('source_issue_updated_at'), source_issue_digest=args.get('source_issue_digest'), knowledge_commit=args['knowledge_commit'], knowledge_digest=args['knowledge_digest'], request_id=request_id, idempotency_key=args['idempotency_key']), mutation=True)
        data = _facade_attr('_record_dict', _record_dict)(result)
        return (True, data)
    if name == 'work_item.spec.get':
        result = self._run_db(lambda: self.store.get_work_item_spec(principal, work_item_id=args['work_item_id'], spec_version=args.get('spec_version')))
        data = _facade_attr('_record_dict', _record_dict)(result)
        return (True, data)
    if name == 'work_item.accept':
        result = self._run_db(lambda: self.store.accept_work_item(principal, work_item_id=args['work_item_id'], spec_version=args['spec_version'], worker_assignment_id=args['worker_assignment_id'], reviewer_assignment_id=args['reviewer_assignment_id'], accepted_head_sha=args['accepted_head_sha'], evidence_refs=args['evidence_refs'], expected_updated_at=args['expected_updated_at'], request_id=request_id, idempotency_key=args['idempotency_key']), mutation=True)
        data = _facade_attr('_record_dict', _record_dict)(result)
        return (True, data)
    if name == 'work_item.get':
        result = self._run_db(lambda: self.store.get_work_item(principal, args['work_item_id']))
        data = _facade_attr('_record_dict', _record_dict)(result)
        return (True, data)
    if name == 'work_item.list':
        result = self._run_db(lambda: self.store.list_work_items(principal, status=args.get('status'), page_size=args['page_size'], cursor=args.get('cursor')))
        data = _facade_attr('_page_dict', _page_dict)(result)
        return (True, data)
    return _dispatch_work_item_tail(self, name, args, principal, request_id=request_id, request_session_id=request_session_id)


def _dispatch_work_item_tail(self, name, args, principal, *, request_id, request_session_id):
    if name == 'work_item.update':
        update_kwargs = {'expected_updated_at': args.get('expected_updated_at'), 'request_id': request_id, 'idempotency_key': args['idempotency_key']}
        if 'title' in args:
            update_kwargs['title'] = args['title']
        if 'summary' in args:
            update_kwargs['summary'] = args['summary']
        result = self._run_db(lambda: self.store.set_status(principal, args['work_item_id'], args.get('status'), **update_kwargs), mutation=True)
        data = _facade_attr('_record_dict', _record_dict)(result)
        return (True, data)
    if name == 'work_item.pr.bind':
        events_database = getattr(self.events_store, 'database', None)
        authority_database = getattr(self.store, 'database_path', None)
        if not isinstance(events_database, str) or authority_database is None or os.path.realpath(events_database) != os.path.realpath(str(authority_database)):
            raise SessionOpsError('DEPENDENCY_UNAVAILABLE', 'GitHub PR binding and WorkItem authority must share one database')
        data = self._run_db(lambda: self.events_store.bind_github_pull_request(principal, work_item_id=args['work_item_id'], repository_full_name=args['repository_full_name'], pull_request_number=args['pull_request_number'], idempotency_key=args['idempotency_key']), mutation=True)
        return (True, data)
    if name == 'work_item.finish':
        return (True, _handle_work_item_finish(self, args, principal, request_id, request_session_id))
    if name == 'work_item.grant':
        data = self._run_db(lambda: self.store.grant(principal, args['work_item_id'], args['target_principal_id'], args['scope'], request_id=request_id, idempotency_key=args['idempotency_key']), mutation=True)
        return (True, data)
    if name == 'work_item.revoke':
        data = self._run_db(lambda: self.store.revoke(principal, args['work_item_id'], args['target_principal_id'], args['scope'], request_id=request_id, idempotency_key=args['idempotency_key']), mutation=True)
        return (True, data)
    return (False, None)


_ACTIVITY_SCOPES = {
    'work_items': 'session_ops.work_item.read',
    'sessions': 'session_ops.session.read',
    'conversations': 'session_ops.chatgpt.session.read',
}
_FINISH_ADAPTER_CODES = frozenset({
    'INVALID_REQUEST', 'UNSUPPORTED_VERSION', 'INVALID_OPERATION', 'INVALID_ID',
    'INVALID_SCOPE', 'SCOPE_VIOLATION', 'INVALID_CONTENT', 'INVALID_PROVENANCE',
    'STORAGE_ERROR', 'SERIALIZATION_ERROR', 'INTERNAL_ERROR', 'ADAPTER_UNAVAILABLE',
    'ADAPTER_TIMEOUT', 'ADAPTER_CRASHED', 'CAPABILITY_MISSING', 'CAPABILITY_INVALID',
    'CAPABILITY_KEY_UNAVAILABLE', 'CAPABILITY_EXPIRED', 'CAPABILITY_DEPTH_EXCEEDED',
    'CAPABILITY_SCOPE_DENIED', 'CAPABILITY_OPERATION_DENIED', 'CAPABILITY_SESSION_DENIED',
    'CAPABILITY_ISSUER_DENIED', 'CAPABILITY_AUDIENCE_DENIED', 'UNKNOWN_ERROR_CODE',
})
_DEGRADED_FINISH_MSG = 'memory persistence unavailable; WorkItem finish succeeded'


def _unavailable_section(scope):
    return {'available': False, 'reason': 'missing_scope', 'required_scope': scope}


def _populate_activity_work_items(self, principal, held, data):
    wi_scope, sess_scope = _ACTIVITY_SCOPES['work_items'], _ACTIVITY_SCOPES['sessions']
    work_snapshot = None
    if wi_scope in held:
        work_snapshot = self._run_db(lambda: self.store.list_activity(principal, limit=data['limits']['work_items_limit'], include_terminal=data['limits']['include_terminal_work_items']))
        visible_ids = [item['work_item_id'] for item in work_snapshot['items']]
        bindings = {}
        if self.events_store is not None and visible_ids:
            pr_snapshot = self._run_db(lambda: self.events_store.list_work_item_pr_bindings(visible_ids))
            bindings = pr_snapshot['bindings']
            data['omitted_counts']['pr_bindings'] = pr_snapshot['omitted_count']
        for item in work_snapshot['items']:
            item['pr_bindings'] = bindings.get(item['work_item_id'], [])
        data['work_items'] = {'available': True, 'items': work_snapshot['items']}
        data['omitted_counts']['work_items'] = work_snapshot['omitted_count']
        data['as_of']['work_items'] = work_snapshot['as_of']
    else:
        data['work_items'] = _unavailable_section(wi_scope)
    if sess_scope not in held:
        data['sessions'] = _unavailable_section(sess_scope)
    elif work_snapshot is None:
        data['sessions'] = _unavailable_section(wi_scope)
    else:
        data['sessions'] = {'available': True, 'links': work_snapshot['links'], 'assignments': work_snapshot['assignments']}
        data['omitted_counts']['links'] = work_snapshot['omitted_links']
        data['omitted_counts']['assignments'] = work_snapshot['omitted_assignments']
        data['as_of']['sessions'] = work_snapshot['as_of']


def _handle_work_item_activity_list(self, args, auth, principal):
    held = auth.scopes.intersection(_ACTIVITY_SCOPES.values())
    if not held:
        raise ScopeError(tuple(_ACTIVITY_SCOPES.values()))
    data = {'consistency': 'best_effort', 'generated_at': datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'), 'limits': {'recent_window_days': args.get('recent_window_days', 7), 'work_items_limit': args.get('work_items_limit', 20), 'conversations_limit': args.get('conversations_limit', 20), 'jobs_per_conversation': args.get('jobs_per_conversation', 3), 'include_terminal_work_items': args.get('include_terminal_work_items', False)}, 'omitted_counts': {'work_items': 0, 'links': 0, 'assignments': 0, 'pr_bindings': 0, 'conversations': 0, 'jobs': 0}, 'truncated': False, 'as_of': {}}
    _populate_activity_work_items(self, principal, held, data)
    conv_scope = _ACTIVITY_SCOPES['conversations']
    if conv_scope in held:
        activity_method = getattr(self._session_ops(), 'list_activity_jobs', None)
        if not callable(activity_method):
            raise SessionOpsError('DEPENDENCY_UNAVAILABLE', 'local ChatGPT activity listing is unavailable')
        jobs_snapshot = self._run_db(lambda: activity_method(tenant_id=principal.tenant_id, principal_id=principal.principal_id, recent_window_days=data['limits']['recent_window_days'], max_conversations=data['limits']['conversations_limit'], max_jobs_per_conversation=data['limits']['jobs_per_conversation']))
        data['conversations'] = {'available': True, 'items': jobs_snapshot['conversations']}
        data['pending_conversation_jobs'] = {'available': True, 'items': jobs_snapshot['pending_conversation_jobs']}
        data['omitted_counts']['conversations'] = jobs_snapshot['omitted_counts']['conversations']
        data['omitted_counts']['jobs'] = jobs_snapshot['omitted_counts']['jobs']
        data['as_of']['conversations'] = jobs_snapshot['as_of']
    else:
        data['conversations'] = _unavailable_section(conv_scope)
        data['pending_conversation_jobs'] = _unavailable_section(conv_scope)
    data['truncated'] = any(count > 0 for count in data['omitted_counts'].values())
    return data


def _resolve_finish_memory_context(self, principal, finish_work_item_id, finish_session_id):
    if self.memory_adapter_command is None:
        return None, None, 'ADAPTER_UNAVAILABLE'
    if finish_session_id is None:
        try:
            candidates = list(self._run_db(lambda: self.store.list_sessions(principal, finish_work_item_id, include_unlinked=False, page_size=2)))
            if len(candidates) != 1:
                return None, None, 'SCOPE_VIOLATION'
            finish_session_id = candidates[0].session_id
        except (OSError, ValueError):
            return None, None, 'SCOPE_VIOLATION'
    if not isinstance(finish_session_id, str) or not finish_session_id.strip():
        return None, None, 'SCOPE_VIOLATION'
    try:
        active_link = self._run_db(lambda: self.store.get_active_link(principal, finish_session_id))
        if active_link is None or active_link.work_item_id != finish_work_item_id:
            return None, None, 'SCOPE_VIOLATION'
        return finish_session_id, self._memory_capability_snapshot(principal, active_link, scope='write'), None
    except (OSError, ValueError):
        return None, None, 'SCOPE_VIOLATION'


def _persist_finish_memory_receipt(self, finish_work_item_id, finish_status, result, mem_session_id, mem_cap, degraded_code):
    if degraded_code is not None:
        return {'stored': False, 'degraded': True, 'code': degraded_code, 'message': _DEGRADED_FINISH_MSG}
    from src.session_ops.memory_adapter_client import MemoryAdapterError, MemoryProvenance
    try:
        updated_at = result.updated_at
        if not isinstance(updated_at, str) or not updated_at or len(updated_at) > 64 or not (updated_at.endswith('Z') or updated_at.endswith('+00:00')):
            raise ValueError('WorkItem updated_at is not bounded RFC3339 UTC')
        evidence_content = 'work_item_id=' + finish_work_item_id + '\nstatus=' + finish_status + '\nupdated_at=' + updated_at
        evidence_source_id = 'work-item-finish:' + finish_work_item_id + ':' + finish_status + ':' + updated_at
        provenance = MemoryProvenance(source_type='execution_result', source_id=evidence_source_id, captured_at=updated_at)
        receipt = self._store_memory(work_item_id=finish_work_item_id, session_id=mem_session_id, content=evidence_content, provenance=provenance, capability_snapshot=mem_cap)
        return {'stored': True, 'memory_id': receipt.memory_id}
    except MemoryAdapterError as exc:
        adapter_code = exc.code if exc.code in _FINISH_ADAPTER_CODES else 'UNKNOWN_ERROR_CODE'
        return {'stored': False, 'degraded': True, 'code': adapter_code, 'message': _DEGRADED_FINISH_MSG}
    except (OSError, ValueError):
        return {'stored': False, 'degraded': True, 'code': 'ADAPTER_UNAVAILABLE', 'message': _DEGRADED_FINISH_MSG}


def _handle_work_item_finish(self, args, principal, request_id, request_session_id):
    wi_id, status = args['work_item_id'], args['status']
    mem_session_id, mem_cap, degraded_code = _resolve_finish_memory_context(self, principal, wi_id, args.get('session_id') or request_session_id)
    result = self._run_db(lambda: self.store.finish_work_item(principal, wi_id, status, request_id=request_id, idempotency_key=args['idempotency_key']), mutation=True)
    data = _facade_attr('_record_dict', _record_dict)(result)
    data['memory_receipt'] = _persist_finish_memory_receipt(self, wi_id, status, result, mem_session_id, mem_cap, degraded_code)
    return data
