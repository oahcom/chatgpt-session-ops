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


def _facade_attr(name, default):
    import sys
    facade = sys.modules.get('src.session_ops.mcp_server')
    if facade is None:
        return default
    return getattr(facade, name, default)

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
MCP_SERVER_NAME = 'chatgpt-session-ops'
MCP_SERVER_VERSION = '0.1.0'

def build_mcp_server_instructions(*, available_tools: Collection[str]) -> str:
    tools = frozenset(available_tools)
    sections = ['Use the three built-in tools according to actual authorization and availability: GitHub first for repository, code, PR and CI inspection; Server MCP (Rmc) only when server runtime, files or logs are required because an Rmc operation may block for a long time; and so-mcp for ChatGPT sessions, WorkItems and cross-session context. Do not assume a tool is authorized merely because it exists.', 'For unpushed pre-push changes, inline the diff instead of asking GitHub to inspect an older remote branch. Redact credentials, tokens, personal data and other secrets before sharing; keep the inline diff at or below 32,768 characters.', "chatgpt.session.list is only an ownership index; it does not prove that the recorded account is healthy. If listing or lookup fails, fall back to creating a new session. Reuse a same-task session only after confirming it is suitable. An independent final reviewer must be explicitly assigned an account different from the author's account; do not rely on account='auto', which can select the same account. chatgpt.session.send is pinned to the existing session's account and cannot migrate that conversation to another account.", 'Every chatgpt.session.create and chatgpt.session.send requires a persisted UUIDv4 idempotency_key. Stateless HTTP clients must pass it explicitly; there is no request-ID-derived fallback in stateless mode. Reuse the key only for retries with identical parameters. Stateful connections retain their legacy same-connection fallback. On CONFLICT, retry unchanged parameters with the original key; changed parameters require a new key.', 'For formal WorkItem delivery use work_item.create -> work_item.spec.create -> session.link -> ']
    if 'work_item.pr.bind' in tools:
        sections[-1] += 'work_item.pr.bind -> '
    sections[-1] += 'work_item.accept -> work_item.finish. session.link '
    sections[-1] += 'requires a verified attempt_id. Keep worker and independent reviewer roles separate and retain acceptance evidence and session.context provenance.'
    sections.append("Whenever dispatching a task or review through chatgpt.session.send or any enabled prompt-delivery tool, the caller MUST put this reminder at the very top of the prompt: remote ChatGPT must first inspect ALL_TOOLS and directly use its available GitHub MCP, remote VM/Node MCP, and session orchestration MCP to read repository source, PR and CI state, and run relevant verification on the remote node. Never assume remote ChatGPT has no tools or ask a human to manually transfer large files. MCP server instructions apply only to the caller; remote ChatGPT does not automatically receive the caller's MCP connection instructions.")
    if 'work_item.submit' in tools:
        sections.append('For an existing linked WorkItem conversation, work_item.submit is available for its Attempt-aware submission path.')
    sections.append('For lightweight or general delegation, one-off reviews and quick questions, use the independent chatgpt.session.create/list/send tools, followed by chatgpt.job.wait and chatgpt.session.read.')
    sections.append('For asynchronous ChatGPT work, create/send returns a job_id. Use chatgpt.job.wait (usually timeout_seconds=30..60 and include_reply=false); continue timed-out waits with wait_cursor. No push wakeup: the server never notifies or wakes you after your turn ends. Never stop early saying a job is running or that you will follow up later. Use timeout_seconds=60 and whenever timed_out=true immediately continue chatgpt.job.wait in the same turn with the returned wait_cursor, without a retry-count limit, until the job reaches a terminal state. Do not voluntarily abandon a running job or end the turn while it remains pending. Only if the host/session forcibly interrupts the turn or an unrecoverable error prevents further waiting, report job_id and conversation_id and include exactly one chatgpt.job.get diagnostic. Do not busy-poll chatgpt.job.get: use it for one status/error diagnostic. Read the latest full message with chatgpt.session.read(conversation_id, limit=1); use after_message_id for incremental messages. For a long single message, continue lossless content pagination with content_offset and next_content_offset. content_offset > 0 requires limit=1 and message_id; message_id locks pagination to the same message while new messages may arrive. total_chars reports the full message length.')
    recovery_tools = []
    if 'work_item.activity.list' in tools:
        recovery_tools.append('work_item.activity.list')
    if 'chatgpt.session.list' in tools:
        recovery_tools.append('chatgpt.session.list')
    if recovery_tools:
        sections.append('Reconnect and auth reload recovery: submitted jobs remain durable server-side across MCP reconnects or OAuth re-authentication. Prefer work_item.activity.list to recover job_id; then use chatgpt.session.list and chatgpt.session.read to verify the reply. Resume waiting on the existing job_id and never resend with a new idempotency_key. A timeout, MCP reconnect, or auth reload does not change Job state or resubmit the remote POST.')
    sections.append('The structured MCP response envelope is limited to 62 KiB (63,488 bytes). Keep replies concise; use content_offset to continue reading a message that was content-truncated.')
    if {'chatgpt.events.list', 'chatgpt.events.ack'}.issubset(tools):
        sections.append('Use chatgpt.events.list/ack for event outbox consumption and delivery acknowledgement; it does not push or wake an idle AI turn and is not a substitute for chatgpt.job.wait.')
    return '\n\n'.join(sections)
MCP_SERVER_INSTRUCTIONS = build_mcp_server_instructions(available_tools={'work_item.submit', 'work_item.pr.bind', 'work_item.activity.list', 'chatgpt.session.list', 'chatgpt.events.list', 'chatgpt.events.ack'})

def _object_schema(properties: Dict[str, Dict[str, Any]], required: Sequence[str]=()) -> Dict[str, Any]:
    return {'$schema': 'https://json-schema.org/draft/2020-12/schema', 'type': 'object', 'properties': properties, 'required': list(required), 'additionalProperties': False}
_ID = {'type': 'string', 'minLength': 1}
_WORK_ITEM_ID = {'type': 'string', 'pattern': '^wi_[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'}
_ATTEMPT_ID = {'type': 'string', 'pattern': '^att_[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'}
_SESSION_ID = {'type': 'string', 'pattern': '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'}
_LINK_ID = {'type': 'string', 'pattern': '^sl_[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'}
_ASSIGNMENT_ID = {'type': 'string', 'pattern': '^asg_[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'}
_SHA256_HEX = {'type': 'string', 'pattern': '^[0-9a-f]{64}$'}
_GIT_SHA = {'type': 'string', 'pattern': '^[0-9a-f]{40}$'}
_PAGE_SIZE = {'type': 'integer', 'minimum': MIN_PAGE_SIZE, 'maximum': MAX_PAGE_SIZE, 'default': DEFAULT_PAGE_SIZE}
_CURSOR = {'type': 'string', 'maxLength': MAX_CURSOR_CHARS}
_STATUS = {'type': 'string', 'enum': ['active', 'paused', 'completed', 'cancelled']}
_MUTABLE_WORK_ITEM_STATUS = {'type': 'string', 'enum': ['active', 'paused']}
_GRANT_SCOPE = {'type': 'string', 'enum': ['read', 'write']}
_ACCOUNT = {'type': 'string', 'pattern': '^(?:auto|acct[1-9][0-9]*)$', 'default': 'auto'}
_JOB_ID = {'type': 'string', 'pattern': '^cgj_[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'}
_PROMPT = {'type': 'string', 'minLength': 1, 'maxLength': 32768}
_MESSAGE_ID = {'type': 'string', 'minLength': 1, 'maxLength': 256}
_READ_LIMIT = {'type': 'integer', 'minimum': 1, 'maximum': 50, 'default': 20}
_IDEMPOTENCY_KEY = {'type': 'string', 'pattern': '^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'}
TOOL_SCHEMAS = {'work_item.submit': _object_schema({'work_item_id': _WORK_ITEM_ID, 'session_id': _SESSION_ID, 'prompt': _PROMPT, 'account': _ACCOUNT, 'idempotency_key': _IDEMPOTENCY_KEY}, ('work_item_id', 'session_id', 'prompt', 'idempotency_key')), 'work_item.create': _object_schema({'repository_full_name': {'type': 'string', 'pattern': '^[A-Za-z0-9][A-Za-z0-9.-]*/[A-Za-z0-9][A-Za-z0-9.-]*$', 'maxLength': 201}, 'issue_number': {'type': 'integer', 'minimum': 1, 'maximum': 2147483647}, 'issue_url': {'type': 'string', 'pattern': '^https://github\\.com/[A-Za-z0-9][A-Za-z0-9.-]*/[A-Za-z0-9][A-Za-z0-9.-]*/issues/[1-9][0-9]*$', 'maxLength': 512}, 'kind': {'type': 'string', 'enum': ['development', 'operational'], 'default': 'development'}, 'title': {'type': 'string', 'minLength': 1, 'maxLength': 120}, 'summary': {'type': 'string', 'minLength': 1, 'maxLength': 500}, 'idempotency_key': _IDEMPOTENCY_KEY}, ('idempotency_key',)), 'work_item.get': _object_schema({'work_item_id': _WORK_ITEM_ID}, ('work_item_id',)), 'work_item.list': _object_schema({'status': _STATUS, 'page_size': _PAGE_SIZE, 'cursor': _CURSOR}), 'work_item.activity.list': _object_schema({'recent_window_days': {'type': 'integer', 'minimum': 1, 'maximum': 30, 'default': 7}, 'work_items_limit': {'type': 'integer', 'minimum': 1, 'maximum': 50, 'default': 20}, 'conversations_limit': {'type': 'integer', 'minimum': 1, 'maximum': 50, 'default': 20}, 'jobs_per_conversation': {'type': 'integer', 'minimum': 1, 'maximum': 10, 'default': 3}, 'include_terminal_work_items': {'type': 'boolean', 'default': False}}), 'work_item.update': _object_schema({'work_item_id': _WORK_ITEM_ID, 'status': _MUTABLE_WORK_ITEM_STATUS, 'title': {'type': 'string', 'minLength': 1, 'maxLength': 120}, 'summary': {'type': 'string', 'minLength': 1, 'maxLength': 500}, 'expected_updated_at': _ID, 'idempotency_key': _IDEMPOTENCY_KEY}, ('work_item_id', 'idempotency_key')), 'work_item.pr.bind': _object_schema({'work_item_id': _WORK_ITEM_ID, 'repository_full_name': {'type': 'string', 'minLength': 3, 'maxLength': 255, 'pattern': '^[^/\\s]+/[^/\\s]+$'}, 'pull_request_number': {'type': 'integer', 'minimum': 1}, 'idempotency_key': _IDEMPOTENCY_KEY}, ('work_item_id', 'repository_full_name', 'pull_request_number', 'idempotency_key')), 'work_item.finish': _object_schema({'work_item_id': _WORK_ITEM_ID, 'session_id': _SESSION_ID, 'status': {'type': 'string', 'enum': ['completed', 'cancelled']}, 'idempotency_key': _IDEMPOTENCY_KEY}, ('work_item_id', 'status', 'idempotency_key')), 'work_item.spec.create': _object_schema({'work_item_id': _WORK_ITEM_ID, 'objective': {'type': 'string', 'minLength': 1}, 'scope': {'type': 'string', 'minLength': 1}, 'non_goals': {'type': 'array', 'items': {'type': 'string'}}, 'acceptance_criteria': {'type': 'array', 'items': {'type': 'string', 'minLength': 1}, 'minItems': 1}, 'priority': {'type': 'string', 'enum': ['p0', 'p1', 'p2', 'p3']}, 'dependency_work_item_ids': {'type': 'array', 'items': _WORK_ITEM_ID, 'maxItems': 64, 'uniqueItems': True}, 'schema_version': {'type': 'integer', 'minimum': 1, 'default': 1}, 'source_issue_updated_at': {'type': 'string', 'minLength': 1, 'maxLength': 64}, 'source_issue_digest': _SHA256_HEX, 'knowledge_commit': {'type': 'string', 'minLength': 1}, 'knowledge_digest': _SHA256_HEX, 'idempotency_key': _IDEMPOTENCY_KEY}, ('work_item_id', 'objective', 'scope', 'non_goals', 'acceptance_criteria', 'priority', 'knowledge_commit', 'knowledge_digest', 'idempotency_key')), 'work_item.spec.get': _object_schema({'work_item_id': _WORK_ITEM_ID, 'spec_version': {'type': 'integer', 'minimum': 1}}, ('work_item_id',)), 'work_item.accept': _object_schema({'work_item_id': _WORK_ITEM_ID, 'spec_version': {'type': 'integer', 'minimum': 1}, 'worker_assignment_id': _ASSIGNMENT_ID, 'reviewer_assignment_id': _ASSIGNMENT_ID, 'accepted_head_sha': _GIT_SHA, 'evidence_refs': {'type': 'array', 'items': {'type': 'string', 'minLength': 1}, 'minItems': 1, 'maxItems': 64}, 'expected_updated_at': _ID, 'idempotency_key': _IDEMPOTENCY_KEY}, ('work_item_id', 'spec_version', 'worker_assignment_id', 'reviewer_assignment_id', 'accepted_head_sha', 'evidence_refs', 'expected_updated_at', 'idempotency_key')), 'work_item.grant': _object_schema({'work_item_id': _WORK_ITEM_ID, 'target_principal_id': _ID, 'scope': _GRANT_SCOPE, 'idempotency_key': _IDEMPOTENCY_KEY}, ('work_item_id', 'target_principal_id', 'scope', 'idempotency_key')), 'work_item.revoke': _object_schema({'work_item_id': _WORK_ITEM_ID, 'target_principal_id': _ID, 'scope': _GRANT_SCOPE, 'idempotency_key': _IDEMPOTENCY_KEY}, ('work_item_id', 'target_principal_id', 'scope', 'idempotency_key')), 'session.link': _object_schema({'session_id': _SESSION_ID, 'work_item_id': _WORK_ITEM_ID, 'attempt_id': _ATTEMPT_ID, 'idempotency_key': _IDEMPOTENCY_KEY}, ('session_id', 'work_item_id', 'attempt_id', 'idempotency_key')), 'session.unlink': _object_schema({'session_id': _SESSION_ID, 'expected_link_id': _LINK_ID, 'idempotency_key': _IDEMPOTENCY_KEY}, ('session_id', 'expected_link_id', 'idempotency_key')), 'session.list': _object_schema({'work_item_id': _WORK_ITEM_ID, 'include_unlinked': {'type': 'boolean', 'default': False}, 'page_size': _PAGE_SIZE, 'cursor': _CURSOR}, ('work_item_id',)), 'session.context': _object_schema({'session_id': _SESSION_ID, 'query': {'type': 'string', 'minLength': 1, 'maxLength': MAX_QUERY_CHARS}, 'limit': {'type': 'integer', 'minimum': 1, 'maximum': MAX_CONTEXT_ENTRIES, 'default': MAX_CONTEXT_ENTRIES}}, ('session_id', 'query')), 'session.deliverability': _object_schema({'session_id': _SESSION_ID}, ('session_id',)), 'session.rotation.get': _object_schema({'rotation_id': _IDEMPOTENCY_KEY}, ('rotation_id',)), 'chatgpt.session.create': _object_schema({'account': _ACCOUNT, 'idempotency_key': _IDEMPOTENCY_KEY, 'work_item_id': _WORK_ITEM_ID, 'repository': {'type': 'string', 'pattern': '^[A-Za-z0-9][A-Za-z0-9.-]*/[A-Za-z0-9][A-Za-z0-9.-]*$', 'maxLength': 201}}), 'chatgpt.session.list': _object_schema({'page_size': _PAGE_SIZE, 'cursor': _CURSOR}), 'chatgpt.session.send': _object_schema({'conversation_id': _SESSION_ID, 'prompt': _PROMPT, 'account': _ACCOUNT, 'idempotency_key': _IDEMPOTENCY_KEY}, ('conversation_id', 'prompt')), 'chatgpt.job.get': _object_schema({'job_id': _JOB_ID}, ('job_id',)), 'chatgpt.job.wait': {**_object_schema({'job_id': _JOB_ID, 'job_ids': {'type': 'array', 'items': _JOB_ID, 'minItems': 1, 'maxItems': 16, 'uniqueItems': True}, 'timeout_seconds': {'type': 'integer', 'minimum': 1, 'maximum': 240, 'default': 180}, 'wait_mode': {'type': 'string', 'enum': ['all', 'any'], 'default': 'all'}, 'include_reply': {'type': 'boolean', 'default': True}, 'wait_cursor': {'type': 'string', 'minLength': 1, 'maxLength': 4096, 'pattern': '^[A-Za-z0-9_-]+$'}}), 'oneOf': [{'required': ['job_id']}, {'required': ['job_ids']}]}, 'chatgpt.session.read': _object_schema({'conversation_id': _SESSION_ID, 'after_message_id': _MESSAGE_ID, 'message_id': _MESSAGE_ID, 'limit': _READ_LIMIT, 'content_offset': {'type': 'integer', 'minimum': 0, 'default': 0}}, ('conversation_id',)), 'chatgpt.events.list': _object_schema({'page_size': _PAGE_SIZE, 'cursor': {'type': 'string', 'minLength': 1, 'maxLength': 2048, 'pattern': '^[A-Za-z0-9_-]+$'}, 'name': {'type': 'string', 'minLength': 1, 'maxLength': 128}, 'job_id': {'type': 'string', 'minLength': 1, 'maxLength': 128}, 'work_item_id': {'type': 'string', 'minLength': 1, 'maxLength': 128}, 'status': {'type': 'string', 'enum': ['pending', 'sending', 'delivered', 'failed']}, 'after_created_at': {'type': 'number', 'minimum': 0}}), 'chatgpt.events.ack': _object_schema({'event_id': {'type': 'string', 'minLength': 1, 'maxLength': 128}, 'subscription_id': {'type': 'string', 'minLength': 1, 'maxLength': 128}, 'outcome': {'type': 'string', 'enum': ['delivered', 'failed']}, 'idempotency_key': _IDEMPOTENCY_KEY}, ('event_id', 'outcome', 'idempotency_key'))}
_DB_MUTATION_TOOLS = frozenset({'work_item.create', 'work_item.update', 'work_item.pr.bind', 'work_item.finish', 'work_item.spec.create', 'work_item.accept', 'work_item.grant', 'work_item.revoke', 'session.link', 'session.unlink'})
TOOL_DESCRIPTIONS = {'work_item.submit': 'Submit a prompt to the existing owner-bound conversation for a visible WorkItem. The authenticated principal and tenant are derived from the MCP token; caller-supplied identity fields and unlinked conversations are rejected. This creates a durable Attempt and Job but sends no completion push. Wait on job_id; after reconnect recover it with work_item.activity.list, then use chatgpt.job.wait and chatgpt.session.list/read to verify the reply. Reuse the same UUIDv4 idempotency_key only for retries.', 'work_item.create': 'Create a WorkItem owned by the authenticated principal for formal multi-step delivery; follow with work_item.spec.create and session.link. Pass a stable UUIDv4 idempotency_key and reuse it across retries and MCP sessions.', 'work_item.get': 'Get a WorkItem visible to the authenticated principal; inspect its specification, linked sessions and activity before continuing its workflow.', 'work_item.list': 'List visible WorkItems using keyset pagination; use this first to find and resume an existing item rather than creating a duplicate.', 'work_item.activity.list': 'Read a best-effort, tenant- and principal-scoped activity snapshot. Sections are independently authorized by existing read scopes. This is a local read-only operation and makes no upstream ChatGPT API calls.', 'work_item.update': 'Update a non-terminal WorkItem status with optional optimistic concurrency; use for workflow progress and prefer work_item.accept for recording formal acceptance. Pass a stable UUIDv4 idempotency_key and reuse it across retries and MCP sessions.', 'work_item.pr.bind': 'Bind a GitHub pull request explicitly to a non-terminal WorkItem after the PR exists; a pull request can be bound to only one WorkItem. Reuse the same UUIDv4 idempotency_key for retries.', 'work_item.finish': 'Complete or cancel a WorkItem as its immutable owner after acceptance; terminal state, session unlink, and completion event are atomic. Stateless clients may omit session_id: the server resolves the sole active session link visible to the principal for that WorkItem and uses its session_id for Memory Adapter evidence. Zero or multiple active links fail closed with SCOPE_VIOLATION degradation; an explicit session_id (or stateful request session) is also supported. Pass a stable UUIDv4 idempotency_key and reuse it across retries and MCP sessions.', 'work_item.spec.create': 'Create the immutable, versioned specification for a formal WorkItem before assigning sessions; include objective, scope, non-goals, acceptance criteria, dependencies and required knowledge provenance. Pass a stable UUIDv4 idempotency_key.', 'work_item.spec.get': 'Retrieve a WorkItem specification by work_item_id and optional spec_version. Omit spec_version to retrieve the current specification.', 'work_item.accept': 'Record immutable acceptance after independent review, using distinct worker and reviewer assignments, an accepted Git commit SHA, evidence references and expected updated_at. Pass a stable UUIDv4 idempotency_key; follow with work_item.finish.', 'work_item.grant': 'Grant a same-tenant principal read or write access. Pass a stable UUIDv4 idempotency_key and reuse it across retries and MCP sessions.', 'work_item.revoke': 'Revoke a same-tenant principal read or write access. Pass a stable UUIDv4 idempotency_key and reuse it across retries and MCP sessions.', 'session.link': 'Link a confirmed worker or reviewer session to a visible WorkItem using its verified attempt_id; use after creating the WorkItem specification. Pass a stable UUIDv4 idempotency_key and reuse it across retries and MCP sessions.', 'session.unlink': 'Unlink only the exact active link returned by session.list. expected_link_id is mandatory to prevent a stale unlink from removing a newer link. Pass a stable UUIDv4 idempotency_key and reuse it across retries and MCP sessions.', 'session.list': 'List sessions linked to a visible WorkItem; inspect existing links before creating or linking another session.', 'session.context': 'Retrieve memory only through the authorized active session link; use to restore relevant cross-session WorkItem context before continuing.', 'session.deliverability': "Check whether a session is active, retired, or unknown. Unknown results do not disclose another WorkItem's ownership.", 'session.rotation.get': 'Get a session rotation run only when the authenticated principal owns its WorkItem.', 'chatgpt.session.create': 'Create a remote session only for context isolation or a distinct role; otherwise reuse a healthy session. Stateless HTTP requires an explicit UUIDv4 idempotency_key, reused only for retries of this create. Completion is not pushed: wait on job_id. After reconnect/auth reload, recover job_id with work_item.activity.list or chatgpt.session.list, resume the existing job, and verify with chatgpt.session.read.', 'chatgpt.session.list': 'List remote ChatGPT sessions owned by the authenticated principal; call before creating a session to find a healthy same-task session to reuse.', 'chatgpt.session.send': 'Queue a prompt and return a durable job_id; success is persistence, not a reply. Stateless HTTP requires an explicit UUIDv4 idempotency_key, reused only for retries of this send. No completion push occurs: wait on job_id, then use chatgpt.session.read. After reconnect/auth reload, recover job_id via work_item.activity.list or chatgpt.session.list and resume waiting; do not resend.', 'chatgpt.job.get': 'Get one status or error diagnostic for a queued ChatGPT job; prefer chatgpt.job.wait for waiting rather than repeatedly polling this tool.', 'chatgpt.job.wait': "Block until one or more ChatGPT jobs reach terminal states (succeeded or failed). Accepts exactly one of job_id or job_ids (1..16 unique jobs). wait_mode='all' waits for all jobs; wait_mode='any' returns when any job finishes. Recommended after session.send/create: use timeout_seconds=30..60 and include_reply=false; timeout_seconds defaults to 180 (max 240). When include_reply is true, succeeded jobs include latest_reply (up to 24576 UTF-8 bytes for one job; multi-job replies share a 32768-byte budget). The server cannot wake you after your turn ends: when timed_out is true, pass the returned wait_cursor and keep waiting in the same turn instead of stopping early. A timeout, MCP reconnect, or auth reload does not change Job state or resubmit the remote POST.", 'chatgpt.session.read': 'Read harvested messages from a remote ChatGPT session owned by the authenticated principal. After job.wait reports completion, use limit=1 for the latest reply or after_message_id for incremental retrieval. content_offset is a zero-based Unicode character offset within each message; content_offset > 0 requires limit=1 and message_id; message_id locks pagination to one message across concurrent writes. total_chars reports the full message length; when content_truncated is true, resume at next_content_offset.', 'chatgpt.events.list': "Read the authenticated principal's event outbox and per-subscription delivery snapshots. Supports page_size 1..50, an opaque tenant/principal-bound cursor, and optional name, job_id, work_item_id, status, and after_created_at filters. The cursor is valid only with the same caller and filters. is_dead_letter is true exactly when delivery_status is failed. Events without subscriptions are returned with subscription_id and delivery_status null. This tool is read-only. Available only when events_store is configured. Does not push or wake an idle AI turn. Use for event-driven outbox consumption, not as a substitute for chatgpt.job.wait.", 'chatgpt.events.ack': 'Acknowledge an existing event delivery as delivered or failed. subscription_id selects one delivery; when omitted, all current deliveries for the event are acknowledged atomically. Reuse the same UUIDv4 idempotency_key for retries of the same event, subscription selection, and outcome. Idempotency is recorded per event delivery. A conflicting acknowledgement, stale dispatcher lease, or generation change returns CONFLICT. Acknowledgement only changes event_deliveries to delivered or failed; it never changes event_outbox, deletes events, or resends callbacks. No create, update, delete, redeliver, or subscription-management tools are exposed through this interface. Use for event-driven delivery acknowledgement, not as a substitute for chatgpt.job.wait.'}
_ERROR_MESSAGES = {'INVALID_ARGUMENT': 'invalid arguments', 'UNAUTHENTICATED': 'authentication failed', 'PERMISSION_DENIED': 'insufficient permission', 'NOT_FOUND': 'resource is not available', 'CONFLICT': 'operation conflicts with the current state', 'OUTCOME_UNKNOWN': 'remote side effect may have occurred; reconcile before retrying', 'INDETERMINATE': 'database mutation may still commit; inspect the same operation before retrying', 'QUARANTINED_SESSION': 'session is not confirmed or is quarantined', 'RESOURCE_EXHAUSTED': 'resource limit exceeded', 'DEPENDENCY_UNAVAILABLE': 'required dependency is unavailable', 'SERVICE_UNAVAILABLE': 'service is temporarily unavailable', 'TIMEOUT': 'operation timed out', 'TERMINAL_VERSION_REGRESSION': 'an older Job terminal event cannot be acknowledged', 'TERMINAL_VERSION_GAP': 'Job terminal event versions are not contiguous', 'INTERNAL': 'internal error', 'OWNERSHIP_PERSIST_FAILED': 'session owner could not be persisted'}
_RETRYABLE = {'INVALID_ARGUMENT': False, 'UNAUTHENTICATED': False, 'PERMISSION_DENIED': False, 'NOT_FOUND': False, 'CONFLICT': False, 'OUTCOME_UNKNOWN': False, 'INDETERMINATE': False, 'QUARANTINED_SESSION': False, 'RESOURCE_EXHAUSTED': True, 'DEPENDENCY_UNAVAILABLE': True, 'SERVICE_UNAVAILABLE': True, 'TIMEOUT': True, 'INTERNAL': False, 'OWNERSHIP_PERSIST_FAILED': False}
READ_ONLY_TOOLS = frozenset({'work_item.get', 'work_item.list', 'work_item.activity.list', 'work_item.spec.get', 'session.list', 'session.context', 'session.deliverability', 'session.rotation.get', 'chatgpt.session.list', 'chatgpt.session.read', 'chatgpt.job.get', 'chatgpt.job.wait', 'chatgpt.events.list'})
TOOL_DESCRIPTIONS['chatgpt.session.send'] += ' Put this reminder at the very top of every prompt: remote ChatGPT must inspect ALL_TOOLS and directly use its available GitHub, remote VM/Node, and session orchestration MCP tools to read source, PR and CI state and verify on the remote node; caller MCP connection instructions are not automatically visible remotely.'
_DEFAULT_PROVIDER = 'gemini' if os.getenv('SO_MCP_DEFAULT_PROVIDER', '').strip().lower() == 'gemini' else 'chatgpt'
_CREATE_PROVIDER = {'type': 'string', 'enum': ['chatgpt', 'gemini'], 'default': _DEFAULT_PROVIDER}
_SEND_PROVIDER = {'type': 'string', 'enum': ['chatgpt', 'gemini']}
TOOL_SCHEMAS['chatgpt.session.create']['properties']['prompt'] = {'type': 'string', 'minLength': 1, 'maxLength': 32768}
TOOL_SCHEMAS['chatgpt.session.create']['properties']['provider'] = _CREATE_PROVIDER
TOOL_SCHEMAS['chatgpt.session.send']['properties']['provider'] = _SEND_PROVIDER
TOOL_DESCRIPTIONS['chatgpt.session.create'] += " Or provider='gemini'."
TOOL_DESCRIPTIONS['chatgpt.session.send'] += " Or provider='gemini'."
