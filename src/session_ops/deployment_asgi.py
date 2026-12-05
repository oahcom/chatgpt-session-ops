from __future__ import annotations

import asyncio
import inspect
import json
import re
import time

from typing import Any, Optional
from urllib.parse import urlsplit

from src.session_ops.authority import (
    SecureWorkItemStore,
    authorize_event_resources,
)
from src.session_ops.scopes import SUPPORTED_SCOPES
from src.session_ops.server_config import DEFAULT_SHUTDOWN_WAIT_TIMEOUT_SEC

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
    ) -> None:
        self.inner = inner
        self.issuer = issuer
        self.audience = audience
        self.github_webhook_ingress = github_webhook_ingress
        self.background_tasks = list(background_tasks or [])
        self.readiness_snapshot = readiness_snapshot
        self.shutdown_wait_timeout = shutdown_wait_timeout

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
    ) -> None:
        headers = [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode("ascii")),
            (b"cache-control", b"no-store"),
        ]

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

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope.get("type") == "lifespan":
            started_tasks: list[Any] = []
            stop_attempted_tasks: set[int] = set()

            async def receive_with_task_lifecycle() -> dict[str, Any]:
                message = await receive()
                if message.get("type") == "lifespan.startup":
                    for task in self.background_tasks:
                        task.start()
                        started_tasks.append(task)
                elif message.get("type") == "lifespan.shutdown":
                    self._draining = True
                    for task in reversed(started_tasks):
                        task_id = id(task)
                        if task_id in stop_attempted_tasks:
                            continue
                        stop_attempted_tasks.add(task_id)
                        self._stop_task(task)
                return message

            try:
                await self.inner(scope, receive_with_task_lifecycle, send)
            finally:
                self._draining = True
                for task in reversed(started_tasks):
                    task_id = id(task)
                    if task_id not in stop_attempted_tasks:
                        stop_attempted_tasks.add(task_id)
                        self._stop_task(task)
            return

        if scope.get("type") != "http":
            await self.inner(scope, receive, send)
            return

        method = scope.get("method", "").upper()
        path = scope.get("path", "")

        if path == "/healthz" and method in ("GET", "HEAD"):
            await self._respond(
                scope,
                send,
                503 if self._draining else 200,
                self._draining_body if self._draining else self._health_body,
            )
            return

        if path == "/readyz" and method in ("GET", "HEAD"):
            if self._draining:
                await self._respond(
                    scope,
                    send,
                    503,
                    self._draining_body,
                )
                return

            if self.readiness_snapshot is None:
                readiness = {"status": "ready", "events": {"enabled": False}}
                status_code = 200
            else:
                try:
                    event_snapshot = await asyncio.to_thread(self.readiness_snapshot)
                    dispatcher = event_snapshot.get("dispatcher", {})
                    store = event_snapshot.get("store", {})
                    outbox = store.get("outbox", {}) if isinstance(store, dict) else {}
                    running = isinstance(dispatcher, dict) and dispatcher.get("running") is True
                    last_loop_at = dispatcher.get("last_loop_at") if isinstance(dispatcher, dict) else None
                    loop_age = (
                        max(0, time.time() - float(last_loop_at))
                        if isinstance(last_loop_at, (int, float)) else None
                    )
                    reasons = []
                    if event_snapshot.get("role") != "gateway":
                        if not running:
                            reasons.append("dispatcher_stopped")
                        if int(dispatcher.get("consecutive_errors", 0) or 0) > 0:
                            reasons.append("dispatcher_errors")
                        if loop_age is not None and loop_age > 60:
                            reasons.append("dispatcher_stale")
                        if loop_age is None and int(outbox.get("pending", 0) or 0) > 0:
                            reasons.append("dispatcher_not_progressing")
                    if int(outbox.get("oldest_pending_age_seconds", 0) or 0) > 120:
                        reasons.append("old_pending_deliveries")
                    if int(outbox.get("retry_exhausted", 0) or 0) > 0:
                        reasons.append("retry_exhausted")
                    worker = event_snapshot.get("worker")
                    if event_snapshot.get("role") == "gateway" and isinstance(worker, dict):
                        if worker.get("present") is False:
                            reasons.append("worker_heartbeat_missing")
                        elif worker.get("stale") is True:
                            reasons.append("worker_stale")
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
            return

        if self.github_webhook_ingress is not None and path == self.github_webhook_ingress.path:
            await self.github_webhook_ingress(scope, receive, send)
            return

        if path == self.metadata_path and method in ("GET", "HEAD"):
            await self._respond(
                scope,
                send,
                200,
                self._metadata_body,
            )
            return

        inner_scope = scope
        if path == self.endpoint_path:
            inner_scope = _without_non_bearer_authorization(scope)

        async def send_with_contract_scopes(message: dict[str, Any]) -> None:
            if message.get("type") == "http.response.start":
                headers = []
                for name, value in message.get("headers", ()):
                    if name.lower() == b"www-authenticate":
                        value = _add_access_manage_to_challenge(value)
                    headers.append((name, value))

                updated = dict(message)
                updated["headers"] = headers
                await send(updated)
                return

            await send(message)

        await self.inner(
            inner_scope,
            receive,
            send_with_contract_scopes,
        )
