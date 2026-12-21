"""Thin HTTP transport and ordered failover for the local Gemini Bridge."""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable

from .gemini_config import (
    GeminiNodeConfig,
    GeminiRuntimeConfig,
    validate_loopback_bridge_url,
)


class GeminiBridgeError(RuntimeError):
    def __init__(self, code: str, message: str, *, pre_submit: bool,
                 http_status: int | None = None, retryable: bool = False,
                 node_url: str | None = None) -> None:
        self.code, self.message, self.pre_submit = code, message, pre_submit
        self.http_status, self.retryable, self.node_url = http_status, retryable, node_url
        super().__init__(f"{code}: {message}")


@dataclass(frozen=True)
class GeminiDispatchResult:
    node_url: str
    reply: str
    bridge_chat_id: str | None
    bridge_chat_url: str | None
    http_status: int
    latency_ms: int


@dataclass(frozen=True)
class GeminiSubmitResult:
    node_url: str
    status: str
    bridge_chat_id: str | None
    bridge_chat_url: str | None
    http_status: int
    latency_ms: int
    reply: str | None = None
    prev_model_count: int = 0


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class GeminiChannelRouter:
    def __init__(self, config: GeminiRuntimeConfig) -> None:
        self.config = config
        for node in config.nodes:
            validate_loopback_bridge_url(node.url, forbidden_port=config.forbidden_port)
        self._nodes = tuple(n for _, n in sorted(
            enumerate(config.nodes), key=lambda x: (-x[1].priority, x[0])))
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._active: dict[str, int] = {n.url: 0 for n in self._nodes}
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirectHandler())
        self._failures: dict[str, int] = {}
        self._cooldown_until: dict[str, float] = {}
        self._health_cache: dict[str, tuple[float, bool]] = {}
        self._stop_event = threading.Event()

    def _redact(self, message: str) -> str:
        token = self.config.bridge_token
        return message.replace(token, "[REDACTED]") if token else message

    def _request(self, url: str, method: str, *, body: bytes | None = None,
                 timeout: float, limit: int) -> tuple[bytes, int]:
        headers = {"Accept": "application/json"}
        if self.config.bridge_token:
            headers["Authorization"] = f"Bearer {self.config.bridge_token}"
        if body is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        with self._opener.open(req, timeout=timeout) as response:
            raw = response.read(limit + 1)
            if len(raw) > limit:
                raise ValueError("response exceeded configured byte limit")
            return raw, response.status

    def _record_failure(self, url: str) -> None:
        with self._lock:
            count = self._failures.get(url, 0) + 1
            self._failures[url] = count
            if count >= self.config.cb_failure_threshold:
                self._cooldown_until[url] = time.monotonic() + self.config.cb_cooldown_sec

    def _reset_failure(self, url: str) -> None:
        with self._lock:
            self._failures.pop(url, None)
            self._cooldown_until.pop(url, None)

    def _acquire_slot(self, node: GeminiNodeConfig) -> bool:
        deadline = time.monotonic() + self.config.queue_wait_timeout_sec
        with self._cond:
            while True:
                if self._stop_event.is_set():
                    raise GeminiBridgeError(
                        "ROUTER_CLOSED", "Gemini router is closed", pre_submit=True)
                if self._active[node.url] < node.max_concurrency:
                    self._active[node.url] += 1
                    return True
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(remaining)

    def _release_slot(self, node: GeminiNodeConfig) -> None:
        with self._cond:
            self._active[node.url] -= 1
            self._cond.notify_all()

    def is_node_healthy(self, node: GeminiNodeConfig, *, force: bool = False) -> bool:
        now = time.monotonic()
        with self._lock:
            cached = self._health_cache.get(node.url)
            if not force and cached and now - cached[0] < self.config.health_interval_sec:
                return cached[1]
        healthy = False
        try:
            raw, _ = self._request(node.url.rstrip("/") + "/health", "GET",
                timeout=self.config.health_timeout_sec, limit=65536)
            data = json.loads(raw)
            if isinstance(data, dict):
                healthy = ((data.get("ok") is True or data.get("healthy") is True)
                           and data.get("extensionConnected") is not False)
                mem = data.get("memAvailableMB", data.get("free_mb"))
                if isinstance(mem, (int, float)) and mem < self.config.local_min_free_mb:
                    healthy = False
        except urllib.error.HTTPError as exc:
            try:
                pass
            finally:
                exc.close()
        except Exception:
            pass
        with self._lock:
            self._health_cache[node.url] = (now, healthy)
        return healthy

    def get_state(self, node_url: str, conv: str) -> dict[str, Any]:
        validate_loopback_bridge_url(node_url, forbidden_port=self.config.forbidden_port)
        url = node_url.rstrip("/") + "/state?" + urllib.parse.urlencode({"conv": conv})
        try:
            raw, _ = self._request(url, "GET", timeout=self.config.total_timeout_sec,
                                   limit=self.config.max_reply_bytes)
        except urllib.error.HTTPError as exc:
            try:
                raise
            finally:
                exc.close()
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("invalid bridge state response")
        return data

    def probe(
        self,
        node_url: str,
        conv: str,
        *,
        prev_model_count: int = 0,
        prev_model_text: str = "",
    ) -> dict[str, Any]:
        validate_loopback_bridge_url(node_url, forbidden_port=self.config.forbidden_port)
        payload: dict[str, Any] = {"conv": conv, "prevModelCount": max(0, int(prev_model_count))}
        if prev_model_text:
            payload["prevModelText"] = prev_model_text[:65536]
        url = node_url.rstrip("/") + "/probe"
        try:
            raw, _ = self._request(
                url,
                "POST",
                body=json.dumps(payload).encode("utf-8"),
                timeout=min(self.config.total_timeout_sec, 75.0),
                limit=self.config.max_reply_bytes,
            )
        except urllib.error.HTTPError as exc:
            code = exc.code
            detail = f"HTTP {code}"
            try:
                err_body = exc.read(4096)
                parsed_err = json.loads(err_body)
                if isinstance(parsed_err, dict) and isinstance(parsed_err.get("error"), str) and parsed_err["error"].strip():
                    detail = f"HTTP {code}: {parsed_err['error'].strip()}"
            except Exception:
                pass
            finally:
                exc.close()
            permanent = code in (400, 401, 403, 404, 405, 422)
            raise GeminiBridgeError(
                f"PROBE_HTTP_{code}",
                self._redact(detail),
                pre_submit=False,
                http_status=code,
                node_url=node_url,
                retryable=not permanent,
            ) from None
        try:
            data = json.loads(raw)
        except (ValueError, UnicodeDecodeError) as exc:
            raise GeminiBridgeError(
                "PROBE_INVALID_RESPONSE",
                self._redact(str(exc)),
                pre_submit=False,
                node_url=node_url,
                retryable=True,
            ) from None
        if not isinstance(data, dict):
            raise GeminiBridgeError(
                "PROBE_INVALID_RESPONSE",
                "invalid bridge probe response",
                pre_submit=False,
                node_url=node_url,
                retryable=True,
            )
        return data

    def close(self) -> None:
        self._stop_event.set()
        with self._cond:
            self._cond.notify_all()

    def _classify_http_error(self, exc: urllib.error.HTTPError,
                             node: GeminiNodeConfig) -> str:
        try:
            try:
                data = json.loads(exc.read(8192))
            except Exception:
                self._record_failure(node.url)
                raise GeminiBridgeError(
                    "OUTCOME_UNKNOWN", self._redact(f"HTTP {exc.code}"),
                    pre_submit=False, http_status=exc.code,
                    node_url=node.url) from None
            if (exc.code in (429, 502, 503, 504) and isinstance(data, dict)
                    and data.get("pre_submit") is True):
                self._record_failure(node.url)
                return self._redact(f"HTTP {exc.code}")
            self._record_failure(node.url)
            raise GeminiBridgeError(
                "OUTCOME_UNKNOWN", self._redact(f"HTTP {exc.code}"),
                pre_submit=False, http_status=exc.code,
                node_url=node.url) from None
        finally:
            exc.close()

    def _parse_send_response(self, raw: bytes, status: int,
                             node: GeminiNodeConfig, started: float) -> GeminiDispatchResult:
        try:
            data = json.loads(raw)
        except (ValueError, UnicodeDecodeError) as exc:
            self._record_failure(node.url)
            raise GeminiBridgeError("OUTCOME_UNKNOWN", self._redact(str(exc)),
                pre_submit=False, http_status=status, node_url=node.url) from None
        if (not isinstance(data, dict) or data.get("ok") is not True
                or not isinstance(data.get("reply"), str) or not data["reply"].strip()):
            self._record_failure(node.url)
            raise GeminiBridgeError("OUTCOME_UNKNOWN", "invalid bridge response",
                pre_submit=False, http_status=status, node_url=node.url)
        self._reset_failure(node.url)
        return GeminiDispatchResult(node.url, data["reply"], data.get("conv"),
            data.get("url"), status, int((time.monotonic() - started) * 1000))

    def _send_on_node(self, node: GeminiNodeConfig, prompt: str, new_chat: bool,
                      conv: str | None,
                      callback: Callable[[str], None] | None) -> GeminiDispatchResult | str:
        if self._stop_event.is_set():
            raise GeminiBridgeError("ROUTER_CLOSED", "Gemini router is closed",
                                    pre_submit=True)
        if callback is not None:
            try:
                callback(node.url)
            except Exception as exc:
                raise GeminiBridgeError("PRE_SUBMIT_CALLBACK_FAILED",
                    self._redact(str(exc)), pre_submit=True, node_url=node.url) from None
        payload = {"prompt": prompt, "newChat": bool(new_chat), "mode": "task"}
        if conv is not None:
            payload["conv"] = conv
        started = time.monotonic()
        try:
            raw, status = self._request(node.url.rstrip("/") + "/send", "POST",
                body=json.dumps(payload).encode("utf-8"),
                timeout=self.config.total_timeout_sec, limit=self.config.max_reply_bytes)
        except urllib.error.HTTPError as exc:
            return self._classify_http_error(exc, node)
        except ValueError as exc:
            self._record_failure(node.url)
            if str(exc) == "response exceeded configured byte limit":
                raise GeminiBridgeError("REPLY_TOO_LARGE",
                    "bridge reply exceeded max_reply_bytes", pre_submit=False,
                    node_url=node.url) from None
            raise GeminiBridgeError("OUTCOME_UNKNOWN", self._redact(str(exc)),
                pre_submit=False, node_url=node.url) from None
        except Exception as exc:
            self._record_failure(node.url)
            raise GeminiBridgeError("OUTCOME_UNKNOWN", self._redact(str(exc)),
                pre_submit=False, node_url=node.url) from None
        return self._parse_send_response(raw, status, node, started)

    def send(self, prompt: str, *, new_chat: bool = True, conv: str | None = None,
             on_before_send: Callable[[str], None] | None = None) -> GeminiDispatchResult:
        if self._stop_event.is_set():
            raise GeminiBridgeError("ROUTER_CLOSED", "Gemini router is closed",
                                    pre_submit=True)
        if not isinstance(prompt, str) or not prompt.strip():
            raise GeminiBridgeError("INVALID_PROMPT", "prompt must be a non-empty string",
                                    pre_submit=True)
        last_err_msg = None
        for node in self._nodes:
            with self._lock:
                cooling = time.monotonic() < self._cooldown_until.get(node.url, 0)
            if cooling or not self.is_node_healthy(node):
                continue
            if not self._acquire_slot(node):
                last_err_msg = "node concurrency limit reached"
                continue
            try:
                result = self._send_on_node(node, prompt, new_chat, conv, on_before_send)
                if isinstance(result, str):
                    last_err_msg = result
                    continue
                return result
            finally:
                self._release_slot(node)
        raise GeminiBridgeError("NO_HEALTHY_NODES",
            last_err_msg or "no healthy Gemini bridge nodes available",
            pre_submit=True, retryable=True)

    def _parse_submit_response(self, raw: bytes, status: int,
                               node: GeminiNodeConfig, started: float) -> GeminiSubmitResult:
        try:
            data = json.loads(raw)
        except (ValueError, UnicodeDecodeError) as exc:
            self._record_failure(node.url)
            raise GeminiBridgeError("OUTCOME_UNKNOWN", self._redact(str(exc)),
                pre_submit=False, http_status=status, node_url=node.url) from None
        if not isinstance(data, dict) or data.get("ok") is not True:
            self._record_failure(node.url)
            raise GeminiBridgeError("OUTCOME_UNKNOWN", "invalid bridge submit response",
                pre_submit=False, http_status=status, node_url=node.url)
        latency_ms = int((time.monotonic() - started) * 1000)
        chat_id = data.get("conv") or data.get("chatId")
        chat_url = data.get("url")
        reply = data.get("reply")
        if isinstance(reply, str) and reply.strip():
            self._reset_failure(node.url)
            return GeminiSubmitResult(
                node_url=node.url, status="complete",
                bridge_chat_id=chat_id, bridge_chat_url=chat_url,
                http_status=status, latency_ms=latency_ms, reply=reply,
            )
        if data.get("status") == "running" and isinstance(chat_id, str) and chat_id.strip():
            self._reset_failure(node.url)
            return GeminiSubmitResult(
                node_url=node.url, status="running",
                bridge_chat_id=chat_id.strip(), bridge_chat_url=chat_url,
                http_status=status, latency_ms=latency_ms, reply=None,
                prev_model_count=int(data.get("prevModelCount") or 0),
            )
        self._record_failure(node.url)
        raise GeminiBridgeError("OUTCOME_UNKNOWN", "invalid bridge submit response",
            pre_submit=False, http_status=status, node_url=node.url)

    def _submit_on_node(self, node: GeminiNodeConfig, prompt: str, new_chat: bool,
                        conv: str | None,
                        callback: Callable[[str], None] | None) -> GeminiSubmitResult | str:
        if self._stop_event.is_set():
            raise GeminiBridgeError("ROUTER_CLOSED", "Gemini router is closed",
                                    pre_submit=True)
        if callback is not None:
            try:
                callback(node.url)
            except Exception as exc:
                raise GeminiBridgeError("PRE_SUBMIT_CALLBACK_FAILED",
                    self._redact(str(exc)), pre_submit=True, node_url=node.url) from None
        payload: dict[str, Any] = {
            "prompt": prompt, "newChat": bool(new_chat), "mode": "task", "wait": False,
        }
        if conv is not None:
            payload["conv"] = conv
        started = time.monotonic()
        try:
            raw, status = self._request(
                node.url.rstrip("/") + "/send", "POST",
                body=json.dumps(payload).encode("utf-8"),
                timeout=min(self.config.total_timeout_sec, 120.0),
                limit=self.config.max_reply_bytes,
            )
        except urllib.error.HTTPError as exc:
            return self._classify_http_error(exc, node)
        except ValueError as exc:
            self._record_failure(node.url)
            if str(exc) == "response exceeded configured byte limit":
                raise GeminiBridgeError("REPLY_TOO_LARGE",
                    "bridge reply exceeded max_reply_bytes", pre_submit=False,
                    node_url=node.url) from None
            raise GeminiBridgeError("OUTCOME_UNKNOWN", self._redact(str(exc)),
                pre_submit=False, node_url=node.url) from None
        except Exception as exc:
            self._record_failure(node.url)
            raise GeminiBridgeError("OUTCOME_UNKNOWN", self._redact(str(exc)),
                pre_submit=False, node_url=node.url) from None
        return self._parse_submit_response(raw, status, node, started)

    def submit(self, prompt: str, *, new_chat: bool = True, conv: str | None = None,
               on_before_send: Callable[[str], None] | None = None) -> GeminiSubmitResult:
        if self._stop_event.is_set():
            raise GeminiBridgeError("ROUTER_CLOSED", "Gemini router is closed",
                                    pre_submit=True)
        if not isinstance(prompt, str) or not prompt.strip():
            raise GeminiBridgeError("INVALID_PROMPT", "prompt must be a non-empty string",
                                    pre_submit=True)
        last_err_msg = None
        for node in self._nodes:
            with self._lock:
                cooling = time.monotonic() < self._cooldown_until.get(node.url, 0)
            if cooling or not self.is_node_healthy(node):
                continue
            if not self._acquire_slot(node):
                last_err_msg = "node concurrency limit reached"
                continue
            try:
                result = self._submit_on_node(node, prompt, new_chat, conv, on_before_send)
                if isinstance(result, str):
                    last_err_msg = result
                    continue
                return result
            finally:
                self._release_slot(node)
        raise GeminiBridgeError("NO_HEALTHY_NODES",
            last_err_msg or "no healthy Gemini bridge nodes available",
            pre_submit=True, retryable=True)
