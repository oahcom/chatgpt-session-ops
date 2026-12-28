from __future__ import annotations

import asyncio
from contextlib import closing
import inspect
import json
import logging
import math
import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qsl, urlsplit

from src.session_ops.authority import (
    SecureWorkItemStore,
    authorize_event_resources,
)
from src.session_ops.scopes import SUPPORTED_SCOPES
from src.session_ops.server_config import DEFAULT_SHUTDOWN_WAIT_TIMEOUT_SEC
from src.session_ops.sqlite_security import _reject_symlink_components

_LOGGER = logging.getLogger("so-mcp")

_PROVENANCE_PATH = "/internal/provenance/worker-exists"
_PROVENANCE_DB_TIMEOUT_ENV = "SO_MCP_PROVENANCE_DB_TIMEOUT_S"
_DEFAULT_PROVENANCE_DB_TIMEOUT_S = 2.0
_MIN_PROVENANCE_DB_TIMEOUT_S = 0.1
_MAX_PROVENANCE_DB_TIMEOUT_S = 10.0
_LOOPBACK_CLIENT_IPS = frozenset({"127.0.0.1", "::1", "::ffff:127.0.0.1"})
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_PROXY_FORWARDING_HEADERS = frozenset({
    b"x-forwarded-for",
    b"x-real-ip",
    b"forwarded",
    b"cf-connecting-ip",
    b"x-forwarded-host",
    b"x-forwarded-proto",
    b"x-forwarded-port",
    b"x-forwarded-prefix",
    b"x-original-forwarded-for",
    b"true-client-ip",
    b"via",
    b"x-envoy-external-address",
    b"x-client-ip",
})
_CONVERSATION_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)
_BRACKETED_HOST_RE = re.compile(r"^\[([^\]]+)\](?::([0-9]{1,5}))?$")
_PROVENANCE_WORKER_EXISTS_SQL = (
    "SELECT 1 FROM chatgpt_jobs "
    "WHERE conversation_id = ? "
    "AND operation = 'session.send' "
    "AND status = 'succeeded' "
    "LIMIT 1"
)


def _load_provenance_db_timeout_seconds() -> float:
    raw = os.environ.get(_PROVENANCE_DB_TIMEOUT_ENV, "").strip()
    if not raw:
        return _DEFAULT_PROVENANCE_DB_TIMEOUT_S
    value = float(raw)
    if (
        not math.isfinite(value)
        or value < _MIN_PROVENANCE_DB_TIMEOUT_S
        or value > _MAX_PROVENANCE_DB_TIMEOUT_S
    ):
        raise ValueError("provenance timeout out of bounds")
    return value


def _extract_host_without_port(raw_host: str) -> str | None:
    host_header = raw_host.strip().lower()
    if not host_header or any(ch.isspace() or ch in "@/\\" for ch in host_header):
        return None
    if host_header.startswith("["):
        match = _BRACKETED_HOST_RE.fullmatch(host_header)
        if match is None:
            return None
        port_text = match.group(2)
        if port_text is not None and not (1 <= int(port_text) <= 65535):
            return None
        return match.group(1)
    if ":" in host_header:
        parts = host_header.split(":")
        if len(parts) != 2 or re.fullmatch(r"[0-9]{1,5}", parts[1]) is None:
            return None
        if not (1 <= int(parts[1]) <= 65535):
            return None
        return parts[0]
    return host_header


def _is_loopback_provenance_request(scope: dict[str, Any]) -> bool:
    client = scope.get("client")
    if (
        not isinstance(client, (tuple, list))
        or len(client) < 1
        or not isinstance(client[0], str)
        or client[0] not in _LOOPBACK_CLIENT_IPS
    ):
        return False

    headers = list(scope.get("headers", ()))
    host_values: list[bytes] = []
    for key, value in headers:
        lower_key = key.lower()
        if lower_key in _PROXY_FORWARDING_HEADERS:
            return False
        if lower_key == b"host":
            host_values.append(value)

    if len(host_values) != 1:
        return False
    try:
        host_text = host_values[0].decode("latin-1")
    except UnicodeError:
        return False
    host = _extract_host_without_port(host_text)
    return host in _LOOPBACK_HOSTS


def _parse_provenance_conversation_id(scope: dict[str, Any]) -> str | None:
    raw_query = scope.get("query_string", b"")
    if isinstance(raw_query, (bytes, bytearray)):
        try:
            query_text = bytes(raw_query).decode("ascii")
        except UnicodeDecodeError:
            return None
    elif isinstance(raw_query, str):
        query_text = raw_query
    else:
        return None
    if not query_text:
        return None
    pairs = parse_qsl(query_text, keep_blank_values=True)
    if len(pairs) != 1:
        return None
    key, value = pairs[0]
    if key != "conversation_id" or len(value) != 36:
        return None
    if _CONVERSATION_UUID_RE.fullmatch(value) is None:
        return None
    return value


def _query_provenance_worker_exists(
    db_path: Path,
    conversation_id: str,
    timeout_s: float,
) -> bool:
    absolute_path = os.path.abspath(os.fspath(db_path))
    _reject_symlink_components(Path(absolute_path))
    uri = Path(absolute_path).as_uri() + "?mode=ro"
    busy_timeout_ms = max(1, int(round(timeout_s * 1000)))
    with closing(sqlite3.connect(uri, uri=True, timeout=timeout_s)) as conn:
        conn.execute(f"PRAGMA busy_timeout = {busy_timeout_ms}")
        conn.execute("PRAGMA temp_store = MEMORY")
        conn.execute("PRAGMA query_only = ON")
        row = conn.execute(
            _PROVENANCE_WORKER_EXISTS_SQL,
            (conversation_id,),
        ).fetchone()
    return row is not None

def _authorize_event_resource(
    store: SecureWorkItemStore, *, tenant_id: str, principal_id: str,
    event_name: str, job_id: str | None, work_item_id: str | None,
    event_data: dict[str, Any],
) -> bool:
    """Re-check each typed resource independently immediately before callback I/O."""
    return authorize_event_resources(
        store, tenant_id=tenant_id, principal_id=principal_id,
        event_name=event_name, job_id=job_id, work_item_id=work_item_id,
        event_data=event_data,
    )


def _without_non_bearer_authorization(scope: dict[str, Any]) -> dict[str, Any]:
    """Remove non-Bearer or empty/malformed Authorization headers.

    The downstream MCP authentication middleware interprets a missing
    Authorization header as an unauthenticated request and emits a pure
    Bearer challenge. Only a non-empty, syntactically single-token Bearer
    credential is allowed to reach JWT verification.
    """
    headers = list(scope.get("headers", ()))
    authorization_values = [
        value
        for key, value in headers
        if key.lower() == b"authorization"
    ]

    if not authorization_values:
        return scope

    keep_bearer = False

    # Multiple Authorization headers are ambiguous; do not select one.
    if len(authorization_values) == 1:
        try:
            value = authorization_values[0].decode("latin-1").strip()
        except UnicodeError:
            value = ""

        parts = value.split()
        keep_bearer = (
            len(parts) == 2
            and parts[0].lower() == "bearer"
            and bool(parts[1])
            and not any(char.isspace() for char in parts[1])
        )

    if keep_bearer:
        return scope

    clean_scope = dict(scope)
    clean_scope["headers"] = [
        (key, value)
        for key, value in headers
        if key.lower() != b"authorization"
    ]
    return clean_scope


def _add_access_manage_to_challenge(value: bytes) -> bytes:
    """Add access.manage to the existing Bearer challenge scope parameter."""
    match = re.search(rb'(?i)\bscope="([^"]*)"', value)
    if match is None:
        return value

    current = match.group(1).decode("ascii", errors="strict")
    scopes = current.split()

    if "session_ops.access.manage" not in scopes:
        scopes.append("session_ops.access.manage")

    replacement = " ".join(scopes).encode("ascii")
    return value[:match.start(1)] + replacement + value[match.end(1):]


def _rewrite_challenge_headers(message: dict[str, Any]) -> dict[str, Any]:
    headers = [
        (
            name,
            _add_access_manage_to_challenge(value)
            if name.lower() == b"www-authenticate"
            else value,
        )
        for name, value in message.get("headers", ())
    ]
    updated = dict(message)
    updated["headers"] = headers
    return updated


def _collect_dispatcher_reasons(dispatcher: Any, outbox: dict[str, Any]) -> list[str]:
    running = isinstance(dispatcher, dict) and dispatcher.get("running") is True
    last_loop_at = dispatcher.get("last_loop_at") if isinstance(dispatcher, dict) else None
    loop_age = (
        max(0, time.time() - float(last_loop_at))
        if isinstance(last_loop_at, (int, float))
        else None
    )
    reasons: list[str] = []
    if not running:
        reasons.append("dispatcher_stopped")
    if int(dispatcher.get("consecutive_errors", 0) or 0) > 0:
        reasons.append("dispatcher_errors")
    if loop_age is not None and loop_age > 60:
        reasons.append("dispatcher_stale")
    if loop_age is None and int(outbox.get("pending", 0) or 0) > 0:
        reasons.append("dispatcher_not_progressing")
    return reasons


def _evaluate_readiness_reasons(event_snapshot: dict[str, Any]) -> list[str]:
    dispatcher = event_snapshot.get("dispatcher", {})
    store = event_snapshot.get("store", {})
    outbox = store.get("outbox", {}) if isinstance(store, dict) else {}
    role = event_snapshot.get("role")
    reasons = _collect_dispatcher_reasons(dispatcher, outbox) if role != "gateway" else []
    if int(outbox.get("oldest_pending_age_seconds", 0) or 0) > 120:
        reasons.append("old_pending_deliveries")
    if int(outbox.get("retry_exhausted", 0) or 0) > 0:
        reasons.append("retry_exhausted")
    worker = event_snapshot.get("worker")
    if role == "gateway" and isinstance(worker, dict):
        if worker.get("present") is False:
            reasons.append("worker_heartbeat_missing")
        elif worker.get("stale") is True:
            reasons.append("worker_stale")
    return reasons


class DeploymentASGI:
    """Add health and RFC 9728 metadata endpoints around the MCP ASGI app."""

    def __init__(
        self,
        inner: Any,
        *,
        issuer: str,
        audience: str,
        background_tasks: Optional[list[Any]] = None,
        readiness_snapshot: Optional[Any] = None,
        shutdown_wait_timeout: Optional[float] = DEFAULT_SHUTDOWN_WAIT_TIMEOUT_SEC,
        github_webhook_ingress: Optional[Any] = None,
        provenance_db_path: Path | str | None = None,
    ) -> None:
        self.inner = inner
        self.issuer = issuer
        self.audience = audience
        self.github_webhook_ingress = github_webhook_ingress
        self.background_tasks = list(background_tasks or [])
        self.readiness_snapshot = readiness_snapshot
        self.shutdown_wait_timeout = shutdown_wait_timeout
        self.provenance_db_path = (
            Path(provenance_db_path)
            if provenance_db_path is not None and str(provenance_db_path) not in ("", ":memory:")
            else None
        )

        resource = urlsplit(audience)
        self.endpoint_path = resource.path
        self.metadata_path = (
            "/.well-known/oauth-protected-resource" + resource.path
        )

        self._health_body = json.dumps(
            {"status": "ok"},
            separators=(",", ":"),
        ).encode("utf-8")
        self._draining = False
        self._draining_body = json.dumps(
            {"status": "draining"},
            separators=(",", ":"),
        ).encode("utf-8")

        self._metadata_body = json.dumps(
            {
                "resource": audience,
                "authorization_servers": [issuer],
                "scopes_supported": SUPPORTED_SCOPES,
                "bearer_methods_supported": ["header"],
            },
            separators=(",", ":"),
        ).encode("utf-8")

    @staticmethod
    async def _respond(
        scope: dict[str, Any],
        send: Any,
        status: int,
        body: bytes,
        extra_headers: Optional[list[tuple[bytes, bytes]]] = None,
    ) -> None:
        headers = [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode("ascii")),
            (b"cache-control", b"no-store"),
        ]
        if extra_headers:
            headers.extend(extra_headers)

        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": headers,
            }
        )

        # HEAD carries the GET representation's Content-Length but no body.
        response_body = b"" if scope.get("method") == "HEAD" else body
        await send(
            {
                "type": "http.response.body",
                "body": response_body,
            }
        )

    @property
    def shutdown_timed_out(self) -> bool:
        return any(
            bool(getattr(task, "shutdown_timed_out", False))
            for task in self.background_tasks
        )

    def _stop_task(self, task: Any) -> None:
        if self.shutdown_wait_timeout is not None:
            try:
                params = inspect.signature(task.stop).parameters
            except (TypeError, ValueError):
                params = {}
            if "wait_timeout" in params:
                task.stop(wait_timeout=self.shutdown_wait_timeout)
                return
        task.stop()

    def _stop_started_tasks(
        self, started_tasks: list[Any], stop_attempted_tasks: set[int]
    ) -> None:
        self._draining = True
        for task in reversed(started_tasks):
            task_id = id(task)
            if task_id in stop_attempted_tasks:
                continue
            stop_attempted_tasks.add(task_id)
            self._stop_task(task)

    async def _handle_lifespan(self, scope: Any, receive: Any, send: Any) -> None:
        started_tasks: list[Any] = []
        stop_attempted_tasks: set[int] = set()

        async def receive_with_task_lifecycle() -> dict[str, Any]:
            message = await receive()
            msg_type = message.get("type")
            if msg_type == "lifespan.startup":
                for task in self.background_tasks:
                    task.start()
                    started_tasks.append(task)
            elif msg_type == "lifespan.shutdown":
                self._stop_started_tasks(started_tasks, stop_attempted_tasks)
            return message

        try:
            await self.inner(scope, receive_with_task_lifecycle, send)
        finally:
            self._stop_started_tasks(started_tasks, stop_attempted_tasks)

    async def _handle_readyz(self, scope: dict[str, Any], send: Any) -> None:
        if self._draining:
            await self._respond(scope, send, 503, self._draining_body)
            return
        if self.readiness_snapshot is None:
            readiness = {"status": "ready", "events": {"enabled": False}}
            status_code = 200
        else:
            try:
                event_snapshot = await asyncio.to_thread(self.readiness_snapshot)
                reasons = _evaluate_readiness_reasons(event_snapshot)
                healthy = not reasons
                readiness = {
                    "status": "ready" if healthy else "degraded",
                    "reasons": reasons,
                    "events": {"enabled": True, **event_snapshot},
                }
                status_code = 200 if healthy else 503
            except Exception:
                # Do not leak exception messages, DB paths, or payloads.
                readiness = {
                    "status": "degraded",
                    "events": {"enabled": True, "snapshot": "unavailable"},
                }
                status_code = 503
        body = json.dumps(readiness, separators=(",", ":"), sort_keys=True).encode("utf-8")
        await self._respond(scope, send, status_code, body)

    async def _forward_to_inner(
        self, scope: Any, receive: Any, send: Any, path: str
    ) -> None:
        inner_scope = (
            _without_non_bearer_authorization(scope)
            if path == self.endpoint_path
            else scope
        )

        async def send_with_contract_scopes(message: dict[str, Any]) -> None:
            if message.get("type") == "http.response.start":
                await send(_rewrite_challenge_headers(message))
                return
            await send(message)

        await self.inner(inner_scope, receive, send_with_contract_scopes)

    async def _handle_provenance_worker_exists(
        self,
        scope: dict[str, Any],
        send: Any,
        method: str,
    ) -> None:
        if not _is_loopback_provenance_request(scope):
            body = json.dumps(
                {"ok": False, "error": "forbidden"},
                separators=(",", ":"),
            ).encode("utf-8")
            await self._respond(scope, send, 403, body)
            return

        if method != "GET":
            body = json.dumps(
                {"ok": False, "error": "method_not_allowed"},
                separators=(",", ":"),
            ).encode("utf-8")
            await self._respond(
                scope,
                send,
                405,
                body,
                extra_headers=[(b"allow", b"GET")],
            )
            return

        if self._draining:
            body = json.dumps(
                {"ok": False, "error": "draining"},
                separators=(",", ":"),
            ).encode("utf-8")
            await self._respond(scope, send, 503, body)
            return

        conversation_id = _parse_provenance_conversation_id(scope)
        if conversation_id is None:
            body = json.dumps(
                {"ok": False, "error": "invalid_conversation_id"},
                separators=(",", ":"),
            ).encode("utf-8")
            await self._respond(scope, send, 400, body)
            return

        if self.provenance_db_path is None:
            body = json.dumps(
                {"ok": False, "error": "provenance_unavailable"},
                separators=(",", ":"),
            ).encode("utf-8")
            await self._respond(scope, send, 503, body)
            return

        try:
            timeout_s = _load_provenance_db_timeout_seconds()
        except ValueError as exc:
            _LOGGER.warning(
                "internal provenance endpoint failed stage=%s error_type=%s",
                "timeout_config",
                type(exc).__name__,
            )
            body = json.dumps(
                {"ok": False, "error": "provenance_unavailable"},
                separators=(",", ":"),
            ).encode("utf-8")
            await self._respond(scope, send, 503, body)
            return

        try:
            exists = await asyncio.to_thread(
                _query_provenance_worker_exists,
                self.provenance_db_path,
                conversation_id,
                timeout_s,
            )
        except Exception as exc:
            # Never leak DB paths, SQL statements, tracebacks, or payload data.
            _LOGGER.warning(
                "internal provenance endpoint failed stage=%s error_type=%s",
                "db_query",
                type(exc).__name__,
            )
            body = json.dumps(
                {"ok": False, "error": "provenance_db_error"},
                separators=(",", ":"),
            ).encode("utf-8")
            await self._respond(scope, send, 503, body)
            return

        body = json.dumps(
            {"ok": True, "exists": exists, "conversation_id": conversation_id},
            separators=(",", ":"),
        ).encode("utf-8")
        await self._respond(scope, send, 200, body)

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        scope_type = scope.get("type")
        if scope_type == "lifespan":
            await self._handle_lifespan(scope, receive, send)
            return
        if scope_type != "http":
            await self.inner(scope, receive, send)
            return

        method = scope.get("method", "").upper()
        path = scope.get("path", "")
        if path == _PROVENANCE_PATH:
            await self._handle_provenance_worker_exists(scope, send, method)
            return
        if path == "/healthz" and method in ("GET", "HEAD"):
            await self._respond(
                scope,
                send,
                503 if self._draining else 200,
                self._draining_body if self._draining else self._health_body,
            )
            return
        if path == "/readyz" and method in ("GET", "HEAD"):
            await self._handle_readyz(scope, send)
            return
        if self.github_webhook_ingress is not None and path == self.github_webhook_ingress.path:
            await self.github_webhook_ingress(scope, receive, send)
            return
        if path == self.metadata_path and method in ("GET", "HEAD"):
            await self._respond(scope, send, 200, self._metadata_body)
            return
        await self._forward_to_inner(scope, receive, send, path)
