"""Bounded memory adapter subprocess execution and client construction."""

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
MAX_CAPABILITY_KEY_FILE_BYTES = 4096
MIN_CAPABILITY_KEY_BYTES = 32
_HEX_BYTES = frozenset(b"0123456789abcdefABCDEF")
_ASCII_WS_BYTES = b" \t\r\n"


def load_capability_key_file(key_file: str) -> bytes:
    """Safely load a capability HMAC key file using the symmetric SO/MA format.

    Requires an absolute path. On POSIX, rejects symlinks (O_NOFOLLOW),
    non-regular files (including FIFOs via O_NONBLOCK + fstat), foreign owners,
    and group/world-accessible modes (must be 0400/0600 or stricter).
    On non-POSIX platforms, symlink/file checks are best-effort only.

    Decoding rules (identical to MA's read_capability_key_file):
    1. File size must not exceed 4096 bytes.
    2. If stripping ASCII whitespace (space, tab, CR, LF) yields an even-length
       pure ASCII hex string of >= 64 chars, decode hex to >= 32 key bytes.
    3. Otherwise, accept exactly 32 raw bytes, or > 32 raw bytes containing at
       least one non-(hex/ASCII-whitespace) byte.
    4. Reject empty/short (< 32 bytes) or malformed/truncated hex files.
    """
    if not isinstance(key_file, str) or not key_file.strip():
        raise ValueError("SO_MCP_MEMORY_CAPABILITY_KEY_FILE must be a non-empty path")
    path_str = key_file.strip()
    if not os.path.isabs(path_str):
        raise ValueError("SO_MCP_MEMORY_CAPABILITY_KEY_FILE must be an absolute path")

    try:
        if os.name == "posix":
            import stat as _stat
            if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_NONBLOCK"):
                raise ValueError(
                    "POSIX O_NOFOLLOW and O_NONBLOCK are required to safely load SO_MCP_MEMORY_CAPABILITY_KEY_FILE"
                )
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            fd = os.open(path_str, flags)
            try:
                st = os.fstat(fd)
                if not _stat.S_ISREG(st.st_mode):
                    raise ValueError(
                        "SO_MCP_MEMORY_CAPABILITY_KEY_FILE must reference a regular non-symlink file"
                    )
                if hasattr(os, "geteuid") and st.st_uid != os.geteuid():
                    raise ValueError(
                        "SO_MCP_MEMORY_CAPABILITY_KEY_FILE must be owned by the current service user"
                    )
                if (_stat.S_IMODE(st.st_mode) & 0o077) != 0:
                    raise ValueError(
                        "SO_MCP_MEMORY_CAPABILITY_KEY_FILE must have mode 0600 or stricter"
                    )
                fh = os.fdopen(fd, "rb", closefd=True)
                fd = -1
                with fh:
                    raw = fh.read(MAX_CAPABILITY_KEY_FILE_BYTES + 1)
            finally:
                if fd >= 0:
                    os.close(fd)
        else:
            from pathlib import Path as _Path
            kp = _Path(path_str)
            if kp.is_symlink() or not kp.is_file():
                raise ValueError(
                    "SO_MCP_MEMORY_CAPABILITY_KEY_FILE must reference a regular non-symlink file"
                )
            with kp.open("rb") as fh:
                raw = fh.read(MAX_CAPABILITY_KEY_FILE_BYTES + 1)
    except ValueError:
        raise
    except OSError as exc:
        raise ValueError(
            "SO_MCP_MEMORY_CAPABILITY_KEY_FILE must be a readable key file"
        ) from exc

    if len(raw) > MAX_CAPABILITY_KEY_FILE_BYTES:
        raise ValueError("SO_MCP_MEMORY_CAPABILITY_KEY_FILE exceeds maximum size")

    stripped = raw.strip(_ASCII_WS_BYTES)
    if (
        len(stripped) >= MIN_CAPABILITY_KEY_BYTES * 2
        and len(stripped) % 2 == 0
        and all(b in _HEX_BYTES for b in stripped)
    ):
        return bytes.fromhex(stripped.decode("ascii"))

    if len(raw) == MIN_CAPABILITY_KEY_BYTES:
        return raw

    if len(raw) > MIN_CAPABILITY_KEY_BYTES and not all(
        b in _HEX_BYTES or b in _ASCII_WS_BYTES for b in raw
    ):
        return raw

    raise ValueError(
        "SO_MCP_MEMORY_CAPABILITY_KEY_FILE must contain at least 32 raw bytes or a valid hex-encoded key"
    )



def parse_capability_key_hex(raw_key: str) -> bytes:
    """Decode and validate an ASCII hex capability key with >= 32-byte minimum length."""
    if not isinstance(raw_key, str) or not raw_key.strip():
        raise ValueError("SO_MCP_MEMORY_CAPABILITY_KEY must be hex encoded")
    try:
        decoded = bytes.fromhex(raw_key.strip())
    except ValueError as exc:
        raise ValueError("SO_MCP_MEMORY_CAPABILITY_KEY must be hex encoded") from exc
    if len(decoded) < MIN_CAPABILITY_KEY_BYTES:
        raise ValueError(
            "SO_MCP_MEMORY_CAPABILITY_KEY must decode to at least 32 bytes"
        )
    return decoded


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

def _resolve_client_cls():
    import sys

    from src.session_ops.memory_adapter_ops import (
        MemoryAdapterClient as _default_cls,
    )

    facade = sys.modules.get(
        "src.session_ops.memory_adapter_client"
    )

    return getattr(
        facade,
        "MemoryAdapterClient",
        _default_cls,
    )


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
            capability_key = parse_capability_key_hex(raw_key)
        elif key_file:
            capability_key = load_capability_key_file(key_file)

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

    return _resolve_client_cls()(
        command,
        timeout_seconds=timeout_seconds,
        **kwargs,
    )

__all__ = [
    '_run_bounded_process',
    '_run_bounded_process_posix',
    'build_memory_adapter_client',
    'load_capability_key_file',
    'parse_capability_key_hex',
    'resolve_memory_capability_enabled',
]
