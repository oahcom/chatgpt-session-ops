"""Interruptible loopback HTTP transport and process-group lifecycle helpers."""

from __future__ import annotations

import ctypes
import errno
import http.client
import json
import os
import re
import select
import signal
import socket
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence

from .gemini_config import GeminiNodeConfig, validate_loopback_bridge_url

_PRE_SUBMIT_ERROR_CODES = frozenset({
    "GEMINI_NO_HEALTHY_SLOTS",
    "GEMINI_BRIDGE_OVERLOADED",
    "GEMINI_CLIENTS_BUSY",
    "GEMINI_TASK_LIMIT",
    "EXTENSION_DISCONNECTED",
    "SEND_BUTTON_NOT_READY",
    "TAB_NOT_FOUND",
})

_SOFT_RATE_LIMIT_REPLY_RES = (
    re.compile(r"too\s+many\s+tasks\s+running", re.IGNORECASE),
    re.compile(r"please\s+wait\s+for\s+some\s+to\s+complete", re.IGNORECASE),
    re.compile(r"reached\s+your\s+(?:task|usage|message)\s+limit", re.IGNORECASE),
    re.compile(r"something\s+went\s+wrong.*try\s+again", re.IGNORECASE | re.DOTALL),
    re.compile(r"\b(?:gemini_task_limit|resource_exhausted)\b", re.IGNORECASE),
)

_PR_SET_PDEATHSIG = 1


@dataclass(frozen=True)
class GeminiBridgeResult:
    reply_text: str
    chat_id: str | None
    chat_url: str | None
    account: str | None
    http_status: int
    latency_ms: int


class GeminiBridgeError(RuntimeError):
    """Structured error from a Gemini bridge call with explicit pre_submit boundary."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str,
        pre_submit: bool,
        retryable: bool,
        http_status: int | None = None,
        interrupted: bool = False,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.pre_submit = bool(pre_submit)
        self.retryable = bool(retryable)
        self.http_status = http_status
        self.interrupted = bool(interrupted)


def _linux_set_pdeathsig() -> None:
    if os.name != "posix" or not hasattr(os, "uname"):
        return
    if os.uname().sysname.lower() != "linux":
        return
    try:
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        libc.prctl(_PR_SET_PDEATHSIG, signal.SIGTERM, 0, 0, 0)
    except OSError:
        return


def spawn_managed_subprocess(
    cmd: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    cwd: str | None = None,
    stdout: Any = subprocess.PIPE,
    stderr: Any = subprocess.PIPE,
) -> subprocess.Popen[bytes]:
    """Spawn a child in its own process group with Linux PR_SET_PDEATHSIG."""
    kwargs: dict[str, Any] = {
        "env": dict(env) if env is not None else None,
        "cwd": cwd,
        "stdout": stdout,
        "stderr": stderr,
    }
    if os.name == "posix":
        kwargs["start_new_session"] = True
        kwargs["preexec_fn"] = _linux_set_pdeathsig
    return subprocess.Popen(list(cmd), **kwargs)


def terminate_process_group(
    proc: subprocess.Popen[Any],
    *,
    grace_seconds: float = 2.0,
) -> None:
    """Terminate an entire child/grandchild process group cleanly, escalating to SIGKILL."""
    if proc.poll() is not None:
        return
    if os.name != "posix":
        proc.terminate()
        try:
            proc.wait(timeout=grace_seconds)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=2.0)
        return
    try:
        pgid = os.getpgid(proc.pid)
    except ProcessLookupError:
        return
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        proc.wait(timeout=max(0.1, grace_seconds))
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    try:
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        pass


class _InterruptibleHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection that registers its socket before connect() for immediate SIGTERM abort."""

    def __init__(
        self,
        host: str,
        port: int,
        *,
        timeout: float,
        register_socket: Callable[[socket.socket], None],
        unregister_socket: Callable[[socket.socket | None], None],
        shutdown_event: threading.Event,
    ) -> None:
        super().__init__(host, port, timeout=timeout)
        self._register_socket = register_socket
        self._unregister_socket = unregister_socket
        self._shutdown_event = shutdown_event

    def connect(self) -> None:
        family = socket.AF_INET6 if ":" in self.host else socket.AF_INET
        sock = socket.socket(family, socket.SOCK_STREAM)
        self._register_socket(sock)
        deadline = time.monotonic() + float(self.timeout or 3.0)
        try:
            sock.setblocking(False)
            addr = (self.host, self.port, 0, 0) if family == socket.AF_INET6 else (self.host, self.port)
            err = sock.connect_ex(addr)
            if err not in (0, errno.EINPROGRESS, errno.EWOULDBLOCK, errno.EAGAIN):
                raise OSError(err, os.strerror(err))
            if err != 0:
                while True:
                    if self._shutdown_event.is_set():
                        raise OSError("worker interrupted during TCP connect")
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise socket.timeout("TCP connect timeout")
                    try:
                        _, writable, _ = select.select([], [sock], [], min(0.25, remaining))
                    except (OSError, ValueError) as exc:
                        if self._shutdown_event.is_set():
                            raise OSError("worker interrupted during TCP connect") from exc
                        raise OSError(f"TCP connect select failed: {exc}") from exc
                    if writable:
                        so_err = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                        if so_err != 0:
                            raise OSError(so_err, os.strerror(so_err))
                        break
            sock.setblocking(True)
            sock.settimeout(self.timeout)
            self.sock = sock
        except BaseException:
            self._unregister_socket(sock)
            try:
                sock.close()
            except OSError:
                pass
            raise


def _is_soft_rate_limit_reply(text: str) -> bool:
    sample = text.strip()
    if len(sample) > 600:
        return False
    return any(pattern.search(sample) for pattern in _SOFT_RATE_LIMIT_REPLY_RES)


class InterruptibleHTTPClient:
    """Loopback-only, proxy-bypassing, SIGTERM-interruptible Gemini bridge HTTP client."""

    def __init__(
        self,
        *,
        shutdown_event: threading.Event,
        max_reply_bytes: int = 2097152,
        bridge_token: str | None = None,
        forbidden_port: int = 8791,
    ) -> None:
        self._shutdown_event = shutdown_event
        self._max_reply_bytes = max(65536, int(max_reply_bytes))
        self._bridge_token = bridge_token
        self._forbidden_port = int(forbidden_port)
        self._sock_lock = threading.Lock()
        self._active_sockets: set[socket.socket] = set()

    def _register_socket(self, sock: socket.socket) -> None:
        with self._sock_lock:
            self._active_sockets.add(sock)
        if self._shutdown_event.is_set():
            self._force_close_socket(sock)

    def _unregister_socket(self, sock: socket.socket | None) -> None:
        if sock is None:
            return
        with self._sock_lock:
            self._active_sockets.discard(sock)

    @staticmethod
    def _force_close_socket(sock: socket.socket) -> None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass

    def close_active_sockets(self) -> int:
        """Forcibly close all in-flight sockets so blocked recv/connect wake immediately."""
        with self._sock_lock:
            sockets = list(self._active_sockets)
            self._active_sockets.clear()
        for sock in sockets:
            self._force_close_socket(sock)
        return len(sockets)

    def _headers(self, *, json_body: bool = False) -> dict[str, str]:
        headers = {"Connection": "close"}
        if json_body:
            headers["Content-Type"] = "application/json; charset=utf-8"
        if self._bridge_token:
            headers["X-SO-MCP-Bridge-Token"] = self._bridge_token
        return headers

    def _wait_readable(self, sock: socket.socket, deadline: float) -> None:
        while True:
            if self._shutdown_event.is_set():
                raise GeminiBridgeError(
                    "worker interrupted by shutdown signal",
                    error_code="WORKER_INTERRUPTED",
                    pre_submit=False,
                    retryable=False,
                    interrupted=True,
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise socket.timeout("deadline exceeded")
            slice_sec = min(0.25, remaining)
            try:
                ready, _, _ = select.select([sock], [], [], slice_sec)
            except (OSError, ValueError) as exc:
                if self._shutdown_event.is_set():
                    raise GeminiBridgeError(
                        "worker interrupted by shutdown signal",
                        error_code="WORKER_INTERRUPTED",
                        pre_submit=False,
                        retryable=False,
                        interrupted=True,
                    ) from exc
                raise
            if ready:
                return

    def _read_bounded_body(
        self,
        response: http.client.HTTPResponse,
        sock: socket.socket | None,
        deadline: float,
    ) -> bytes:
        chunks: list[bytes] = []
        total = 0
        while True:
            if self._shutdown_event.is_set():
                raise GeminiBridgeError(
                    "worker interrupted while reading response",
                    error_code="WORKER_INTERRUPTED",
                    pre_submit=False,
                    retryable=False,
                    interrupted=True,
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise socket.timeout("total response deadline exceeded")
            if sock is not None:
                try:
                    # Set full remaining deadline so Python's SocketIO is never
                    # poisoned by an intermediate short timeout; SIGTERM wakes
                    # blocked recv() immediately via close_active_sockets().
                    sock.settimeout(remaining)
                except OSError:
                    pass
            chunk = response.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > self._max_reply_bytes:
                raise GeminiBridgeError(
                    f"Gemini bridge response exceeded {self._max_reply_bytes} bytes",
                    error_code="RESPONSE_TOO_LARGE",
                    pre_submit=False,
                    retryable=False,
                    http_status=response.status,
                )
            chunks.append(chunk)
        return b"".join(chunks)

    def probe_health(self, node: GeminiNodeConfig, *, timeout_sec: float) -> dict[str, Any]:
        """Probe GET /health on a loopback bridge node."""
        validate_loopback_bridge_url(node.url, forbidden_port=self._forbidden_port)
        if self._shutdown_event.is_set():
            raise GeminiBridgeError(
                "shutdown in progress",
                error_code="WORKER_INTERRUPTED",
                pre_submit=True,
                retryable=False,
                interrupted=True,
            )
        conn = _InterruptibleHTTPConnection(
            node.host,
            node.port,
            timeout=timeout_sec,
            register_socket=self._register_socket,
            unregister_socket=self._unregister_socket,
            shutdown_event=self._shutdown_event,
        )
        sock: socket.socket | None = None
        deadline = time.monotonic() + timeout_sec
        try:
            conn.connect()
            sock = conn.sock
            conn.request("GET", "/health", headers=self._headers())
            if sock is not None:
                self._wait_readable(sock, deadline)
            resp = conn.getresponse()
            if 300 <= resp.status < 400:
                raise GeminiBridgeError(
                    f"unexpected redirect {resp.status} from {node.url}/health",
                    error_code="INVALID_BRIDGE_RESPONSE",
                    pre_submit=True,
                    retryable=True,
                    http_status=resp.status,
                )
            body = self._read_bounded_body(resp, sock, deadline)
            if resp.status != 200:
                raise GeminiBridgeError(
                    f"health probe HTTP {resp.status}",
                    error_code="BRIDGE_UNHEALTHY",
                    pre_submit=True,
                    retryable=True,
                    http_status=resp.status,
                )
            parsed = json.loads(body.decode("utf-8", errors="replace"))
            if not isinstance(parsed, dict):
                raise GeminiBridgeError(
                    "health probe returned non-object JSON",
                    error_code="INVALID_BRIDGE_RESPONSE",
                    pre_submit=True,
                    retryable=True,
                    http_status=resp.status,
                )
            return parsed
        except GeminiBridgeError:
            raise
        except (OSError, http.client.HTTPException, ValueError) as exc:
            raise GeminiBridgeError(
                f"health probe failed: {type(exc).__name__}: {exc}",
                error_code="BRIDGE_UNREACHABLE",
                pre_submit=True,
                retryable=True,
            ) from exc
        finally:
            self._unregister_socket(sock)
            try:
                conn.close()
            except Exception:
                pass

    def send_prompt(
        self,
        node: GeminiNodeConfig,
        *,
        prompt: str,
        connect_timeout_sec: float,
        first_byte_timeout_sec: float,
        total_timeout_sec: float,
        on_before_post: Callable[[], None] | None = None,
    ) -> GeminiBridgeResult:
        """Send a single-turn newChat POST /send to a Gemini bridge node.

        on_before_post() is invoked AFTER TCP connect succeeds and BEFORE the
        first HTTP POST byte is written, guaranteeing durable POST_STARTED order.
        """
        validate_loopback_bridge_url(node.url, forbidden_port=self._forbidden_port)
        if self._shutdown_event.is_set():
            raise GeminiBridgeError(
                "worker shutting down before connect",
                error_code="WORKER_INTERRUPTED",
                pre_submit=True,
                retryable=True,
                interrupted=True,
            )
        t0 = time.monotonic()
        total_deadline = t0 + total_timeout_sec
        conn = _InterruptibleHTTPConnection(
            node.host,
            node.port,
            timeout=connect_timeout_sec,
            register_socket=self._register_socket,
            unregister_socket=self._unregister_socket,
            shutdown_event=self._shutdown_event,
        )
        sock: socket.socket | None = None
        post_started = False
        try:
            try:
                conn.connect()
                sock = conn.sock
            except (OSError, http.client.HTTPException) as exc:
                raise GeminiBridgeError(
                    f"bridge connect failed to {node.url}: {type(exc).__name__}: {exc}",
                    error_code="BRIDGE_CONNECT_FAILED",
                    pre_submit=True,
                    retryable=True,
                    interrupted=self._shutdown_event.is_set(),
                ) from exc

            if self._shutdown_event.is_set():
                raise GeminiBridgeError(
                    "worker shutting down before POST",
                    error_code="WORKER_INTERRUPTED",
                    pre_submit=True,
                    retryable=True,
                    interrupted=True,
                )

            payload = json.dumps(
                {
                    "prompt": prompt,
                    "newChat": True,
                    "timeoutMs": int(total_timeout_sec * 1000),
                },
                ensure_ascii=False,
            ).encode("utf-8")

            if on_before_post is not None:
                on_before_post()
            post_started = True

            conn.request("POST", "/send", body=payload, headers=self._headers(json_body=True))
            first_byte_deadline = min(total_deadline, time.monotonic() + first_byte_timeout_sec)
            if sock is not None:
                self._wait_readable(sock, first_byte_deadline)
            resp = conn.getresponse()
            if 300 <= resp.status < 400:
                raise GeminiBridgeError(
                    f"unexpected redirect {resp.status} from {node.url}/send",
                    error_code="INVALID_BRIDGE_RESPONSE",
                    pre_submit=False,
                    retryable=False,
                    http_status=resp.status,
                )
            raw_body = self._read_bounded_body(resp, sock, total_deadline)
            latency_ms = int((time.monotonic() - t0) * 1000)

            parsed: dict[str, Any] | None = None
            try:
                candidate = json.loads(raw_body.decode("utf-8", errors="replace"))
                if isinstance(candidate, dict):
                    parsed = candidate
            except ValueError:
                parsed = None

            if resp.status == 200 and parsed and parsed.get("ok") is not False:
                reply_text = str(
                    parsed.get("reply")
                    or parsed.get("text")
                    or parsed.get("response")
                    or ""
                ).strip()
                if not reply_text:
                    raise GeminiBridgeError(
                        "Gemini bridge returned empty reply body",
                        error_code="EMPTY_BRIDGE_REPLY",
                        pre_submit=False,
                        retryable=False,
                        http_status=200,
                    )
                if _is_soft_rate_limit_reply(reply_text):
                    raise GeminiBridgeError(
                        "Gemini bridge returned soft rate-limit text in HTTP 200 body",
                        error_code="GEMINI_SOFT_RATE_LIMIT",
                        pre_submit=False,
                        retryable=False,
                        http_status=200,
                    )
                chat_id = parsed.get("chatId") or parsed.get("conversationId")
                chat_url = parsed.get("url") or parsed.get("chatUrl")
                account = parsed.get("account")
                return GeminiBridgeResult(
                    reply_text=reply_text,
                    chat_id=str(chat_id).strip() if chat_id else None,
                    chat_url=str(chat_url).strip() if chat_url else None,
                    account=str(account).strip() if account else None,
                    http_status=200,
                    latency_ms=latency_ms,
                )

            err_code = str(
                (parsed or {}).get("errorCode")
                or (parsed or {}).get("code")
                or f"HTTP_{resp.status}"
            ).strip()
            err_msg = str((parsed or {}).get("error") or err_code)[:400]
            explicit_pre_submit = (parsed or {}).get("preSubmit") is True
            if resp.status in (400, 401, 403, 404):
                raise GeminiBridgeError(
                    f"bridge client/auth error HTTP {resp.status}: {err_msg}",
                    error_code=err_code,
                    pre_submit=False,
                    retryable=False,
                    http_status=resp.status,
                )
            is_pre_submit = bool(
                parsed is not None
                and (
                    explicit_pre_submit
                    or (
                        resp.status in (429, 502, 503)
                        and parsed.get("preSubmit") is not False
                        and err_code in _PRE_SUBMIT_ERROR_CODES
                    )
                )
            )
            raise GeminiBridgeError(
                f"bridge error HTTP {resp.status} ({err_code}): {err_msg}",
                error_code=err_code,
                pre_submit=is_pre_submit,
                retryable=is_pre_submit,
                http_status=resp.status,
            )
        except GeminiBridgeError:
            raise
        except (OSError, http.client.HTTPException) as exc:
            interrupted = self._shutdown_event.is_set()
            raise GeminiBridgeError(
                f"bridge transport failed ({type(exc).__name__}): {exc}",
                error_code="WORKER_INTERRUPTED" if interrupted else "BRIDGE_TRANSPORT_ERROR",
                pre_submit=not post_started,
                retryable=not post_started and not interrupted,
                interrupted=interrupted,
            ) from exc
        finally:
            self._unregister_socket(sock)
            try:
                conn.close()
            except Exception:
                pass
