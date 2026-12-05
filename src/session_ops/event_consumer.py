"""Backward-compatible event consumer public and private API facade."""

from __future__ import annotations
import hashlib
import json
import logging
import re
import sqlite3
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Mapping
from src.session_ops.event_consumer_receipts import (
    COMPLETION_PROMPT,
    CONSUMABLE_EVENT_NAMES,
    ConsumerIdentity,
    DEFAULT_CONSUMER_ID,
    EnqueueLocked,
    GITHUB_CHECK_CONCLUSIONS,
    GITHUB_CHECK_PROMPT,
    GITHUB_COALESCING_TABLE,
    GITHUB_REVIEW_PROMPT,
    GITHUB_REVIEW_STATES,
    GITHUB_WAKEUP_CONSUMER_ID,
    RECEIPT_TABLE,
    RETRY_INITIAL_SECONDS,
    RETRY_MAX_SECONDS,
    ReceiptIdentityMismatch,
    _active_session_link,
    _existing_receipt,
    _receipt_dict,
    _row_value,
    _save_receipt,
    _session_owner_matches,
    _work_item_owner_matches,
    consume,
    ensure_receipt_schema,
    logger,
    make_idempotency_key,
)
from src.session_ops.event_consumer_github import (
    _github_coalescing_key,
    _github_prompt,
    consume_github,
)

__all__ = [
    'Any',
    'COMPLETION_PROMPT',
    'CONSUMABLE_EVENT_NAMES',
    'Callable',
    'ConsumerIdentity',
    'DEFAULT_CONSUMER_ID',
    'EnqueueLocked',
    'GITHUB_CHECK_CONCLUSIONS',
    'GITHUB_CHECK_PROMPT',
    'GITHUB_COALESCING_TABLE',
    'GITHUB_REVIEW_PROMPT',
    'GITHUB_REVIEW_STATES',
    'GITHUB_WAKEUP_CONSUMER_ID',
    'Mapping',
    'RECEIPT_TABLE',
    'RETRY_INITIAL_SECONDS',
    'RETRY_MAX_SECONDS',
    'ReceiptIdentityMismatch',
    '_active_session_link',
    '_existing_receipt',
    '_github_coalescing_key',
    '_github_prompt',
    '_receipt_dict',
    '_row_value',
    '_save_receipt',
    '_session_owner_matches',
    '_work_item_owner_matches',
    'annotations',
    'consume',
    'consume_github',
    'dataclass',
    'ensure_receipt_schema',
    'hashlib',
    'json',
    'logger',
    'logging',
    'make_idempotency_key',
    're',
    'sqlite3',
    'time',
    'uuid',
]
