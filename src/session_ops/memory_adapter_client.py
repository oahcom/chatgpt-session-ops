"""Client for the Memory Adapter (MA) JSON Lines protocol, contract v0.2.

SO owns WorkItem identity and lifecycle; MA owns memory persistence and
retrieval. This client defaults to contract v0.1 and supports explicitly selecting v0.2
``references/memory-adapter-contract-v0.2.md``.

No shell, no retry, no network, no MCP, no third-party dependency.
"""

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

# Maximum accepted contract-version identifier length.
# Current protocol identifiers are ASCII strings such as "0.1" and "0.2".
MAX_CONTRACT_VERSION_BYTES = 16

# Operations defined by each MA protocol version.
# This is the protocol-level compatibility matrix, not an authorization
# to invoke every operation from the SO client.
CONTRACT_OPERATIONS_BY_VERSION: dict[str, frozenset[str]] = {
    "0.1": frozenset({"store", "retrieve"}),
    "0.2": frozenset({"store", "retrieve", "compile_context", "get_store_status"}),
}

# Operations that this SO client is actually allowed to invoke.
# compile_context is intentionally excluded from v0.2 because the MA stdio
# implementation does not yet support it.
CLIENT_OPERATIONS_BY_VERSION: dict[str, frozenset[str]] = {
    "0.1": frozenset({"store", "retrieve"}),
    "0.2": frozenset({"store", "retrieve", "get_store_status"}),
}

# Unknown MA codes are never trusted as SO control-flow codes.
# raw_code preserves the received value for diagnostics and contract review.
UNKNOWN_ERROR_CODE = "UNKNOWN_ERROR_CODE"

# MA error codes that are part of the frozen contract. A recognized code is
# preserved verbatim; anything else is not trusted as a protocol code.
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
        "IDEMPOTENCY_CONFLICT",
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


def _utf8_size_bounded(value: str, limit: int) -> int:
    """Count UTF-8 bytes without allocating an encoded copy of an oversized string."""
    size = 0
    for char in value:
        codepoint = ord(char)
        if codepoint <= 0x7F:
            size += 1
        elif codepoint <= 0x7FF:
            size += 2
        elif 0xD800 <= codepoint <= 0xDFFF:
            raise ValueError("string contains an invalid Unicode surrogate")
        elif codepoint <= 0xFFFF:
            size += 3
        else:
            size += 4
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


def _encode_json_bounded(value: Any, limit: int, *, newline: bool = False) -> bytearray:
    """Encode JSON incrementally; reject oversized/deep values before building a frame."""
    budget = 0

    def charge(amount: int) -> None:
        nonlocal budget
        budget += amount
        if budget > limit:
            raise ValueError("JSON value exceeds the %d-byte limit" % limit)

    def validate(item: Any, depth: int) -> None:
        if depth > MAX_JSON_DEPTH:
            raise ValueError("JSON nesting exceeds %d levels" % MAX_JSON_DEPTH)
        if item is None:
            charge(4)
        elif item is True:
            charge(4)
        elif item is False:
            charge(5)
        elif isinstance(item, str):
            charge(_utf8_size_bounded(item, limit) + 2)
        elif isinstance(item, int):
            if item.bit_length() > limit * 4:
                raise ValueError("integer exceeds JSON byte budget")
            charge(len(str(item)))
        elif isinstance(item, float):
            if not math.isfinite(item):
                raise ValueError("non-finite numbers are not valid JSON")
            charge(len(repr(item)))
        elif isinstance(item, dict):
            charge(2)
            for index, (key, child) in enumerate(item.items()):
                if not isinstance(key, str):
                    raise TypeError("JSON object keys must be strings")
                if index:
                    charge(1)
                charge(_utf8_size_bounded(key, limit) + 3)
                validate(child, depth + 1)
        elif isinstance(item, (list, tuple)):
            charge(2)
            for index, child in enumerate(item):
                if index:
                    charge(1)
                validate(child, depth + 1)
        else:
            raise TypeError("value of type %s is not JSON serializable" % type(item).__name__)

    validate(value, 1)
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


def _run_bounded_process(
    command: Sequence[str], request: bytes | bytearray, timeout_seconds: float
) -> tuple[int, bytearray, bytearray, bool, bool, bool]:
    """Run one adapter call with hard byte caps and a single monotonic deadline."""
    if os.name == "posix":
        return _run_bounded_process_posix(command, request, timeout_seconds)
    raise OSError(
        "Windows Memory Adapter execution is disabled until a retained primary-thread "
        "handle and cancellable overlapped pipe I/O are implemented and verified"
    )


def _run_bounded_process_posix(
    command: Sequence[str], request: bytes | bytearray, timeout_seconds: float
) -> tuple[int, bytearray, bytearray, bool, bool, bool]:
    """Use nonblocking pipes so inherited pipe holders cannot extend the deadline."""
    deadline = time.monotonic() + max(0.0, float(timeout_seconds))
    if not all(hasattr(os, name) for name in ("waitid", "P_PID", "WEXITED", "WNOHANG", "WNOWAIT")):
        raise OSError("safe POSIX process-group cleanup requires waitid(WNOWAIT)")
    if signal.getsignal(signal.SIGCHLD) != signal.SIG_DFL:
        raise OSError("safe POSIX process-group cleanup requires the default SIGCHLD disposition")
    selector = selectors.DefaultSelector()
    try:
        process = subprocess.Popen(
            list(command),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            shell=False,
            start_new_session=True,
            bufsize=0,
        )
    except BaseException:
        selector.close()
        raise
    stdout = bytearray()
    stderr = bytearray()
    offset = 0
    request_view = memoryview(request)
    timed_out = False
    overflow = False
    io_error = False
    group_identity_held = True

    def register_pipe(pipe, events: int, kind: str) -> None:
        os.set_blocking(pipe.fileno(), False)
        selector.register(pipe, events, kind)

    def close_pipe(pipe) -> None:
        try:
            selector.unregister(pipe)
        except (KeyError, ValueError):
            pass
        try:
            pipe.close()
        except OSError:
            pass

    def stop_group() -> None:
        nonlocal group_identity_held, io_error
        if not group_identity_held:
            return
        def terminate_direct_child_after_identity_error() -> None:
            nonlocal group_identity_held, io_error
            group_identity_held = False
            io_error = True
            try:
                process.kill()
            except OSError:
                pass
            try:
                process.wait(timeout=1.0)
            except ChildProcessError:
                process.returncode = -signal.SIGCHLD
            except subprocess.TimeoutExpired:
                try:
                    process.kill()
                except OSError:
                    pass
                try:
                    process.wait(timeout=1.0)
                except ChildProcessError:
                    process.returncode = -signal.SIGCHLD

        identity_deadline = min(deadline, time.monotonic() + 0.05)
        interrupted = 0
        while True:
            try:
                os.waitid(
                    os.P_PID, process.pid,
                    os.WEXITED | os.WNOHANG | os.WNOWAIT,
                )
                break
            except InterruptedError:
                interrupted += 1
                if interrupted >= 16 or time.monotonic() >= identity_deadline:
                    # EINTR does not consume the child's wait status. Popen.wait
                    # has not run, and exclusive wait ownership is a precondition,
                    # so the unreaped leader still pins this private PGID. Kill the
                    # group now, before reaping the leader, rather than leaking
                    # descendants via a direct-child-only fallback.
                    io_error = True
                    break
                continue
            except ChildProcessError:
                # If the leader is no longer waitable, the numeric PGID may have
                # been reused. Fail closed: never signal without fresh identity proof.
                group_identity_held = False
                process.returncode = -signal.SIGCHLD
                io_error = True
                return
            except OSError:
                # The identity check failed for a reason other than ECHILD.
                # Do not signal the group; kill and reap only the still-waitable
                # direct child, then surface the transport failure.
                terminate_direct_child_after_identity_error()
                return
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError:
            io_error = True
            try:
                process.kill()
            except OSError:
                pass

    try:
        register_pipe(process.stdout, selectors.EVENT_READ, "stdout")
        register_pipe(process.stderr, selectors.EVENT_READ, "stderr")
        if request:
            register_pipe(process.stdin, selectors.EVENT_WRITE, "stdin")
        else:
            process.stdin.close()

        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            events = selector.select(remaining)
            if not events:
                timed_out = True
                break
            for key, _ in events:
                pipe = key.fileobj
                kind = key.data
                if kind == "stdin":
                    try:
                        written = os.write(pipe.fileno(), request_view[offset:offset + 8192])
                    except BlockingIOError:
                        continue
                    except OSError:
                        io_error = offset < len(request)
                        close_pipe(pipe)
                        if io_error:
                            break
                        continue
                    if written <= 0:
                        io_error = offset < len(request)
                        close_pipe(pipe)
                        if io_error:
                            break
                        continue
                    offset += written
                    if offset >= len(request):
                        close_pipe(pipe)
                    continue

                target = stdout if kind == "stdout" else stderr
                limit = MAX_STDOUT_BYTES if kind == "stdout" else MAX_STDERR_BYTES
                remaining_bytes = limit + 1 - len(target)
                try:
                    chunk = os.read(pipe.fileno(), min(8192, remaining_bytes))
                except BlockingIOError:
                    continue
                except OSError:
                    io_error = True
                    close_pipe(pipe)
                    break
                if not chunk:
                    close_pipe(pipe)
                    continue
                target.extend(chunk)
                if len(target) > limit:
                    overflow = True
                    break
            if overflow or io_error:
                break

        if not timed_out and not overflow and not io_error:
            # Observe exit without reaping. The unreaped session leader keeps its
            # PID/PGID reserved, so killpg cannot target a reused numeric group ID.
            # Always tear down the private group before Popen.wait() releases it;
            # this also catches descendants that deliberately closed every pipe.
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                try:
                    child_state = os.waitid(
                        os.P_PID, process.pid,
                        os.WEXITED | os.WNOHANG | os.WNOWAIT,
                    )
                except InterruptedError:
                    continue
                except ChildProcessError:
                    # Another reaper consumed the leader's wait status. Its
                    # numeric PID/PGID is no longer safe to signal.
                    group_identity_held = False
                    process.returncode = -signal.SIGCHLD
                    io_error = True
                    break
                if child_state is not None and child_state.si_pid == process.pid:
                    stop_group()
                    break
                time.sleep(min(0.01, remaining))

        if timed_out or overflow or io_error:
            stop_group()

        if process.returncode is None and group_identity_held:
            try:
                process.wait(timeout=1.0 if timed_out or overflow or io_error else max(0.0, deadline - time.monotonic()))
                group_identity_held = False
            except ChildProcessError:
                group_identity_held = False
                process.returncode = -signal.SIGCHLD
                io_error = True
            except subprocess.TimeoutExpired:
                timed_out = True
                stop_group()
                process.kill()
                process.wait(timeout=1.0)
                group_identity_held = False
    except BaseException:
        if process.returncode is None and group_identity_held:
            stop_group()
            try:
                process.wait(timeout=1.0)
                group_identity_held = False
            except ChildProcessError:
                group_identity_held = False
                process.returncode = -signal.SIGCHLD
                io_error = True
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=1.0)
                group_identity_held = False
        raise
    finally:
        for pipe in (process.stdin, process.stdout, process.stderr):
            if pipe is not None:
                close_pipe(pipe)
        selector.close()

    return process.returncode, stdout, stderr, timed_out, overflow, io_error


def resolve_memory_capability_enabled(
    capability_enabled: bool | None,
    *,
    key: bytes | None = None,
    signer: Any = None,
) -> bool:
    """Resolve capability enablement with identical Gateway/Worker precedence."""
    if capability_enabled is not None:
        if not isinstance(capability_enabled, bool):
            raise ValueError("capability_enabled must be a boolean")
        return capability_enabled

    raw = os.environ.get("SO_MCP_MEMORY_CAPABILITY_ENABLED")
    if raw is not None and raw.strip():
        value = raw.strip().lower()
        if value in ("1", "true", "yes", "on"):
            return True
        if value in ("0", "false", "no", "off"):
            return False
        raise ValueError(
            "SO_MCP_MEMORY_CAPABILITY_ENABLED must be a boolean"
        )

    return key is not None or signer is not None



def build_memory_adapter_client(
    command: Sequence[str],
    *,
    timeout_seconds: float = 10.0,
    capability_key: bytes | None = None,
    capability_signer: Any = None,
    capability_enabled: bool | None = None,
    capability_snapshot_provider: Any = None,
) -> "MemoryAdapterClient":
    """Build an MA client using the process-wide SO capability and contract config."""
    raw_version = os.environ.get("SO_MCP_MEMORY_CONTRACT_VERSION", "0.1").strip()
    contract_version = raw_version or "0.1"

    capability_enabled = resolve_memory_capability_enabled(
        capability_enabled,
        key=capability_key,
        signer=capability_signer,
    )

    if not capability_enabled:
        capability_key = None
        capability_signer = None

    if capability_enabled and capability_key is None and capability_signer is None:
        raw_key = os.environ.get("SO_MCP_MEMORY_CAPABILITY_KEY", "").strip()
        key_file = os.environ.get("SO_MCP_MEMORY_CAPABILITY_KEY_FILE", "").strip()

        if raw_key:
            try:
                capability_key = bytes.fromhex(raw_key)
            except ValueError as exc:
                raise ValueError(
                    "SO_MCP_MEMORY_CAPABILITY_KEY must be hex encoded"
                ) from exc
        elif key_file:
            try:
                with open(key_file, "r", encoding="ascii") as fh:
                    key_text = fh.read().strip()
                capability_key = bytes.fromhex(key_text)
            except (OSError, UnicodeError, ValueError) as exc:
                raise ValueError(
                    "SO_MCP_MEMORY_CAPABILITY_KEY_FILE must contain a readable hex-encoded key"
                ) from exc

    kwargs: dict[str, Any] = {}
    if contract_version != CONTRACT_VERSION:
        kwargs["contract_version"] = contract_version
    if capability_enabled:
        if capability_key is not None:
            kwargs["capability_key"] = capability_key
        if capability_signer is not None:
            kwargs["capability_signer"] = capability_signer
        kwargs["capability_enabled"] = capability_enabled
    if capability_snapshot_provider is not None:
        kwargs["capability_snapshot_provider"] = capability_snapshot_provider

    return MemoryAdapterClient(
        command,
        timeout_seconds=timeout_seconds,
        **kwargs,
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
        self.capability_enabled = bool(
            capability_key is not None or capability_signer is not None or capability_enabled
        )
        if self.capability_enabled and capability_key is None and capability_signer is None:
            raise ValueError("capability mode requires a signing key or signer")
        if type(capability_ttl_seconds) is not int or not 1 <= capability_ttl_seconds <= 900:
            raise ValueError("capability_ttl_seconds must be between 1 and 900")
        self.contract_version = contract_version
        self.capability_key = capability_key
        self.capability_signer = capability_signer
        self.capability_snapshot_provider = capability_snapshot_provider
        self.capability_ttl_seconds = capability_ttl_seconds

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
            returncode, stdout, stderr, timed_out, overflow, io_error = _run_bounded_process(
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
        if request_id is None:
            request_id = idempotency_key or str(uuid.uuid4())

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

        entries: list[RetrievedMemory] = []
        for raw in raw_entries:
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
                entries.append(
                    RetrievedMemory(
                        memory_id=memory_id,
                        work_item_id=entry_work_item_id,
                        session_id=entry_session_id,
                        content=raw_content,
                        provenance=provenance,
                        created_at=created_at,
                        score=float(score),
                    )
                )
            except (KeyError, TypeError, ValueError) as exc:
                raise MemoryAdapterError(
                    "SERIALIZATION_ERROR",
                    request_id,
                    "memory adapter entry is malformed: %s" % exc,
                )
        return RetrieveResult(entries=tuple(entries))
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
