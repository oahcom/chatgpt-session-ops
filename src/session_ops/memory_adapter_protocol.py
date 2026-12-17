"""Memory adapter protocol types, constants, and validation."""

from __future__ import annotations
import hashlib
import json
import hashlib
import math
import os
import re
import selectors
import signal
import subprocess
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Sequence


CONTRACT_VERSION = "0.1"
CONTRACT_VERSION_V02 = "0.2"
MAX_CONTRACT_VERSION_BYTES = 16
CONTRACT_OPERATIONS_BY_VERSION: dict[str, frozenset[str]] = {
    "0.1": frozenset({"store", "retrieve"}),
    "0.2": frozenset({"store", "retrieve", "compile_context", "get_store_status"}),
}
CLIENT_OPERATIONS_BY_VERSION: dict[str, frozenset[str]] = {
    "0.1": frozenset({"store", "retrieve"}),
    "0.2": frozenset({"store", "retrieve", "get_store_status"}),
}
UNKNOWN_ERROR_CODE = "UNKNOWN_ERROR_CODE"
KNOWN_ERROR_CODES: frozenset[str] = frozenset(
    {
        "INVALID_REQUEST",
        "UNSUPPORTED_VERSION",
        "INVALID_OPERATION",
        "INVALID_ID",
        "INVALID_SCOPE",
        "SCOPE_VIOLATION",
        "INVALID_CONTENT",
        "INVALID_PROVENANCE",
        "STORAGE_ERROR",
        "SERIALIZATION_ERROR",
        "INTERNAL_ERROR",
        "IDEMPOTENCY_CONFLICT",
        "ADAPTER_UNAVAILABLE",
        "ADAPTER_TIMEOUT",
        "ADAPTER_CRASHED",
        "CAPABILITY_MISSING",
        "CAPABILITY_INVALID",
        "CAPABILITY_KEY_UNAVAILABLE",
        "CAPABILITY_EXPIRED",
        "CAPABILITY_DEPTH_EXCEEDED",
        "CAPABILITY_SCOPE_DENIED",
        "CAPABILITY_OPERATION_DENIED",
        "CAPABILITY_SESSION_DENIED",
        "CAPABILITY_ISSUER_DENIED",
        "CAPABILITY_AUDIENCE_DENIED",
        "CAPABILITY_ROLE_DENIED",
        "VERDICT_SELF_REVIEW_DENIED",
        "MERGE_UNAUTHORIZED",
        "COMPILE_CONTEXT_INVALID",
        "COMPILE_CONTEXT_FAILED",
        "INVALID_TYPED_MEMORY",
        "UNKNOWN_MEMORY_KIND",
        "IDEMPOTENCY_CONFLICT",
        "IDENTITY_CONFLICT",
        "NOT_FOUND",
    }
)
_STDERR_LIMIT = 500
MAX_REQUEST_BYTES = 65_536
MAX_CONTENT_BYTES = 8_192
MAX_QUERY_BYTES = 8_192
MAX_METADATA_PROPERTIES = 128
MAX_RESULTS = 50
MAX_STDOUT_BYTES = 65_536
MAX_STDERR_BYTES = 4_096
MAX_REQUEST_ID_BYTES = 128
MAX_JSON_DEPTH = 64
RESERVED_METADATA_KEY = "_so_contract"
PROVENANCE_SOURCE_TYPES = frozenset(
    {"conversation", "user_instruction", "execution_result", "external_reference"}
)
_RFC3339_UTC = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-5][0-9](?:\.[0-9]{1,9})?(?:Z|\+00:00)$"
)
_RUST_UNICODE_WHITESPACE = (
    " \t\n\r\v\f\u0085\u00a0\u1680\u2000\u2001\u2002\u2003"
    "\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029"
    "\u202f\u205f\u3000"
)
def _utf8_char_size(char: str) -> int:
    codepoint = ord(char)
    if codepoint <= 0x7F:
        return 1
    if codepoint <= 0x7FF:
        return 2
    if 0xD800 <= codepoint <= 0xDFFF:
        raise ValueError("string contains an invalid Unicode surrogate")
    if codepoint <= 0xFFFF:
        return 3
    return 4


def _utf8_size_bounded(value: str, limit: int) -> int:
    """Count UTF-8 bytes without allocating an encoded copy of an oversized string."""
    size = 0
    for char in value:
        size += _utf8_char_size(char)
        if size > limit:
            return size
    return size
def _valid_nonempty_text(value: Any, limit: int) -> bool:
    if not isinstance(value, str) or not value:
        return False
    try:
        size = _utf8_size_bounded(value, limit)
    except ValueError:
        return False
    return size <= limit and not _is_blank_text(value)
def _is_blank_text(value: str) -> bool:
    """Match Rust char::is_whitespace/str::trim, excluding Python's extra C0 set."""
    return not value.strip(_RUST_UNICODE_WHITESPACE)
def _charge_json_budget(budget: list[int], amount: int, limit: int) -> None:
    budget[0] += amount
    if budget[0] > limit:
        raise ValueError("JSON value exceeds the %d-byte limit" % limit)


def _json_scalar_size(item: Any, limit: int) -> int | None:
    if item is None or item is True:
        return 4
    if item is False:
        return 5
    if isinstance(item, str):
        return _utf8_size_bounded(item, limit) + 2
    if isinstance(item, int):
        if item.bit_length() > limit * 4:
            raise ValueError("integer exceeds JSON byte budget")
        return len(str(item))
    if isinstance(item, float):
        if not math.isfinite(item):
            raise ValueError("non-finite numbers are not valid JSON")
        return len(repr(item))
    return None


def _validate_json_dict(
    item: dict[Any, Any], depth: int, budget: list[int], limit: int
) -> None:
    _charge_json_budget(budget, 2, limit)
    for index, (key, child) in enumerate(item.items()):
        if not isinstance(key, str):
            raise TypeError("JSON object keys must be strings")
        if index:
            _charge_json_budget(budget, 1, limit)
        _charge_json_budget(budget, _utf8_size_bounded(key, limit) + 3, limit)
        _validate_json_item(child, depth + 1, budget, limit)


def _validate_json_sequence(
    item: list[Any] | tuple[Any, ...], depth: int, budget: list[int], limit: int
) -> None:
    _charge_json_budget(budget, 2, limit)
    for index, child in enumerate(item):
        if index:
            _charge_json_budget(budget, 1, limit)
        _validate_json_item(child, depth + 1, budget, limit)


def _validate_json_item(
    item: Any, depth: int, budget: list[int], limit: int
) -> None:
    if depth > MAX_JSON_DEPTH:
        raise ValueError("JSON nesting exceeds %d levels" % MAX_JSON_DEPTH)
    scalar_size = _json_scalar_size(item, limit)
    if scalar_size is not None:
        _charge_json_budget(budget, scalar_size, limit)
        return
    if isinstance(item, dict):
        _validate_json_dict(item, depth, budget, limit)
        return
    if isinstance(item, (list, tuple)):
        _validate_json_sequence(item, depth, budget, limit)
        return
    raise TypeError("value of type %s is not JSON serializable" % type(item).__name__)


def _encode_json_bounded(value: Any, limit: int, *, newline: bool = False) -> bytearray:
    """Encode JSON incrementally; reject oversized/deep values before building a frame."""
    _validate_json_item(value, 1, [0], limit)
    encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    output = bytearray()
    total = 0
    suffix = b"\n" if newline else b""
    for chunk in encoder.iterencode(value):
        encoded = chunk.encode("utf-8")
        total += len(encoded)
        if total + len(suffix) > limit:
            raise ValueError("JSON value exceeds the %d-byte limit" % limit)
        output.extend(encoded)
    output.extend(suffix)
    return output
def _valid_work_item_id(value: Any) -> bool:
    if not isinstance(value, str) or len(value) != 39 or not value.startswith("wi_"):
        return False
    try:
        parsed = uuid.UUID(value[3:])
    except (ValueError, AttributeError, TypeError):
        return False
    return parsed.version == 4 and str(parsed) == value[3:]
def _valid_utc_timestamp(value: Any) -> bool:
    if not isinstance(value, str) or not _RFC3339_UTC.fullmatch(value):
        return False
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return False
    return parsed.tzinfo is not None and parsed.utcoffset() == timedelta(0)
def _reject_json_constant(value: str) -> None:
    raise ValueError("non-finite JSON constant %s is not permitted" % value)
def _is_finite_unit_interval(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        number = float(value)
    except (OverflowError, ValueError):
        return False
    return math.isfinite(number) and 0.0 <= number <= 1.0
@dataclass(frozen=True)
class MemoryProvenance:
    source_type: str
    source_id: str
    captured_at: str
def _compute_payload_digest(
    *,
    content: str,
    metadata: dict[str, Any],
    provenance: MemoryProvenance,
    session_id: str,
    work_item_id: str,
) -> str:
    """Return the SHA-256 digest of the canonical v0.2 store payload."""
    canonical_payload = {
        "content": content,
        "metadata": {
            key: value
            for key, value in metadata.items()
            if key != RESERVED_METADATA_KEY
        },
        "provenance": {
            "captured_at": provenance.captured_at,
            "source_id": provenance.source_id,
            "source_type": provenance.source_type,
        },
        "session_id": session_id,
        "work_item_id": work_item_id,
    }

    def normalize(value: Any) -> Any:
        if isinstance(value, dict):
            if any(not isinstance(key, str) for key in value):
                raise TypeError("canonical JSON object keys must be strings")
            return {
                key: normalize(value[key])
                for key in sorted(value, key=lambda item: item.encode("utf-8"))
            }
        if isinstance(value, (list, tuple)):
            return [normalize(item) for item in value]
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError("non-finite numbers are not valid canonical JSON")
        return value

    canonical_bytes = json.dumps(
        normalize(canonical_payload),
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("utf-8")

    return hashlib.sha256(canonical_bytes).hexdigest()
@dataclass(frozen=True)
class StoredMemory:
    memory_id: str
    work_item_id: str
    session_id: str
@dataclass(frozen=True)
class RetrievedMemory:
    memory_id: str
    work_item_id: str
    session_id: str
    content: str
    provenance: dict[str, Any]
    created_at: str
    score: float
@dataclass(frozen=True)
class RetrieveResult:
    entries: tuple[RetrievedMemory, ...]
@dataclass(frozen=True)
class StoreStatusResult:
    status: str
    memory_id: str | None = None
    operation_type: str | None = None
    payload_digest: str | None = None
class MemoryAdapterError(Exception):
    def __init__(
        self,
        code: str,
        request_id: str | None,
        message: str,
        raw_code: Any = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.request_id = request_id
        self.message = message
        self.raw_code = raw_code
def _bounded(text: str | None) -> str:
    if not text:
        return ""
    text = text.strip()
    if len(text) <= _STDERR_LIMIT:
        return text
    return text[-_STDERR_LIMIT:]

__all__ = [
    'CLIENT_OPERATIONS_BY_VERSION',
    'CONTRACT_OPERATIONS_BY_VERSION',
    'CONTRACT_VERSION',
    'CONTRACT_VERSION_V02',
    'KNOWN_ERROR_CODES',
    'MAX_CONTENT_BYTES',
    'MAX_CONTRACT_VERSION_BYTES',
    'MAX_JSON_DEPTH',
    'MAX_METADATA_PROPERTIES',
    'MAX_QUERY_BYTES',
    'MAX_REQUEST_BYTES',
    'MAX_REQUEST_ID_BYTES',
    'MAX_RESULTS',
    'MAX_STDERR_BYTES',
    'MAX_STDOUT_BYTES',
    'MemoryAdapterError',
    'MemoryProvenance',
    'PROVENANCE_SOURCE_TYPES',
    'RESERVED_METADATA_KEY',
    'RetrieveResult',
    'RetrievedMemory',
    'StoreStatusResult',
    'StoredMemory',
    'UNKNOWN_ERROR_CODE',
    '_RFC3339_UTC',
    '_RUST_UNICODE_WHITESPACE',
    '_STDERR_LIMIT',
    '_bounded',
    '_compute_payload_digest',
    '_encode_json_bounded',
    '_is_blank_text',
    '_is_finite_unit_interval',
    '_reject_json_constant',
    '_utf8_size_bounded',
    '_valid_nonempty_text',
    '_valid_utc_timestamp',
    '_valid_work_item_id',
]
