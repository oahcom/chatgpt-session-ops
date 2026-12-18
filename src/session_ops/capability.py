"""MA-CAPABILITY-V1 signing and verification.

This module implements the byte-level wire contract shared with MA.

Security boundary:
    issue_capability() accepts an authority snapshot produced by the
    authenticated SO authority layer. It must never be called with
    caller-controlled identity or scope fields.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import struct
import time
import uuid

from dataclasses import dataclass
from typing import Any, Mapping


SIGNING_DOMAIN = b"MA-CAPABILITY-V1\x00"

EXPECTED_ISSUER = "SO"
EXPECTED_AUDIENCE = "ma.memory-adapter"

DEFAULT_TTL_SECONDS = 300
MAX_TTL_SECONDS = 900
MIN_TTL_SECONDS = 1

MAX_SPAWN_DEPTH = 0

ALLOWED_ROLES = ("Worker", "Reviewer")
ALLOWED_OPERATIONS = ("memory.store", "memory.retrieve", "memory.retrieve_cross_session")

KEY_MIN_BYTES = 32


class CapabilityError(ValueError):
    """Capability failure with an MA-compatible error code."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class CapabilityAuthoritySnapshot:
    """Internal authority result; never deserialize this from MCP JSON."""

    principal_id: str
    tenant_id: str
    work_item_id: str
    session_id: str
    scope: str
    session_link_active: bool
    pre_link_session_create: bool = False


def _put_bytes(output: bytearray, value: bytes) -> None:
    output.extend(struct.pack(">Q", len(value)))
    output.extend(value)


def _put_string(output: bytearray, value: str) -> None:
    if not isinstance(value, str):
        raise CapabilityError(
            "CAPABILITY_INVALID",
            "capability structure is invalid",
        )
    _put_bytes(output, value.encode("utf-8"))


def _put_string_list(
    output: bytearray,
    values: list[str],
) -> None:
    if not isinstance(values, list):
        raise CapabilityError(
            "CAPABILITY_INVALID",
            "capability structure is invalid",
        )

    output.extend(struct.pack(">Q", len(values)))

    for value in values:
        _put_string(output, value)


def canonical_signing_bytes(
    capability: Mapping[str, Any],
) -> bytes:
    """Produce exactly the MA canonical signing representation."""

    try:
        output = bytearray()
        output.extend(SIGNING_DOMAIN)

        for field in (
            "capability_id",
            "issuer",
            "audience",
            "subject",
            "role",
        ):
            _put_string(output, capability[field])

        for field in (
            "work_item_ids",
            "session_ids",
            "operations",
        ):
            _put_string_list(output, capability[field])

        expires_at = capability["expires_at"]
        max_depth = capability["max_spawn_depth"]
        current_depth = capability["current_spawn_depth"]

        if (
            isinstance(expires_at, bool)
            or not isinstance(expires_at, int)
            or not 0 <= expires_at <= 0xFFFFFFFFFFFFFFFF
        ):
            raise ValueError("invalid expires_at")

        if (
            isinstance(max_depth, bool)
            or not isinstance(max_depth, int)
            or not 0 <= max_depth <= 255
        ):
            raise ValueError("invalid max_spawn_depth")

        if (
            isinstance(current_depth, bool)
            or not isinstance(current_depth, int)
            or not 0 <= current_depth <= 255
        ):
            raise ValueError("invalid current_spawn_depth")

        output.extend(struct.pack(">Q", expires_at))
        output.append(max_depth)
        output.append(current_depth)

        return bytes(output)

    except CapabilityError:
        raise
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise CapabilityError(
            "CAPABILITY_INVALID",
            "capability structure is invalid",
        ) from exc


def _validate_key(key: bytes) -> None:
    if not isinstance(key, bytes) or len(key) < KEY_MIN_BYTES:
        raise CapabilityError(
            "CAPABILITY_INVALID",
            "capability key must contain at least 32 bytes",
        )


def sign_capability(
    capability: Mapping[str, Any],
    key: bytes,
) -> str:
    """Return lowercase hexadecimal HMAC-SHA256."""

    _validate_key(key)

    signature = hmac.new(
        key,
        canonical_signing_bytes(capability),
        hashlib.sha256,
    ).hexdigest()

    return signature


def _decode_signature(value: Any) -> bytes:
    if (
        not isinstance(value, str)
        or len(value) != 64
        or not value.isascii()
        or any(
            character not in "0123456789abcdef"
            for character in value
        )
    ):
        raise CapabilityError(
            "CAPABILITY_INVALID",
            "capability signature is invalid",
        )

    try:
        return bytes.fromhex(value)
    except ValueError as exc:
        raise CapabilityError(
            "CAPABILITY_INVALID",
            "capability signature is invalid",
        ) from exc


def _validate_structure(capability: Any) -> None:
    if not isinstance(capability, Mapping):
        raise CapabilityError(
            "CAPABILITY_INVALID",
            "capability structure is invalid",
        )

    required = {
        "capability_id",
        "issuer",
        "audience",
        "subject",
        "role",
        "work_item_ids",
        "session_ids",
        "operations",
        "expires_at",
        "max_spawn_depth",
        "current_spawn_depth",
        "signature",
    }

    if set(capability.keys()) != required:
        raise CapabilityError(
            "CAPABILITY_INVALID",
            "capability structure is invalid",
        )

    string_fields = (
        "capability_id",
        "issuer",
        "audience",
        "subject",
        "role",
        "signature",
    )

    if any(
        not isinstance(capability[field], str)
        for field in string_fields
    ):
        raise CapabilityError(
            "CAPABILITY_INVALID",
            "capability structure is invalid",
        )

    for field in (
        "work_item_ids",
        "session_ids",
        "operations",
    ):
        values = capability[field]

        if (
            not isinstance(values, list)
            or any(not isinstance(value, str) for value in values)
        ):
            raise CapabilityError(
                "CAPABILITY_INVALID",
                "capability structure is invalid",
            )

    expires_at = capability["expires_at"]
    max_depth = capability["max_spawn_depth"]
    current_depth = capability["current_spawn_depth"]

    if (
        isinstance(expires_at, bool)
        or not isinstance(expires_at, int)
        or not 0 <= expires_at <= 0xFFFFFFFFFFFFFFFF
    ):
        raise CapabilityError(
            "CAPABILITY_INVALID",
            "capability structure is invalid",
        )

    for value in (max_depth, current_depth):
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or not 0 <= value <= 255
        ):
            raise CapabilityError(
                "CAPABILITY_INVALID",
                "capability structure is invalid",
            )


def verify_capability(
    capability: Mapping[str, Any],
    key: bytes,
    *,
    now: int | None = None,
) -> None:
    """Verify in MA's specified order.

    Returns None on success and raises CapabilityError on failure.
    """

    _validate_structure(capability)

    for field in (
        "capability_id",
        "issuer",
        "audience",
        "subject",
    ):
        if not capability[field].strip():
            raise CapabilityError(
                "CAPABILITY_INVALID",
                "capability contains empty required fields",
            )

    for field in (
        "work_item_ids",
        "session_ids",
        "operations",
    ):
        if not capability[field]:
            raise CapabilityError(
                "CAPABILITY_INVALID",
                "capability contains empty required fields",
            )

    _validate_key(key)

    supplied = _decode_signature(capability["signature"])

    expected = hmac.new(
        key,
        canonical_signing_bytes(capability),
        hashlib.sha256,
    ).digest()

    if not hmac.compare_digest(expected, supplied):
        raise CapabilityError(
            "CAPABILITY_INVALID",
            "capability signature is invalid",
        )

    if capability["issuer"] != EXPECTED_ISSUER:
        raise CapabilityError(
            "CAPABILITY_ISSUER_DENIED",
            "capability issuer is not allowed",
        )

    if capability["audience"] != EXPECTED_AUDIENCE:
        raise CapabilityError(
            "CAPABILITY_AUDIENCE_DENIED",
            "capability audience is not allowed",
        )

    if (
        capability["max_spawn_depth"] != MAX_SPAWN_DEPTH
        or capability["current_spawn_depth"] != 0
    ):
        raise CapabilityError(
            "CAPABILITY_DEPTH_EXCEEDED",
            "capability spawn depth exceeded",
        )

    current_time = int(time.time()) if now is None else now

    if capability["expires_at"] <= current_time:
        raise CapabilityError(
            "CAPABILITY_EXPIRED",
            "capability has expired",
        )

    if capability["role"] not in ALLOWED_ROLES:
        raise CapabilityError(
            "CAPABILITY_INVALID",
            "capability role is not recognized",
        )

    if any(
        operation not in ALLOWED_OPERATIONS
        for operation in capability["operations"]
    ):
        raise CapabilityError(
            "CAPABILITY_INVALID",
            "capability operation is not recognized",
        )


def _validate_issue_snapshot(snapshot: Any) -> None:
    if not isinstance(snapshot, CapabilityAuthoritySnapshot):
        raise CapabilityError(
            "CAPABILITY_SCOPE_DENIED",
            "authority snapshot is required",
        )

    required_strings = (
        snapshot.principal_id,
        snapshot.tenant_id,
        snapshot.work_item_id,
        snapshot.session_id,
    )
    if (
        any(not isinstance(value, str) or not value.strip() for value in required_strings)
        or not isinstance(snapshot.session_link_active, bool)
        or not isinstance(snapshot.pre_link_session_create, bool)
    ):
        raise CapabilityError(
            "CAPABILITY_SCOPE_DENIED",
            "authority snapshot is invalid",
        )

    if snapshot.session_link_active and snapshot.pre_link_session_create:
        raise CapabilityError(
            "CAPABILITY_SCOPE_DENIED",
            "authority snapshot cannot assert both an active link and pre-link creation",
        )

    if not snapshot.session_link_active and not snapshot.pre_link_session_create:
        raise CapabilityError(
            "CAPABILITY_SCOPE_DENIED",
            "an active session link or pre-link session-create authorization is required",
        )

    if snapshot.pre_link_session_create and snapshot.scope != "read":
        raise CapabilityError(
            "CAPABILITY_OPERATION_DENIED",
            "pre-link session-create authorization is read-only",
        )


def _resolve_issue_role_and_operations(
    scope: Any, allow_cross_session_retrieve: bool
) -> tuple[str, list[str]]:
    if scope == "write":
        role = "Worker"
        operations = [
            "memory.store",
            "memory.retrieve",
        ]
    elif scope == "read":
        role = "Reviewer"
        operations = [
            "memory.retrieve",
        ]
    else:
        raise CapabilityError(
            "CAPABILITY_OPERATION_DENIED",
            "authority scope cannot issue a capability",
        )

    if allow_cross_session_retrieve:
        operations.append("memory.retrieve_cross_session")
    return role, operations


def issue_capability(
    snapshot: CapabilityAuthoritySnapshot,
    key: bytes,
    *,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    allow_cross_session_retrieve: bool = False,
    now: int | None = None,
) -> dict[str, Any]:
    """Issue a capability from an internally verified authority snapshot.

    The caller cannot provide subject, role, operations, work item scope,
    or session scope independently.
    """

    _validate_key(key)

    if not isinstance(allow_cross_session_retrieve, bool):
        raise CapabilityError(
            "CAPABILITY_INVALID",
            "allow_cross_session_retrieve must be a boolean",
        )

    _validate_issue_snapshot(snapshot)

    if (
        type(ttl_seconds) is not int
        or ttl_seconds < MIN_TTL_SECONDS
        or ttl_seconds > MAX_TTL_SECONDS
    ):
        raise CapabilityError(
            "CAPABILITY_INVALID",
            "capability TTL is outside the permitted range",
        )

    role, operations = _resolve_issue_role_and_operations(
        snapshot.scope, allow_cross_session_retrieve
    )

    issued_at = int(time.time()) if now is None else now

    capability: dict[str, Any] = {
        "capability_id": "cap_" + str(uuid.uuid4()),
        "issuer": EXPECTED_ISSUER,
        "audience": EXPECTED_AUDIENCE,
        "subject": snapshot.principal_id,
        "role": role,
        "work_item_ids": [snapshot.work_item_id],
        "session_ids": [snapshot.session_id],
        "operations": operations,
        "expires_at": issued_at + ttl_seconds,
        "max_spawn_depth": 0,
        "current_spawn_depth": 0,
    }

    capability["signature"] = sign_capability(
        capability,
        key,
    )

    return capability
