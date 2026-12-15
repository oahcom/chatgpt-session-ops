"""Core P0 hardening primitives for oahcom/chatgpt-session-ops (Parts 1, 2 & 3: write_guard, turn_receipt & harvest_sanitizer)."""

from .harvest_sanitizer import (
    DISPLAY_JSX_TAGS,
    DualViewReply,
    HarvestSanitizer,
    SanitizeDecision,
    compute_reply_sha256,
    is_raw_tool_json_payload,
    is_truncated_regression,
    is_truncated_tail_regression,
    strip_display_jsx_tags,
)
from .turn_receipt import (
    ReceiptVerificationResult,
    TurnReceiptVerifier,
    canonicalize_receipt_prompt_text,
    compute_receipt_prompt_sha256,
)
from .write_guard import (
    ACTIVE_JOB_STATUSES,
    DEFAULT_JOBS_TABLE,
    DEFAULT_SEND_OPERATION,
    SendGuardDecision,
    SessionWriteGuard,
    TERMINAL_JOB_STATUSES,
    canonicalize_prompt_text,
    compute_prompt_sha256,
    utc_now_iso,
)

__all__ = [
    "ACTIVE_JOB_STATUSES",
    "DEFAULT_JOBS_TABLE",
    "DEFAULT_SEND_OPERATION",
    "DISPLAY_JSX_TAGS",
    "DualViewReply",
    "HarvestSanitizer",
    "ReceiptVerificationResult",
    "SanitizeDecision",
    "SendGuardDecision",
    "SessionWriteGuard",
    "TERMINAL_JOB_STATUSES",
    "TurnReceiptVerifier",
    "canonicalize_prompt_text",
    "canonicalize_receipt_prompt_text",
    "compute_prompt_sha256",
    "compute_receipt_prompt_sha256",
    "compute_reply_sha256",
    "is_raw_tool_json_payload",
    "is_truncated_regression",
    "is_truncated_tail_regression",
    "strip_display_jsx_tags",
    "utc_now_iso",
]
