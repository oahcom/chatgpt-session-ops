"""Backward-compatible terminal predicate API facade."""

from __future__ import annotations
import hashlib
import json
import sqlite3
from dataclasses import dataclass, replace
from typing import Callable
from src.session_ops.github_issue_ref import GitHubIssueRef
from src.session_ops.terminal_predicate_rules import (
    ACTIONS,
    ACTION_ENUM_PROOF,
    ALLOWED_GATE_TRANSITIONS,
    AbandonCommand,
    AmbiguousTerminalCommand,
    COMMAND_AUTHORITIES,
    EscalationCommand,
    InvalidMergeGateTransition,
    MERGE_REQUEST_ACTION,
    MergeAuthorization,
    MergeGateRecord,
    TerminalEvidence,
    TerminalOutcome,
    _merged_evidence_reason,
    _normalize_repository_full_name,
    _require_epoch,
    _require_issue_number,
    assert_no_merge_action,
    authorize_merge,
    evaluate,
    reject_merge,
)
from src.session_ops.terminal_predicate_reconciler import (
    ExecutionReconcileSweeper,
    ExecutionUnknownReconciler,
    ReconcileResult,
    TERMINAL_DDL,
    initialize_terminal_schema,
    terminal_evidence_digest,
)

__all__ = [
    'ACTIONS',
    'ACTION_ENUM_PROOF',
    'ALLOWED_GATE_TRANSITIONS',
    'AbandonCommand',
    'AmbiguousTerminalCommand',
    'COMMAND_AUTHORITIES',
    'Callable',
    'EscalationCommand',
    'ExecutionReconcileSweeper',
    'ExecutionUnknownReconciler',
    'GitHubIssueRef',
    'InvalidMergeGateTransition',
    'MERGE_REQUEST_ACTION',
    'MergeAuthorization',
    'MergeGateRecord',
    'ReconcileResult',
    'TERMINAL_DDL',
    'TerminalEvidence',
    'TerminalOutcome',
    '_merged_evidence_reason',
    '_normalize_repository_full_name',
    '_require_epoch',
    '_require_issue_number',
    'annotations',
    'assert_no_merge_action',
    'authorize_merge',
    'dataclass',
    'evaluate',
    'hashlib',
    'initialize_terminal_schema',
    'json',
    'reject_merge',
    'replace',
    'sqlite3',
    'terminal_evidence_digest',
]
