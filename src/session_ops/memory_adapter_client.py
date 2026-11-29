"""Client for the Memory Adapter (MA) JSON Lines protocol, contract v0.1.

SO owns WorkItem identity and lifecycle; MA owns memory persistence and
retrieval. This client only speaks the frozen protocol in
``references/memory-adapter-contract-v0.1.md``.

No shell, no retry, no network, no MCP, no third-party dependency.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any, Sequence

CONTRACT_VERSION = "0.1"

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
        "ADAPTER_UNAVAILABLE",
        "ADAPTER_TIMEOUT",
        "ADAPTER_CRASHED",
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


@dataclass(frozen=True)
class MemoryProvenance:
    source_type: str
    source_id: str
    captured_at: str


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


class MemoryAdapterError(Exception):
    def __init__(
        self,
        code: str,
        request_id: str | None,
        message: str,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.request_id = request_id
        self.message = message


def _bounded(text: str | None) -> str:
    if not text:
        return ""
    text = text.strip()
    if len(text) <= _STDERR_LIMIT:
        return text
    return text[-_STDERR_LIMIT:]


def _run_bounded_process(
    command: Sequence[str], request: bytes, timeout_seconds: float
) -> tuple[int, bytes, bytes, bool, bool]:
    """Run one adapter call under a single deadline and bound both output pipes."""
    deadline = time.monotonic() + timeout_seconds
    process = subprocess.Popen(
        list(command),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        shell=False,
        start_new_session=(os.name == "posix"),
        bufsize=0,
    )
    overflow = threading.Event()
    output: dict[str, bytes] = {"stdout": b"", "stderr": b""}

    def remaining() -> float:
        return max(0.0, deadline - time.monotonic())

    def stop_group() -> None:
        try:
            if os.name == "posix":
                os.killpg(process.pid, signal.SIGKILL)
            else:
                process.kill()
        except (OSError, ProcessLookupError):
            pass

    def drain(name: str, pipe, limit: int) -> None:
        chunks = bytearray()
        try:
            while len(chunks) <= limit:
                chunk = pipe.read(min(8192, limit + 1 - len(chunks)))
                if not chunk:
                    break
                chunks.extend(chunk)
                if len(chunks) > limit:
                    overflow.set()
                    stop_group()
                    break
        finally:
            output[name] = bytes(chunks)
            pipe.close()

    stdout_thread = threading.Thread(
        target=drain,
        args=("stdout", process.stdout, MAX_STDOUT_BYTES),
        name="memory-adapter-stdout-drain",
        daemon=True,
    )
    stderr_thread = threading.Thread(
        target=drain,
        args=("stderr", process.stderr, MAX_STDERR_BYTES),
        name="memory-adapter-stderr-drain",
        daemon=True,
    )
    stdout_thread.start()
    stderr_thread.start()

    def write_request() -> None:
        try:
            process.stdin.write(request)
            process.stdin.flush()
        except (BrokenPipeError, OSError):
            pass
        finally:
            process.stdin.close()

    writer = threading.Thread(
        target=write_request,
        name="memory-adapter-request-writer",
        daemon=True,
    )
    writer.start()

    timed_out = False
    try:
        process.wait(timeout=remaining())
    except subprocess.TimeoutExpired:
        timed_out = True

    if overflow.is_set():
        stop_group()

    # The writer, direct-child wait, and both pipe drains share the same
    # absolute deadline. A direct child may exit while a descendant keeps the
    # inherited stdout/stderr descriptors open, so process.wait() alone is not
    # sufficient to establish completion.
    for thread in (writer, stdout_thread, stderr_thread):
        thread.join(timeout=remaining())

    if time.monotonic() >= deadline:
        timed_out = True

    if any(thread.is_alive() for thread in (writer, stdout_thread, stderr_thread)):
        if time.monotonic() >= deadline:
            timed_out = True
        stop_group()

    if timed_out or overflow.is_set():
        stop_group()

    # Reap the direct child and finish thread cleanup with a separate, finite
    # cleanup budget. Never perform an unbounded wait/join after the deadline.
    cleanup_seconds = 0.25
    try:
        process.wait(timeout=cleanup_seconds)
    except subprocess.TimeoutExpired:
        stop_group()
        process.kill()
        try:
            process.wait(timeout=cleanup_seconds)
        except subprocess.TimeoutExpired:
            # The process was killed; preserve bounded return even if the OS
            # has not made the exit observable within the cleanup allowance.
            pass

    cleanup_deadline = time.monotonic() + cleanup_seconds
    for thread in (writer, stdout_thread, stderr_thread):
        thread.join(timeout=max(0.0, cleanup_deadline - time.monotonic()))

    return (
        process.returncode if process.returncode is not None else -signal.SIGKILL,
        output["stdout"],
        output["stderr"],
        timed_out,
        overflow.is_set(),
    )

class MemoryAdapterClient:
    def __init__(
        self,
        command: Sequence[str],
        *,
        timeout_seconds: float = 10.0,
    ) -> None:
        self.command = tuple(command)
        self.timeout_seconds = timeout_seconds

    # -- protocol ---------------------------------------------------------

    def _invoke(
        self,
        operation: str,
        payload: dict[str, Any],
        request_id: str,
    ) -> dict[str, Any]:
        try:
            request_id_bytes = len(request_id.encode("utf-8"))
        except UnicodeEncodeError as exc:
            raise MemoryAdapterError("INVALID_REQUEST", request_id, str(exc))
        if request_id_bytes > MAX_REQUEST_ID_BYTES:
            raise MemoryAdapterError("INVALID_REQUEST", request_id, "request_id exceeds the 128-byte limit")
        request = {
            "contract_version": CONTRACT_VERSION,
            "request_id": request_id,
            "operation": operation,
            "payload": payload,
        }
        try:
            request_bytes = (
                json.dumps(
                    request, ensure_ascii=False, allow_nan=False, separators=(",", ":")
                ).encode("utf-8")
                + b"\n"
            )
        except (TypeError, ValueError, UnicodeError) as exc:
            raise MemoryAdapterError("INVALID_REQUEST", request_id, str(exc))
        if len(request_bytes) > MAX_REQUEST_BYTES:
            raise MemoryAdapterError("INVALID_REQUEST", request_id, "request exceeds the 65536-byte frame limit")

        try:
            returncode, stdout, stderr, timed_out, overflow = _run_bounded_process(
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
        if returncode != 0:
            raise MemoryAdapterError(
                "ADAPTER_CRASHED",
                request_id,
                "memory adapter exited with code %d: %s"
                % (returncode, _bounded(stderr.decode("utf-8", errors="replace"))),
            )

        try:
            stdout_text = stdout.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise MemoryAdapterError("SERIALIZATION_ERROR", request_id, str(exc))
        lines = [
            line for line in stdout_text.splitlines() if line.strip()
        ]
        if not lines:
            raise MemoryAdapterError(
                "SERIALIZATION_ERROR",
                request_id,
                "memory adapter produced no protocol response",
            )
        if len(lines) > 1:
            raise MemoryAdapterError(
                "SERIALIZATION_ERROR",
                request_id,
                "memory adapter produced %d protocol lines, expected 1"
                % len(lines),
            )

        try:
            response = json.loads(lines[0])
        except ValueError as exc:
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
        if response.get("request_id") != request_id:
            raise MemoryAdapterError(
                "SERIALIZATION_ERROR",
                request_id,
                "memory adapter response request_id does not match request",
            )
        if response.get("contract_version") != CONTRACT_VERSION:
            raise MemoryAdapterError(
                "UNSUPPORTED_VERSION",
                request_id,
                "memory adapter contract_version %r is not supported"
                % (response.get("contract_version"),),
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
                "INTERNAL_ERROR",
                request_id,
                "memory adapter returned unrecognized error code %r"
                % (code,),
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
    ) -> StoredMemory:
        if not isinstance(content, str) or not content.strip():
            raise MemoryAdapterError("INVALID_CONTENT", None, "content must be a non-empty string")
        try:
            content_bytes = len(content.encode("utf-8"))
        except UnicodeEncodeError as exc:
            raise MemoryAdapterError("INVALID_CONTENT", None, str(exc))
        if content_bytes > MAX_CONTENT_BYTES:
            raise MemoryAdapterError("INVALID_CONTENT", None, "content exceeds the 8192-byte UTF-8 limit")
        metadata_value = {} if metadata is None else metadata
        if not isinstance(metadata_value, dict) or len(metadata_value) > MAX_METADATA_PROPERTIES:
            raise MemoryAdapterError("INVALID_REQUEST", None, "metadata must be an object with at most 128 properties")
        if any(not isinstance(key, str) for key in metadata_value):
            raise MemoryAdapterError("INVALID_REQUEST", None, "metadata property names must be strings")
        request_id = str(uuid.uuid4())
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
        result = self._invoke("store", payload, request_id)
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
    ) -> RetrieveResult:
        if not isinstance(query, str) or not query.strip():
            raise MemoryAdapterError("INVALID_REQUEST", None, "query must be a non-empty string")
        try:
            query_bytes = len(query.encode("utf-8"))
        except UnicodeEncodeError as exc:
            raise MemoryAdapterError("INVALID_REQUEST", None, str(exc))
        if query_bytes > MAX_QUERY_BYTES:
            raise MemoryAdapterError("INVALID_REQUEST", None, "query exceeds the 8192-byte UTF-8 limit")
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= MAX_RESULTS:
            raise MemoryAdapterError("INVALID_REQUEST", None, "limit must be between 1 and 50")
        request_id = str(uuid.uuid4())
        payload = {
            "work_item_id": work_item_id,
            "query": query,
            "session_id": session_id,
            "limit": limit,
            "threshold": threshold,
        }
        result = self._invoke("retrieve", payload, request_id)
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
            if entry_work_item_id != work_item_id:
                raise MemoryAdapterError(
                    "SCOPE_VIOLATION",
                    request_id,
                    "memory adapter returned an entry outside the requested "
                    "work item scope",
                )
            entry_session_id = raw.get("session_id")
            if (
                not isinstance(entry_session_id, str)
                or not entry_session_id.strip()
                or entry_session_id.strip() != entry_session_id
            ):
                raise MemoryAdapterError(
                    "SERIALIZATION_ERROR",
                    request_id,
                    "memory adapter returned an entry with a missing or invalid "
                    "session_id",
                )
            if session_id is not None and entry_session_id != session_id:
                raise MemoryAdapterError(
                    "SCOPE_VIOLATION",
                    request_id,
                    "memory adapter returned an entry outside the requested "
                    "session scope",
                )
            raw_content = raw.get("content")
            try:
                raw_content_bytes = (
                    len(raw_content.encode("utf-8"))
                    if isinstance(raw_content, str)
                    else MAX_CONTENT_BYTES + 1
                )
            except UnicodeEncodeError:
                raw_content_bytes = MAX_CONTENT_BYTES + 1
            if raw_content_bytes > MAX_CONTENT_BYTES:
                raise MemoryAdapterError(
                    "SERIALIZATION_ERROR",
                    request_id,
                    "memory adapter returned content exceeding the 8192-byte UTF-8 limit",
                )
            try:
                entries.append(
                    RetrievedMemory(
                        memory_id=str(raw["memory_id"]),
                        work_item_id=entry_work_item_id,
                        session_id=entry_session_id,
                        content=raw_content,
                        provenance=dict(raw.get("provenance") or {}),
                        created_at=str(raw["created_at"]),
                        score=float(raw["score"]),
                    )
                )
            except (KeyError, TypeError, ValueError) as exc:
                raise MemoryAdapterError(
                    "SERIALIZATION_ERROR",
                    request_id,
                    "memory adapter entry is malformed: %s" % exc,
                )
        return RetrieveResult(entries=tuple(entries))
