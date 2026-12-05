"""Backward-compatible work item public and private API facade."""

from __future__ import annotations
import re
import os
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
from src.session_ops.github_issue_ref import (
    GitHubIssueRef,
    validate_github_issue_ref,
)
from src.session_ops.sqlite_security import prepare_private_sqlite_path, secure_sqlite_artifacts
from src.session_ops.work_items_schema import (
    ALLOWED_TRANSITIONS,
    CONVERSATION_ID_RE,
    CREATABLE_WORK_ITEM_KINDS,
    DDL,
    DEFAULT_DATABASE_PATH,
    DuplicateGitHubIssueRef,
    InvalidSessionId,
    InvalidTransition,
    InvalidWorkItemId,
    InvalidWorkItemKind,
    STATUSES,
    SessionAlreadyLinked,
    SessionLink,
    TERMINAL_STATUSES,
    WORK_ITEM_ID_PREFIX,
    WORK_ITEM_KINDS,
    WorkItem,
    WorkItemError,
    WorkItemKind,
    WorkItemNotFound,
    WorkItemStatus,
    _normalize_issue_ref,
    _row_to_work_item,
    _utc_now,
    new_work_item_id,
    validate_session_id,
    validate_work_item_id,
    validate_work_item_text,
)
from src.session_ops.work_items_store import (
    WorkItemStore,
)

__all__ = [
    'ALLOWED_TRANSITIONS',
    'CONVERSATION_ID_RE',
    'CREATABLE_WORK_ITEM_KINDS',
    'DDL',
    'DEFAULT_DATABASE_PATH',
    'DuplicateGitHubIssueRef',
    'GitHubIssueRef',
    'InvalidSessionId',
    'InvalidTransition',
    'InvalidWorkItemId',
    'InvalidWorkItemKind',
    'Literal',
    'Path',
    'STATUSES',
    'SessionAlreadyLinked',
    'SessionLink',
    'TERMINAL_STATUSES',
    'WORK_ITEM_ID_PREFIX',
    'WORK_ITEM_KINDS',
    'WorkItem',
    'WorkItemError',
    'WorkItemKind',
    'WorkItemNotFound',
    'WorkItemStatus',
    'WorkItemStore',
    '_normalize_issue_ref',
    '_row_to_work_item',
    '_utc_now',
    'annotations',
    'dataclass',
    'datetime',
    'new_work_item_id',
    'os',
    'prepare_private_sqlite_path',
    're',
    'secure_sqlite_artifacts',
    'sqlite3',
    'timezone',
    'uuid',
    'validate_github_issue_ref',
    'validate_session_id',
    'validate_work_item_id',
    'validate_work_item_text',
]
