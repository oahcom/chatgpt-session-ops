"""Backward-compatible memory adapter API facade."""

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
from src.session_ops.memory_adapter_protocol import (
    CLIENT_OPERATIONS_BY_VERSION,
    CONTRACT_OPERATIONS_BY_VERSION,
    CONTRACT_VERSION,
    CONTRACT_VERSION_V02,
    KNOWN_ERROR_CODES,
    MAX_CONTENT_BYTES,
    MAX_CONTRACT_VERSION_BYTES,
    MAX_JSON_DEPTH,
    MAX_METADATA_PROPERTIES,
    MAX_QUERY_BYTES,
    MAX_REQUEST_BYTES,
    MAX_REQUEST_ID_BYTES,
    MAX_RESULTS,
    MAX_STDERR_BYTES,
    MAX_STDOUT_BYTES,
    MemoryAdapterError,
    MemoryProvenance,
    PROVENANCE_SOURCE_TYPES,
    RESERVED_METADATA_KEY,
    RetrieveResult,
    RetrievedMemory,
    StoreStatusResult,
    StoredMemory,
    UNKNOWN_ERROR_CODE,
    _RFC3339_UTC,
    _RUST_UNICODE_WHITESPACE,
    _STDERR_LIMIT,
    _bounded,
    _compute_payload_digest,
    _encode_json_bounded,
    _is_blank_text,
    _is_finite_unit_interval,
    _reject_json_constant,
    _utf8_size_bounded,
    _valid_nonempty_text,
    _valid_utc_timestamp,
    _valid_work_item_id,
)
from src.session_ops.memory_adapter_process import (
    _run_bounded_process,
    _run_bounded_process_posix,
    build_memory_adapter_client,
    load_capability_key_file,
    parse_capability_key_hex,
    resolve_memory_capability_enabled,
)
from src.session_ops.memory_adapter_ops import (
    MemoryAdapterClient,
)

__all__ = [
    'Any',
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
    'MemoryAdapterClient',
    'MemoryAdapterError',
    'MemoryProvenance',
    'PROVENANCE_SOURCE_TYPES',
    'RESERVED_METADATA_KEY',
    'RetrieveResult',
    'RetrievedMemory',
    'Sequence',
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
    '_run_bounded_process',
    '_run_bounded_process_posix',
    '_utf8_size_bounded',
    '_valid_nonempty_text',
    '_valid_utc_timestamp',
    '_valid_work_item_id',
    'annotations',
    'build_memory_adapter_client',
    'dataclass',
    'datetime',
    'hashlib',
    'json',
    'math',
    'os',
    're',
    'load_capability_key_file',
    'parse_capability_key_hex',
    'resolve_memory_capability_enabled',
    'selectors',
    'signal',
    'subprocess',
    'time',
    'timedelta',
    'uuid',
]
