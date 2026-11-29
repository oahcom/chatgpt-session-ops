"""Client for the Memory Adapter (MA) JSON Lines protocol, contract v0.1.

SO owns WorkItem identity and lifecycle; MA owns memory persistence and
retrieval. This client only speaks the frozen protocol in
``references/memory-adapter-contract-v0.1.md``.

No shell, no retry, no network, no MCP, no third-party dependency.
"""

from __future__ import annotations

import json
import math
import os
import selectors
import signal
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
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
MAX_JSON_DEPTH = 64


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
    if not isinstance(value, str) or not value or value.isspace():
        return False
    try:
        return _utf8_size_bounded(value, limit) <= limit
    except ValueError:
        return False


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

    validate(value, 0)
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
    return parsed.version == 4 and str(parsed) == value[3:].lower()


def _valid_utc_timestamp(value: Any) -> bool:
    if not isinstance(value, str) or "T" not in value:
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
    command: Sequence[str], request: bytes | bytearray, timeout_seconds: float
) -> tuple[int, bytearray, bytearray, bool, bool, bool]:
    """Run one adapter call with hard byte caps and a single monotonic deadline."""
    if os.name == "posix":
        return _run_bounded_process_posix(command, request, timeout_seconds)
    return _run_bounded_process_threaded(command, request, timeout_seconds)


def _run_bounded_process_posix(
    command: Sequence[str], request: bytes | bytearray, timeout_seconds: float
) -> tuple[int, bytearray, bytearray, bool, bool, bool]:
    """Use nonblocking pipes so inherited pipe holders cannot extend the deadline."""
    deadline = time.monotonic() + max(0.0, float(timeout_seconds))
    if not all(hasattr(os, name) for name in ("waitid", "P_PID", "WEXITED", "WNOHANG", "WNOWAIT")):
        raise OSError("safe POSIX process-group cleanup requires waitid(WNOWAIT)")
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
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (OSError, ProcessLookupError):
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
                except ChildProcessError:
                    io_error = True
                    break
                if child_state is not None and child_state.si_pid == process.pid:
                    stop_group()
                    break
                time.sleep(min(0.01, remaining))

        if timed_out or overflow or io_error:
            stop_group()

        if process.returncode is None:
            try:
                process.wait(timeout=1.0 if timed_out or overflow or io_error else max(0.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                timed_out = True
                stop_group()
                process.kill()
                process.wait(timeout=1.0)

        if timed_out or overflow or io_error:
            stop_group()
            try:
                process.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=1.0)
    except BaseException:
        if process.returncode is None:
            stop_group()
            try:
                process.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=1.0)
        raise
    finally:
        for pipe in (process.stdin, process.stdout, process.stderr):
            if pipe is not None:
                close_pipe(pipe)
        selector.close()

    return process.returncode, stdout, stderr, timed_out, overflow, io_error


def _assign_windows_job(process):
    """Contain a suspended Windows child and all descendants in a kill-on-close Job."""
    import ctypes
    from ctypes import wintypes

    class IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_ulonglong),
            ("WriteOperationCount", ctypes.c_ulonglong),
            ("OtherOperationCount", ctypes.c_ulonglong),
            ("ReadTransferCount", ctypes.c_ulonglong),
            ("WriteTransferCount", ctypes.c_ulonglong),
            ("OtherTransferCount", ctypes.c_ulonglong),
        ]

    class BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_longlong),
            ("PerJobUserTimeLimit", ctypes.c_longlong),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", BASIC_LIMIT_INFORMATION),
            ("IoInfo", IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    kernel32 = None
    job = None
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE, wintypes.INT, wintypes.LPVOID, wintypes.DWORD
        ]
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel32.ResumeThread.argtypes = [wintypes.HANDLE]
        kernel32.ResumeThread.restype = wintypes.DWORD
        kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel32.TerminateJobObject.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            raise ctypes.WinError(ctypes.get_last_error())
        limits = EXTENDED_LIMIT_INFORMATION()
        limits.BasicLimitInformation.LimitFlags = 0x00002000  # KILL_ON_JOB_CLOSE
        if not kernel32.SetInformationJobObject(
            job, 9, ctypes.byref(limits), ctypes.sizeof(limits)
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        if not kernel32.AssignProcessToJobObject(job, wintypes.HANDLE(int(process._handle))):
            raise ctypes.WinError(ctypes.get_last_error())
        if kernel32.ResumeThread(wintypes.HANDLE(int(process._thread))) == 0xFFFFFFFF:
            raise ctypes.WinError(ctypes.get_last_error())
        return job, kernel32
    except BaseException:
        if kernel32 is not None and job:
            kernel32.TerminateJobObject(job, 1)
            kernel32.CloseHandle(job)
        try:
            process.kill()
            process.wait(timeout=1.0)
        except (OSError, subprocess.TimeoutExpired):
            pass
        raise


def _windows_job_active_processes(job, kernel32) -> int:
    """Return the active process count for a Job Object after its root exits."""
    import ctypes
    from ctypes import wintypes

    class BASIC_ACCOUNTING_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("TotalUserTime", ctypes.c_longlong),
            ("TotalKernelTime", ctypes.c_longlong),
            ("ThisPeriodTotalUserTime", ctypes.c_longlong),
            ("ThisPeriodTotalKernelTime", ctypes.c_longlong),
            ("TotalPageFaultCount", wintypes.DWORD),
            ("TotalProcesses", wintypes.DWORD),
            ("ActiveProcesses", wintypes.DWORD),
            ("TotalTerminatedProcesses", wintypes.DWORD),
        ]

    kernel32.QueryInformationJobObject.argtypes = [
        wintypes.HANDLE, wintypes.INT, wintypes.LPVOID, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryInformationJobObject.restype = wintypes.BOOL
    info = BASIC_ACCOUNTING_INFORMATION()
    returned = wintypes.DWORD()
    if not kernel32.QueryInformationJobObject(
        job, 1, ctypes.byref(info), ctypes.sizeof(info), ctypes.byref(returned)
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    return int(info.ActiveProcesses)


def _run_bounded_process_threaded(
    command: Sequence[str], request: bytes | bytearray, timeout_seconds: float
) -> tuple[int, bytearray, bytearray, bool, bool, bool]:
    """Windows pipe workers share the deadline; a Job contains the full child tree."""
    from ctypes import wintypes

    deadline = time.monotonic() + max(0.0, float(timeout_seconds))
    process = subprocess.Popen(
        list(command), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, shell=False, bufsize=0,
        creationflags=0x00000004,  # CREATE_SUSPENDED; assign Job before child code runs.
    )
    job, kernel32 = _assign_windows_job(process)
    overflow = threading.Event()
    io_error = threading.Event()
    output: dict[str, bytearray] = {"stdout": bytearray(), "stderr": bytearray()}

    def stop_group() -> None:
        if not kernel32.TerminateJobObject(job, 1):
            io_error.set()
            try:
                process.kill()
            except OSError:
                pass

    def cancel_blocked_worker(thread: threading.Thread) -> None:
        if not thread.is_alive() or thread.native_id is None:
            return
        kernel32.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenThread.restype = wintypes.HANDLE
        kernel32.CancelSynchronousIo.argtypes = [wintypes.HANDLE]
        kernel32.CancelSynchronousIo.restype = wintypes.BOOL
        handle = kernel32.OpenThread(0x0001, False, thread.native_id)  # THREAD_TERMINATE
        if handle:
            try:
                if not kernel32.CancelSynchronousIo(handle):
                    # ERROR_NOT_FOUND means no synchronous operation was pending;
                    # the subsequent join determines whether cancellation mattered.
                    pass
            finally:
                if not kernel32.CloseHandle(handle):
                    io_error.set()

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
        except OSError:
            io_error.set()
            stop_group()
        finally:
            output[name] = chunks
            try:
                pipe.close()
            except (OSError, ValueError):
                pass

    def write_request() -> None:
        try:
            offset = 0
            view = memoryview(request)
            while offset < len(view):
                written = process.stdin.write(view[offset:])
                if written is None or written <= 0:
                    io_error.set()
                    stop_group()
                    break
                offset += written
            process.stdin.flush()
        except (BrokenPipeError, OSError):
            io_error.set()
            stop_group()
        finally:
            try:
                process.stdin.close()
            except (OSError, ValueError):
                pass

    stdout_thread = threading.Thread(
        target=drain, args=("stdout", process.stdout, MAX_STDOUT_BYTES), daemon=True
    )
    stderr_thread = threading.Thread(
        target=drain, args=("stderr", process.stderr, MAX_STDERR_BYTES), daemon=True
    )
    writer = threading.Thread(target=write_request, daemon=True)
    timed_out = False
    try:
        stdout_thread.start()
        stderr_thread.start()
        writer.start()
        try:
            process.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            timed_out = True
            stop_group()
            process.wait(timeout=1.0)
        if overflow.is_set() or io_error.is_set():
            stop_group()
            process.wait(timeout=1.0)
        for thread in (writer, stdout_thread, stderr_thread):
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
        if writer.is_alive() or stdout_thread.is_alive() or stderr_thread.is_alive():
            timed_out = True
            stop_group()
            process.wait(timeout=1.0)
            for thread in (writer, stdout_thread, stderr_thread):
                thread.join(timeout=1.0)
        if process.returncode is None:
            process.wait(timeout=1.0)
        if not timed_out and not overflow.is_set() and not io_error.is_set():
            try:
                if _windows_job_active_processes(job, kernel32) != 0:
                    io_error.set()
                    stop_group()
            except OSError:
                io_error.set()
                stop_group()
    finally:
        # Closing/terminating the Job is the final containment boundary. It also
        # closes inherited pipe handles so blocked synchronous workers can exit.
        stop_group()
        if process.returncode is None:
            try:
                process.wait(timeout=1.0)
            except (OSError, subprocess.TimeoutExpired):
                pass
        cleanup_deadline = time.monotonic() + 1.0
        for thread in (writer, stdout_thread, stderr_thread):
            if thread.ident is not None:
                thread.join(timeout=max(0.0, cleanup_deadline - time.monotonic()))
        for thread in (writer, stdout_thread, stderr_thread):
            if thread.is_alive():
                cancel_blocked_worker(thread)
        cleanup_deadline = time.monotonic() + 1.0
        for thread in (writer, stdout_thread, stderr_thread):
            if thread.is_alive():
                thread.join(timeout=max(0.0, cleanup_deadline - time.monotonic()))
            if thread.is_alive():
                io_error.set()
        for pipe in (process.stdin, process.stdout, process.stderr):
            try:
                pipe.close()
            except (OSError, ValueError):
                io_error.set()
        if not kernel32.CloseHandle(job):
            io_error.set()

    return (process.returncode, output["stdout"], output["stderr"],
            timed_out, overflow.is_set(), io_error.is_set())


class MemoryAdapterClient:
    def __init__(
        self,
        command: Sequence[str],
        *,
        timeout_seconds: float = 10.0,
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
        self.command = tuple(command)
        self.timeout_seconds = timeout_value

    # -- protocol ---------------------------------------------------------

    def _invoke(
        self,
        operation: str,
        payload: dict[str, Any],
        request_id: str,
    ) -> dict[str, Any]:
        if not _valid_nonempty_text(request_id, MAX_REQUEST_ID_BYTES):
            raise MemoryAdapterError("INVALID_REQUEST", None, "request_id must be a non-empty string")
        try:
            request_id_bytes = _utf8_size_bounded(request_id, MAX_REQUEST_ID_BYTES)
        except ValueError as exc:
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
        if not content or content.isspace():
            raise MemoryAdapterError("INVALID_CONTENT", None, "content must be a non-empty string")
        if not isinstance(provenance, MemoryProvenance):
            raise MemoryAdapterError("INVALID_PROVENANCE", None, "provenance must be a MemoryProvenance value")
        if (not _valid_nonempty_text(provenance.source_type, MAX_REQUEST_BYTES)
                or not _valid_nonempty_text(provenance.source_id, MAX_REQUEST_BYTES)
                or not _valid_nonempty_text(provenance.captured_at, MAX_REQUEST_BYTES)
                or not _valid_utc_timestamp(provenance.captured_at)):
            raise MemoryAdapterError("INVALID_PROVENANCE", None, "provenance requires source_type, source_id, and a UTC RFC3339 captured_at")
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
        if not _valid_work_item_id(work_item_id):
            raise MemoryAdapterError("INVALID_ID", None, "work_item_id must be wi_ followed by a UUIDv4")
        if session_id is not None and not _valid_nonempty_text(session_id, MAX_REQUEST_BYTES):
            raise MemoryAdapterError("INVALID_ID", None, "session_id must be a non-empty string when supplied")
        if not isinstance(query, str):
            raise MemoryAdapterError("INVALID_REQUEST", None, "query must be a non-empty string")
        try:
            query_bytes = _utf8_size_bounded(query, MAX_QUERY_BYTES)
        except ValueError as exc:
            raise MemoryAdapterError("INVALID_REQUEST", None, str(exc))
        if query_bytes > MAX_QUERY_BYTES:
            raise MemoryAdapterError("INVALID_REQUEST", None, "query exceeds the 8192-byte UTF-8 limit")
        if not query or query.isspace():
            raise MemoryAdapterError("INVALID_REQUEST", None, "query must be a non-empty string")
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= MAX_RESULTS:
            raise MemoryAdapterError("INVALID_REQUEST", None, "limit must be between 1 and 50")
        if not _is_finite_unit_interval(threshold):
            raise MemoryAdapterError("INVALID_REQUEST", None, "threshold must be a finite number between 0 and 1")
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
            if not isinstance(entry_work_item_id, str) or entry_work_item_id != work_item_id:
                raise MemoryAdapterError(
                    "SCOPE_VIOLATION",
                    request_id,
                    "memory adapter returned an entry outside the requested "
                    "work item scope",
                )
            entry_session_id = raw.get("session_id")
            if not _valid_nonempty_text(entry_session_id, MAX_REQUEST_BYTES):
                raise MemoryAdapterError(
                    "SERIALIZATION_ERROR", request_id,
                    "memory adapter returned an entry without a valid session_id",
                )
            if session_id is not None and entry_session_id != session_id:
                raise MemoryAdapterError(
                    "SCOPE_VIOLATION", request_id,
                    "memory adapter returned an entry outside the requested session scope",
                )
            memory_id = raw.get("memory_id")
            if not _valid_nonempty_text(memory_id, MAX_REQUEST_ID_BYTES):
                raise MemoryAdapterError("SERIALIZATION_ERROR", request_id, "entry is malformed: invalid memory_id")
            raw_content = raw.get("content")
            try:
                raw_content_bytes = _utf8_size_bounded(raw_content, MAX_CONTENT_BYTES) if isinstance(raw_content, str) else MAX_CONTENT_BYTES + 1
            except ValueError:
                raw_content_bytes = MAX_CONTENT_BYTES + 1
            if raw_content_bytes > MAX_CONTENT_BYTES or not raw_content or raw_content.isspace():
                raise MemoryAdapterError(
                    "SERIALIZATION_ERROR", request_id,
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
