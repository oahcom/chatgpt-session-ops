"""MemoryAdapterClient operations."""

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
import sys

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
    resolve_memory_capability_enabled,
)


def _resolve_run_bounded_process():
    import sys

    from src.session_ops.memory_adapter_process import (
        _run_bounded_process as _default_fn,
    )

    facade = sys.modules.get(
        "src.session_ops.memory_adapter_client"
    )

    return getattr(
        facade,
        "_run_bounded_process",
        _default_fn,
    )


class MemoryAdapterClient:
    def __init__(
        self,
        command: Sequence[str],
        *,
        timeout_seconds: float = 10.0,
        contract_version: str = CONTRACT_VERSION,
        capability_key: bytes | None = None,
        capability_signer: Any = None,
        capability_enabled: bool | None = None,
        capability_snapshot_provider: Any = None,
        capability_ttl_seconds: int = 300,
    ) -> None:
        if (not isinstance(command, (list, tuple)) or not command
                or any(not isinstance(part, str) or not part for part in command)):
            raise ValueError("command must be a non-empty argv sequence of strings")

        try:
            timeout_value = float(timeout_seconds)
        except (TypeError, OverflowError, ValueError):
            timeout_value = float("nan")
        if (isinstance(timeout_seconds, bool)
                or not isinstance(timeout_seconds, (int, float))
                or not math.isfinite(timeout_value) or timeout_value <= 0):
            raise ValueError("timeout_seconds must be a finite positive number")

        if not isinstance(contract_version, str) or not contract_version:
            raise ValueError("contract_version must be a non-empty supported ASCII version")

        try:
            contract_version_bytes = contract_version.encode("ascii")
        except UnicodeEncodeError:
            raise ValueError("contract_version must be a supported ASCII version") from None

        if len(contract_version_bytes) > MAX_CONTRACT_VERSION_BYTES:
            raise ValueError("contract_version exceeds the maximum allowed length")

        if contract_version not in CONTRACT_OPERATIONS_BY_VERSION:
            raise ValueError("contract_version is not supported")

        self.command = tuple(command)
        self.timeout_seconds = timeout_value
        self.capability_enabled = self._validate_init_capability(
            capability_key=capability_key,
            capability_signer=capability_signer,
            capability_enabled=capability_enabled,
            capability_snapshot_provider=capability_snapshot_provider,
            capability_ttl_seconds=capability_ttl_seconds,
        )
        self.contract_version = contract_version
        self.capability_key = capability_key
        self.capability_signer = capability_signer
        self.capability_snapshot_provider = capability_snapshot_provider
        self.capability_ttl_seconds = capability_ttl_seconds

    @staticmethod
    def _validate_init_capability(
        *,
        capability_key: bytes | None,
        capability_signer: Any,
        capability_enabled: bool | None,
        capability_snapshot_provider: Any,
        capability_ttl_seconds: int,
    ) -> bool:
        if capability_key is not None and capability_signer is not None:
            raise ValueError("configure capability_key or capability_signer, not both")
        if capability_key is not None and (
            not isinstance(capability_key, bytes) or len(capability_key) < 32
        ):
            raise ValueError("capability_key must contain at least 32 bytes")
        if capability_signer is not None and not callable(capability_signer):
            raise ValueError("capability_signer must be callable")
        if capability_snapshot_provider is not None and not callable(capability_snapshot_provider):
            raise ValueError("capability_snapshot_provider must be callable")
        if capability_enabled is not None and not isinstance(capability_enabled, bool):
            raise ValueError("capability_enabled must be a boolean")
        resolved_enabled = bool(
            capability_key is not None or capability_signer is not None or capability_enabled
        )
        if resolved_enabled and capability_key is None and capability_signer is None:
            raise ValueError("capability mode requires a signing key or signer")
        if type(capability_ttl_seconds) is not int or not 1 <= capability_ttl_seconds <= 900:
            raise ValueError("capability_ttl_seconds must be between 1 and 900")
        return resolved_enabled

    def _issue_request_capability(
        self,
        operation: str,
        snapshot: Any,
        current_spawn_depth: int,
        *,
        cross_session: bool = False,
    ) -> dict[str, Any] | None:
        """Issue and validate the capability for one adapter request.

        Custom signer contract: when cross_session=True, MA requires both
        "memory.retrieve" and "memory.retrieve_cross_session" in
        capability["operations"]. The custom capability_signer receives
        operation="memory.retrieve_cross_session" and must return a
        capability whose operations list contains both operations.
        """
        if self.capability_key is None and self.capability_signer is None:
            return None
        if snapshot is None:
            raise MemoryAdapterError(
                "CAPABILITY_SCOPE_DENIED", None,
                "verified authority snapshot is required when capability signing is enabled",
            )
        if type(current_spawn_depth) is not int or current_spawn_depth != 0:
            raise MemoryAdapterError(
                "CAPABILITY_DEPTH_EXCEEDED", None,
                "current spawn depth exceeds the configured capability boundary",
            )
        try:
            if self.capability_signer is not None:
                capability = self.capability_signer(
                    snapshot=snapshot,
                    operation=(
                        "memory.retrieve_cross_session"
                        if cross_session else operation
                    ),
                    current_spawn_depth=current_spawn_depth,
                    ttl_seconds=self.capability_ttl_seconds,
                )
            else:
                from src.session_ops.capability import issue_capability
                capability = issue_capability(
                    snapshot, self.capability_key,
                    ttl_seconds=self.capability_ttl_seconds,
                    allow_cross_session_retrieve=cross_session,
                )
            from src.session_ops.capability import verify_capability
            key = self.capability_key
            if key is not None:
                verify_capability(capability, key)
            if operation not in capability.get("operations", []):
                raise ValueError("issued capability does not authorize the requested operation")
            if (
                cross_session
                and "memory.retrieve_cross_session"
                not in capability.get("operations", [])
            ):
                raise ValueError(
                    "issued capability does not authorize cross-session retrieval"
                )
            if current_spawn_depth != capability.get("current_spawn_depth"):
                raise ValueError("issued capability spawn depth does not match request")
            if (
                capability.get("work_item_ids") != [snapshot.work_item_id]
                or capability.get("session_ids") != [snapshot.session_id]
            ):
                raise ValueError("issued capability scope does not match authority snapshot")
            return capability
        except Exception as exc:
            raise MemoryAdapterError(
                "CAPABILITY_INVALID", None, "capability issuance failed closed"
            ) from exc

    # -- protocol ---------------------------------------------------------

    def _invoke(
        self,
        operation: str,
        payload: dict[str, object],
        request_id: str,
        *,
        capability_snapshot: Any = None,
        current_spawn_depth: int = 0,
        capability_session_id: str | None = None,
    ) -> dict[str, object]:
        contract_version = self.contract_version

        # Reject unsupported version/operation combinations before encoding
        # the request or starting the MA subprocess. Never silently downgrade.
        supported_operations = CLIENT_OPERATIONS_BY_VERSION.get(contract_version)
        if supported_operations is None or operation not in supported_operations:
            raise MemoryAdapterError(
                "UNSUPPORTED_VERSION",
                request_id,
                "contract_version and operation combination is not supported",
            )

        if not _valid_nonempty_text(request_id, MAX_REQUEST_ID_BYTES):
            raise MemoryAdapterError("INVALID_REQUEST", None, "request_id must be a non-empty string")
        try:
            request_id_bytes = _utf8_size_bounded(request_id, MAX_REQUEST_ID_BYTES)
        except ValueError as exc:
            raise MemoryAdapterError("INVALID_REQUEST", request_id, str(exc))
        if request_id_bytes > MAX_REQUEST_ID_BYTES:
            raise MemoryAdapterError("INVALID_REQUEST", request_id, "request_id exceeds the 128-byte limit")
        request = {
            "contract_version": contract_version,
            "request_id": request_id,
            "operation": operation,
            "payload": payload,
        }
        if self.capability_enabled:
            required_operation = "memory.store" if operation == "store" else "memory.retrieve"
            is_cross_session_retrieve = (
                operation == "retrieve" and payload.get("cross_session") is True
            )
            if capability_snapshot is None and self.capability_snapshot_provider is not None:
                try:
                    capability_snapshot = self.capability_snapshot_provider(
                        work_item_id=payload.get("work_item_id"),
                        session_id=(
                            capability_session_id
                            if capability_session_id is not None
                            else payload.get("session_id")
                        ),
                        operation=required_operation,
                        current_spawn_depth=current_spawn_depth,
                    )
                except Exception as exc:
                    raise MemoryAdapterError(
                        "CAPABILITY_SCOPE_DENIED", request_id,
                        "authority snapshot resolution failed closed",
                    ) from exc
            request["capability"] = self._issue_request_capability(
                required_operation,
                capability_snapshot,
                current_spawn_depth,
                cross_session=is_cross_session_retrieve,
            )
        try:
            request_bytes = _encode_json_bounded(request, MAX_REQUEST_BYTES, newline=True)
        except (TypeError, ValueError, UnicodeError, RecursionError) as exc:
            raise MemoryAdapterError("INVALID_REQUEST", request_id, str(exc))

        try:
            returncode, stdout, stderr, timed_out, overflow, io_error = _resolve_run_bounded_process()(
                self.command, request_bytes, self.timeout_seconds
            )
        except FileNotFoundError as exc:
            raise MemoryAdapterError(
                "ADAPTER_UNAVAILABLE",
                request_id,
                "memory adapter executable not found: %s" % exc,
            )
        except subprocess.TimeoutExpired:
            raise MemoryAdapterError(
                "ADAPTER_TIMEOUT",
                request_id,
                "memory adapter exceeded %ss timeout"
                % self.timeout_seconds,
            )
        except OSError as exc:
            raise MemoryAdapterError(
                "ADAPTER_UNAVAILABLE",
                request_id,
                "memory adapter could not be started: %s" % exc,
            )

        return self._parse_invoke_output(
            returncode=returncode,
            stdout=stdout,
            stderr=stderr,
            timed_out=timed_out,
            overflow=overflow,
            io_error=io_error,
            request_id=request_id,
            contract_version=contract_version,
        )

    def _parse_invoke_output(
        self,
        *,
        returncode: int,
        stdout: bytes,
        stderr: bytes,
        timed_out: bool,
        overflow: bool,
        io_error: bool,
        request_id: str,
        contract_version: str,
    ) -> dict[str, object]:
        if timed_out:
            raise MemoryAdapterError(
                "ADAPTER_TIMEOUT", request_id,
                "memory adapter exceeded %ss timeout" % self.timeout_seconds,
            )
        if overflow:
            raise MemoryAdapterError(
                "SERIALIZATION_ERROR", request_id,
                "memory adapter output exceeded the protocol byte limit",
            )
        if io_error:
            raise MemoryAdapterError(
                "ADAPTER_CRASHED", request_id,
                "memory adapter subprocess I/O failed or left a background process-group member",
            )
        if returncode != 0:
            raise MemoryAdapterError(
                "ADAPTER_CRASHED",
                request_id,
                "memory adapter exited with code %d: %s"
                % (returncode, _bounded(stderr.decode("utf-8", errors="replace"))),
            )

        try:
            if not stdout.endswith(b"\n") or stdout.count(b"\n") != 1:
                raise ValueError("memory adapter response must be exactly one LF-terminated JSON line")
            stdout_text = stdout[:-1].decode("utf-8")
        except (UnicodeDecodeError, ValueError) as exc:
            raise MemoryAdapterError("SERIALIZATION_ERROR", request_id, str(exc))

        try:
            response = json.loads(stdout_text, parse_constant=_reject_json_constant)
        except (ValueError, RecursionError) as exc:
            raise MemoryAdapterError(
                "SERIALIZATION_ERROR",
                request_id,
                "memory adapter response is not valid JSON: %s" % exc,
            )
        if not isinstance(response, dict):
            raise MemoryAdapterError(
                "SERIALIZATION_ERROR",
                request_id,
                "memory adapter response is not a JSON object",
            )
        try:
            _encode_json_bounded(response, MAX_STDOUT_BYTES)
        except (TypeError, ValueError, UnicodeError, RecursionError) as exc:
            raise MemoryAdapterError(
                "SERIALIZATION_ERROR", request_id,
                "memory adapter response exceeds JSON structure limits: %s" % exc,
            )
        if response.get("request_id") != request_id:
            raise MemoryAdapterError(
                "SERIALIZATION_ERROR",
                request_id,
                "memory adapter response request_id does not match request",
            )
        if response.get("contract_version") != contract_version:
            raise MemoryAdapterError(
                "UNSUPPORTED_VERSION",
                request_id,
                "memory adapter contract_version does not match the requested version",
            )

        if response.get("ok") is not True:
            self._raise_protocol_error(response, request_id)
        result = response.get("result")
        if not isinstance(result, dict):
            raise MemoryAdapterError(
                "SERIALIZATION_ERROR",
                request_id,
                "memory adapter response has no result object",
            )
        return result

    @staticmethod
    def _raise_protocol_error(
        response: dict[str, Any], request_id: str
    ) -> None:
        error = response.get("error")
        if not isinstance(error, dict):
            raise MemoryAdapterError(
                "SERIALIZATION_ERROR",
                request_id,
                "memory adapter reported failure without an error object",
            )
        code = error.get("code")
        message = error.get("message")
        if not isinstance(code, str) or code not in KNOWN_ERROR_CODES:
            raise MemoryAdapterError(
                UNKNOWN_ERROR_CODE,
                request_id,
                "memory adapter returned unrecognized error code %r"
                % (code,),
                raw_code=code,
            )
        raise MemoryAdapterError(
            code,
            request_id,
            message if isinstance(message, str) else code,
        )

    # -- operations -------------------------------------------------------

    def store(
        self,
        *,
        work_item_id: str,
        session_id: str,
        content: str,
        provenance: MemoryProvenance,
        metadata: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        payload_digest: str | None = None,
        request_id: str | None = None,
        capability_snapshot: Any = None,
        current_spawn_depth: int = 0,
    ) -> StoredMemory:
        if not _valid_work_item_id(work_item_id):
            raise MemoryAdapterError("INVALID_ID", None, "work_item_id must be wi_ followed by a UUIDv4")
        if not _valid_nonempty_text(session_id, MAX_REQUEST_BYTES):
            raise MemoryAdapterError("INVALID_ID", None, "session_id must be a non-empty string")
        if not isinstance(content, str):
            raise MemoryAdapterError("INVALID_CONTENT", None, "content must be a non-empty string")
        try:
            content_bytes = _utf8_size_bounded(content, MAX_CONTENT_BYTES)
        except ValueError as exc:
            raise MemoryAdapterError("INVALID_CONTENT", None, str(exc))
        if content_bytes > MAX_CONTENT_BYTES:
            raise MemoryAdapterError("INVALID_CONTENT", None, "content exceeds the 8192-byte UTF-8 limit")
        if not content or _is_blank_text(content):
            raise MemoryAdapterError("INVALID_CONTENT", None, "content must be a non-empty string")
        if not isinstance(provenance, MemoryProvenance):
            raise MemoryAdapterError("INVALID_PROVENANCE", None, "provenance must be a MemoryProvenance value")
        if (
            not isinstance(provenance.source_type, str)
            or provenance.source_type not in PROVENANCE_SOURCE_TYPES
            or not _valid_nonempty_text(provenance.source_type, MAX_REQUEST_BYTES)
            or not _valid_nonempty_text(provenance.source_id, MAX_REQUEST_BYTES)
            or not _valid_nonempty_text(provenance.captured_at, MAX_REQUEST_BYTES)
            or not _valid_utc_timestamp(provenance.captured_at)
        ):
            raise MemoryAdapterError(
                "INVALID_PROVENANCE", None,
                "provenance requires source_type, source_id, and a UTC RFC3339 captured_at",
            )

        metadata_value = self._validate_store_metadata_and_idempotency(
            metadata=metadata,
            idempotency_key=idempotency_key,
            payload_digest=payload_digest,
            content=content,
            provenance=provenance,
            session_id=session_id,
            work_item_id=work_item_id,
        )
        if request_id is None:
            request_id = idempotency_key or str(uuid.uuid4())

        payload = {
            "work_item_id": work_item_id,
            "session_id": session_id,
            "content": content,
            "provenance": {
                "source_type": provenance.source_type,
                "source_id": provenance.source_id,
                "captured_at": provenance.captured_at,
            },
            "metadata": metadata_value,
        }
        if idempotency_key is not None:
            payload["idempotency_key"] = idempotency_key
            payload["payload_digest"] = payload_digest

        result = self._invoke(
            "store", payload, request_id,
            capability_snapshot=capability_snapshot,
            current_spawn_depth=current_spawn_depth,
            capability_session_id=session_id,
        )
        memory_id = result.get("memory_id")
        if not isinstance(memory_id, str) or not memory_id:
            raise MemoryAdapterError(
                "SERIALIZATION_ERROR",
                request_id,
                "memory adapter store response has no memory_id",
            )
        return StoredMemory(
            memory_id=memory_id,
            work_item_id=work_item_id,
            session_id=session_id,
        )

    @staticmethod
    def _validate_store_metadata_and_idempotency(
        *,
        metadata: dict[str, Any] | None,
        idempotency_key: str | None,
        payload_digest: str | None,
        content: str,
        provenance: MemoryProvenance,
        session_id: str,
        work_item_id: str,
    ) -> dict[str, Any]:
        metadata_value = {} if metadata is None else metadata
        if not isinstance(metadata_value, dict) or len(metadata_value) > MAX_METADATA_PROPERTIES:
            raise MemoryAdapterError("INVALID_REQUEST", None, "metadata must be an object with at most 128 properties")
        if any(not isinstance(key, str) for key in metadata_value):
            raise MemoryAdapterError("INVALID_REQUEST", None, "metadata property names must be strings")
        if RESERVED_METADATA_KEY in metadata_value:
            raise MemoryAdapterError(
                "INVALID_PROVENANCE", None,
                "metadata key %s is reserved by the contract" % RESERVED_METADATA_KEY,
            )

        if (idempotency_key is None) != (payload_digest is None):
            raise MemoryAdapterError(
                "INVALID_REQUEST", None,
                "idempotency_key and payload_digest must be supplied together",
            )

        if idempotency_key is not None:
            if not _valid_nonempty_text(idempotency_key, MAX_REQUEST_ID_BYTES):
                raise MemoryAdapterError(
                    "INVALID_REQUEST", None,
                    "idempotency_key must be a non-empty string within the 128-byte limit",
                )
            if (
                not isinstance(payload_digest, str)
                or re.fullmatch(r"[0-9a-f]{64}", payload_digest) is None
            ):
                raise MemoryAdapterError(
                    "INVALID_REQUEST", None,
                    "payload_digest must be a 64-character lowercase SHA-256 hex string",
                )

            calculated_digest = _compute_payload_digest(
                content=content,
                metadata=metadata_value,
                provenance=provenance,
                session_id=session_id,
                work_item_id=work_item_id,
            )
            if payload_digest != calculated_digest:
                raise MemoryAdapterError(
                    "INVALID_REQUEST", None,
                    "payload_digest does not match the canonical store payload",
                )
        return metadata_value

    def retrieve(
        self,
        *,
        work_item_id: str,
        query: str,
        session_id: str | None = None,
        limit: int = 10,
        threshold: float = 0.34,
        capability_snapshot: Any = None,
        current_spawn_depth: int = 0,
        cross_session: bool = False,
    ) -> RetrieveResult:
        if not isinstance(cross_session, bool):
            raise MemoryAdapterError(
                "INVALID_REQUEST", None, "cross_session must be a boolean"
            )
        if not _valid_work_item_id(work_item_id):
            raise MemoryAdapterError("INVALID_ID", None, "work_item_id must be wi_ followed by a UUIDv4")
        if session_id is not None and not _valid_nonempty_text(session_id, MAX_REQUEST_BYTES):
            raise MemoryAdapterError("INVALID_ID", None, "session_id must be a non-empty string when supplied")
        capability_snapshot, effective_session_id = self._resolve_retrieve_scope(
            work_item_id=work_item_id,
            session_id=session_id,
            capability_snapshot=capability_snapshot,
            current_spawn_depth=current_spawn_depth,
        )
        if not isinstance(query, str):
            raise MemoryAdapterError("INVALID_REQUEST", None, "query must be a non-empty string")
        try:
            query_bytes = _utf8_size_bounded(query, MAX_QUERY_BYTES)
        except ValueError as exc:
            raise MemoryAdapterError("INVALID_REQUEST", None, str(exc))
        if query_bytes > MAX_QUERY_BYTES:
            raise MemoryAdapterError("INVALID_REQUEST", None, "query exceeds the 8192-byte UTF-8 limit")
        if not query or _is_blank_text(query):
            raise MemoryAdapterError("INVALID_REQUEST", None, "query must be a non-empty string")
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= MAX_RESULTS:
            raise MemoryAdapterError("INVALID_REQUEST", None, "limit must be between 1 and 50")
        if not _is_finite_unit_interval(threshold):
            raise MemoryAdapterError("INVALID_REQUEST", None, "threshold must be a finite number between 0 and 1")
        request_id = str(uuid.uuid4())
        payload = {
            "work_item_id": work_item_id,
            "query": query,
            "limit": limit,
            "threshold": threshold,
        }
        if effective_session_id is not None:
            payload["session_id"] = effective_session_id
        if cross_session:
            payload["cross_session"] = True
        result = self._invoke(
            "retrieve", payload, request_id,
            capability_snapshot=capability_snapshot,
            current_spawn_depth=current_spawn_depth,
            capability_session_id=effective_session_id,
        )
        raw_entries = result.get("entries")
        if not isinstance(raw_entries, list):
            raise MemoryAdapterError(
                "SERIALIZATION_ERROR",
                request_id,
                "memory adapter retrieve response has no entries list",
            )
        if len(raw_entries) > limit:
            raise MemoryAdapterError("SERIALIZATION_ERROR", request_id, "memory adapter returned more entries than requested")

        entries = [
            self._parse_retrieve_entry(
                raw,
                request_id=request_id,
                work_item_id=work_item_id,
                effective_session_id=effective_session_id,
                cross_session=cross_session,
            )
            for raw in raw_entries
        ]
        return RetrieveResult(entries=tuple(entries))

    def _resolve_retrieve_scope(
        self,
        *,
        work_item_id: str,
        session_id: str | None,
        capability_snapshot: Any,
        current_spawn_depth: int,
    ) -> tuple[Any, str | None]:
        if (
            self.capability_enabled
            and capability_snapshot is None
            and self.capability_snapshot_provider is not None
        ):
            try:
                capability_snapshot = self.capability_snapshot_provider(
                    work_item_id=work_item_id,
                    session_id=session_id,
                    operation="memory.retrieve",
                    current_spawn_depth=current_spawn_depth,
                )
            except Exception as exc:
                raise MemoryAdapterError(
                    "CAPABILITY_SCOPE_DENIED", None,
                    "authority snapshot resolution failed closed",
                ) from exc
            if capability_snapshot is None:
                raise MemoryAdapterError(
                    "CAPABILITY_SCOPE_DENIED", None,
                    "verified authority snapshot is required when capability signing is enabled",
                )
            provider_session_id = getattr(
                capability_snapshot, "session_id", None
            )
            if (
                getattr(capability_snapshot, "work_item_id", None) != work_item_id
                or not _valid_nonempty_text(
                    provider_session_id, MAX_REQUEST_BYTES
                )
            ):
                raise MemoryAdapterError(
                    "CAPABILITY_SCOPE_DENIED", None,
                    "authority snapshot has an invalid work-item or session scope",
                )
            if session_id is not None and provider_session_id != session_id:
                raise MemoryAdapterError(
                    "CAPABILITY_SCOPE_DENIED",
                    None,
                    "authority snapshot session scope does not match requested session",
                )
            session_id = provider_session_id
        effective_session_id = (
            session_id
            if session_id is not None
            else getattr(capability_snapshot, "session_id", None)
        )
        if effective_session_id is not None and not _valid_nonempty_text(
            effective_session_id, MAX_REQUEST_BYTES
        ):
            raise MemoryAdapterError("INVALID_ID", None, "capability session_id must be a non-empty string")
        return capability_snapshot, effective_session_id

    @staticmethod
    def _validate_retrieve_entry_scope(
        raw: Any,
        *,
        request_id: str,
        work_item_id: str,
        effective_session_id: str | None,
        cross_session: bool,
    ) -> tuple[str, str]:
        if not isinstance(raw, dict):
            raise MemoryAdapterError(
                "SERIALIZATION_ERROR",
                request_id,
                "memory adapter returned a non-object entry",
            )
        entry_work_item_id = raw.get("work_item_id")
        if not isinstance(entry_work_item_id, str) or entry_work_item_id != work_item_id:
            raise MemoryAdapterError(
                "SCOPE_VIOLATION",
                request_id,
                "memory adapter returned an entry outside the requested "
                "work item scope",
            )
        entry_session_id = raw.get("session_id")
        if (
            not _valid_nonempty_text(entry_session_id, MAX_REQUEST_BYTES)
            or entry_session_id.strip() != entry_session_id
        ):
            raise MemoryAdapterError(
                "SERIALIZATION_ERROR",
                request_id,
                "memory adapter returned an entry with a missing or invalid "
                "session_id",
            )
        if (
            effective_session_id is not None
            and entry_session_id != effective_session_id
            and not cross_session
        ):
            raise MemoryAdapterError(
                "SCOPE_VIOLATION",
                request_id,
                "memory adapter returned an entry outside the requested "
                "session scope",
            )
        return entry_work_item_id, entry_session_id

    @classmethod
    def _parse_retrieve_entry(
        cls,
        raw: Any,
        *,
        request_id: str,
        work_item_id: str,
        effective_session_id: str | None,
        cross_session: bool,
    ) -> RetrievedMemory:
        entry_work_item_id, entry_session_id = cls._validate_retrieve_entry_scope(
            raw,
            request_id=request_id,
            work_item_id=work_item_id,
            effective_session_id=effective_session_id,
            cross_session=cross_session,
        )
        memory_id = raw.get("memory_id")
        if not _valid_nonempty_text(memory_id, MAX_REQUEST_ID_BYTES):
            raise MemoryAdapterError(
                "SERIALIZATION_ERROR", request_id,
                "entry is malformed: invalid memory_id",
            )
        raw_content = raw.get("content")
        try:
            raw_content_bytes = (
                _utf8_size_bounded(raw_content, MAX_CONTENT_BYTES)
                if isinstance(raw_content, str)
                else MAX_CONTENT_BYTES + 1
            )
        except ValueError:
            raw_content_bytes = MAX_CONTENT_BYTES + 1
        if raw_content_bytes > MAX_CONTENT_BYTES or not raw_content or _is_blank_text(raw_content):
            raise MemoryAdapterError(
                "SERIALIZATION_ERROR",
                request_id,
                "memory adapter returned content exceeding the 8192-byte UTF-8 limit",
            )
        provenance = raw.get("provenance")
        if not isinstance(provenance, dict):
            raise MemoryAdapterError("SERIALIZATION_ERROR", request_id, "memory adapter returned invalid provenance")
        try:
            _encode_json_bounded(provenance, MAX_STDOUT_BYTES)
        except (TypeError, ValueError, UnicodeError, RecursionError) as exc:
            raise MemoryAdapterError("SERIALIZATION_ERROR", request_id, "memory adapter returned invalid provenance: %s" % exc)
        created_at = raw.get("created_at")
        if not _valid_nonempty_text(created_at, MAX_REQUEST_ID_BYTES) or not _valid_utc_timestamp(created_at):
            raise MemoryAdapterError("SERIALIZATION_ERROR", request_id, "memory adapter returned invalid created_at")
        score = raw.get("score")
        if not _is_finite_unit_interval(score):
            raise MemoryAdapterError("SERIALIZATION_ERROR", request_id, "entry is malformed: invalid score")
        try:
            return RetrievedMemory(
                memory_id=memory_id,
                work_item_id=entry_work_item_id,
                session_id=entry_session_id,
                content=raw_content,
                provenance=provenance,
                created_at=created_at,
                score=float(score),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise MemoryAdapterError(
                "SERIALIZATION_ERROR",
                request_id,
                "memory adapter entry is malformed: %s" % exc,
            )

    def get_store_status(
        self,
        *,
        work_item_id: str,
        session_id: str,
        idempotency_key: str,
        payload_digest: str,
        capability_snapshot: Any = None,
        current_spawn_depth: int = 0,
    ) -> StoreStatusResult:
        if not _valid_work_item_id(work_item_id):
            raise MemoryAdapterError(
                "INVALID_ID", None,
                "work_item_id must be wi_ followed by a UUIDv4",
            )
        if not _valid_nonempty_text(session_id, MAX_REQUEST_BYTES):
            raise MemoryAdapterError(
                "INVALID_ID", None,
                "session_id must be a non-empty string",
            )
        if not _valid_nonempty_text(idempotency_key, MAX_REQUEST_ID_BYTES):
            raise MemoryAdapterError(
                "INVALID_REQUEST", None,
                "idempotency_key must be a non-empty string within the 128-byte limit",
            )
        if (
            not isinstance(payload_digest, str)
            or re.fullmatch(r"[0-9a-f]{64}", payload_digest) is None
        ):
            raise MemoryAdapterError(
                "INVALID_REQUEST", None,
                "payload_digest must be a 64-character lowercase SHA-256 hex string",
            )

        request_id = str(uuid.uuid4())
        payload = {
            "work_item_id": work_item_id,
            "session_id": session_id,
            "idempotency_key": idempotency_key,
            "payload_digest": payload_digest,
        }

        result = self._invoke(
            "get_store_status", payload, request_id,
            capability_snapshot=capability_snapshot,
            current_spawn_depth=current_spawn_depth,
            capability_session_id=session_id,
        )
        status = result.get("status")

        if status == "NOT_FOUND":
            return StoreStatusResult(status="NOT_FOUND")

        if status == "IDEMPOTENCY_CONFLICT":
            if "memory_id" in result:
                raise MemoryAdapterError(
                    "SERIALIZATION_ERROR",
                    request_id,
                    "IDEMPOTENCY_CONFLICT response must not expose memory_id",
                )
            return StoreStatusResult(status="IDEMPOTENCY_CONFLICT")

        if status == "PERSISTED":
            memory_id = result.get("memory_id")
            operation_type = result.get("operation_type")
            returned_digest = result.get("payload_digest")

            if not isinstance(memory_id, str) or not memory_id:
                raise MemoryAdapterError(
                    "SERIALIZATION_ERROR",
                    request_id,
                    "PERSISTED response has no valid memory_id",
                )
            if not isinstance(operation_type, str) or not operation_type:
                raise MemoryAdapterError(
                    "SERIALIZATION_ERROR",
                    request_id,
                    "PERSISTED response has no valid operation_type",
                )
            if operation_type != "store":
                raise MemoryAdapterError(
                    "SERIALIZATION_ERROR",
                    request_id,
                    "PERSISTED response operation_type is not store",
                )
            if (
                not isinstance(returned_digest, str)
                or re.fullmatch(r"[0-9a-f]{64}", returned_digest) is None
            ):
                raise MemoryAdapterError(
                    "SERIALIZATION_ERROR",
                    request_id,
                    "PERSISTED response has no valid payload_digest",
                )
            if returned_digest != payload_digest:
                raise MemoryAdapterError(
                    "SERIALIZATION_ERROR",
                    request_id,
                    "PERSISTED response payload_digest does not match request",
                )
            return StoreStatusResult(
                status="PERSISTED",
                memory_id=memory_id,
                operation_type=operation_type,
                payload_digest=returned_digest,
            )

        raise MemoryAdapterError(
            "SERIALIZATION_ERROR",
            request_id,
            "get_store_status returned an unknown status %r" % (status,),
        )

__all__ = [
    'MemoryAdapterClient',
]
