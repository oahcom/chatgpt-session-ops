"""Production entry point for the Session Ops MCP service.

The MCP SDK is imported only inside build_mcp_server(), preserving the
repository's SDK isolation boundary.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import math
import os
import re
import shutil
import stat
import sys
import time
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

import uvicorn

from src.session_ops.authority import (
    PRINCIPAL_ID_RE,
    NotAuthorized,
    Principal,
    PrincipalRecord,
    SecureWorkItemStore,
    authorize_event_resources,
    StaticPrincipalDirectory,
)
from src.session_ops.mcp_auth import JWTVerifier
from src.session_ops.mcp_server import MCPToolService, build_mcp_server
from src.session_ops.scopes import SUPPORTED_SCOPES
from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient
from src.session_ops.mcp_events import MCPEventsStore
from src.session_ops.github_webhook_ingress import GitHubWebhookIngress
from src.session_ops.mcp_event_dispatcher import MCPEventDispatcher
from src.session_ops.terminal_predicate import (
    ExecutionReconcileSweeper,
    ExecutionUnknownReconciler,
)
from src.session_ops.event_consumer import DEFAULT_CONSUMER_ID


MEMORY_STDIO_ENV = "SO_MCP_MEMORY_STDIO"
PRINCIPAL_DIRECTORY_ENV = "SO_MCP_PRINCIPAL_DIRECTORY"
EVENTS_KEY_FILE_ENV = "SO_MCP_EVENTS_KEY_FILE"
EVENTS_DB_ENV = "SO_MCP_EVENTS_DB"
UVICORN_KEEP_ALIVE_ENV = "SO_MCP_UVICORN_KEEP_ALIVE_SEC"
DEFAULT_UVICORN_KEEP_ALIVE_SEC = 75
STATELESS_HTTP_ENV = "SO_MCP_STATELESS_HTTP"
DEFAULT_SHUTDOWN_WAIT_TIMEOUT_SEC = 5.0
DEFAULT_WORKER_SHUTDOWN_WAIT_TIMEOUT_SEC = 60.0
WORKER_SHUTDOWN_WAIT_TIMEOUT_ENV = "SO_MCP_WORKER_SHUTDOWN_WAIT_SEC"

SERVICE_ROLE_ENV = "SO_MCP_ROLE"
VALID_SERVICE_ROLES = frozenset(("all", "gateway", "worker"))



def _load_worker_shutdown_wait_timeout() -> float:
    raw = os.environ.get(WORKER_SHUTDOWN_WAIT_TIMEOUT_ENV, "").strip()
    if not raw:
        return DEFAULT_WORKER_SHUTDOWN_WAIT_TIMEOUT_SEC
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError):
        return DEFAULT_WORKER_SHUTDOWN_WAIT_TIMEOUT_SEC
    if not math.isfinite(value):
        return DEFAULT_WORKER_SHUTDOWN_WAIT_TIMEOUT_SEC
    return min(1800.0, max(1.0, value))


def load_service_role(override: Optional[str] = None) -> str:
    role = override
    if role is None:
        role = os.environ.get(SERVICE_ROLE_ENV, "all")
    role = str(role).strip().lower()
    if role not in VALID_SERVICE_ROLES:
        raise RuntimeError(
            f"Invalid service role {role!r}; expected one of "
            f"{sorted(VALID_SERVICE_ROLES)}"
        )
    return role

#: The only keys a principal-directory entry may carry.
PRINCIPAL_DIRECTORY_FIELDS = frozenset({"principal_id", "tenant_id", "enabled"})

_SECRET_ARGUMENT_RE = re.compile(
    r"(token|password|passwd|secret|credential|"
    r"api[-_]?key|private[-_]?key|authorization)",
    re.IGNORECASE,
)


def required_env(name: str) -> str:
    """Read a required non-empty environment variable."""
    value = os.environ.get(name)
    if value is None or not value.strip():
        raise RuntimeError("required environment variable is missing: " + name)
    return value.strip()


def _resolve_memory_executable(executable: str) -> str:
    """Resolve argv[0] and fail early unless it is an executable file."""
    if not executable or not executable.strip():
        raise RuntimeError(
            MEMORY_STDIO_ENV + " command has an empty executable path"
        )

    if "\x00" in executable:
        raise RuntimeError(
            MEMORY_STDIO_ENV + " executable path contains a NUL character"
        )

    # A path containing a separator is interpreted relative to the service
    # working directory unless it is already absolute.
    if os.path.isabs(executable) or os.path.dirname(executable):
        candidate = Path(executable).expanduser()

        if not candidate.exists():
            raise RuntimeError(
                "memory adapter executable does not exist: %s"
                % candidate
            )

        if not candidate.is_file():
            raise RuntimeError(
                "memory adapter executable is not a regular file: %s"
                % candidate
            )

        if not os.access(str(candidate), os.X_OK):
            raise RuntimeError(
                "memory adapter executable is not executable: %s"
                % candidate
            )

        return str(candidate.resolve())

    # A bare executable name is resolved using the service process PATH.
    resolved = shutil.which(executable)
    if resolved is not None:
        candidate = Path(resolved)

        if not candidate.is_file():
            raise RuntimeError(
                "memory adapter executable is not a regular file: %s"
                % candidate
            )

        if not os.access(str(candidate), os.X_OK):
            raise RuntimeError(
                "memory adapter executable is not executable: %s"
                % candidate
            )

        return str(candidate.resolve())

    # Distinguish an existing but non-executable PATH entry from a missing
    # executable so the startup error identifies the actual problem.
    for directory in os.environ.get("PATH", "").split(os.pathsep):
        search_directory = directory or os.curdir
        candidate = Path(search_directory) / executable

        if candidate.exists():
            if not candidate.is_file():
                raise RuntimeError(
                    "memory adapter executable is not a regular file: %s"
                    % candidate
                )

            if not os.access(str(candidate), os.X_OK):
                raise RuntimeError(
                    "memory adapter executable is not executable: %s"
                    % candidate
                )

    raise RuntimeError(
        "memory adapter executable was not found on PATH: %s"
        % executable
    )


def load_memory_adapter_command() -> Any:
    """Load an optional JSON argv array for the Memory Adapter.

    Unset environment variable:
        Return None and leave session.context unavailable.

    Set environment variable:
        It must contain a non-empty JSON array of non-empty strings.
        Invalid configuration is a startup error; it is never silently
        converted to None.
    """
    raw = os.environ.get(MEMORY_STDIO_ENV)

    if raw is None:
        return None

    try:
        command = json.loads(raw)
    except (TypeError, ValueError) as exc:
        # JSONDecodeError only carries line/column in its own message, so the
        # position would otherwise be buried in a traceback. The raw value is
        # deliberately not echoed: it may contain a path or a credential.
        raise RuntimeError(
            MEMORY_STDIO_ENV + " must contain a valid JSON array of strings"
        ) from exc

    if not isinstance(command, list) or not command:
        raise RuntimeError(
            MEMORY_STDIO_ENV
            + " must be a non-empty JSON array of command arguments"
        )

    for index, part in enumerate(command):
        if not isinstance(part, str) or not part:
            raise RuntimeError(
                MEMORY_STDIO_ENV
                + " argument %d must be a non-empty string" % index
            )
        if "\x00" in part:
            raise RuntimeError(
                MEMORY_STDIO_ENV
                + " argument %d contains a NUL character" % index
            )

    command[0] = _resolve_memory_executable(command[0])
    return command


def _redact_memory_command(command: Any) -> str:
    """Render the effective argv for logs without exposing flagged secrets."""
    if command is None:
        return "disabled"

    redacted = []
    redact_next = False

    for argument in command:
        if redact_next:
            redacted.append("<redacted>")
            redact_next = False
            continue

        if argument.startswith("-") and "=" in argument:
            option, value = argument.split("=", 1)
            if _SECRET_ARGUMENT_RE.search(option):
                redacted.append(option + "=<redacted>")
            else:
                redacted.append(argument)
            continue

        redacted.append(argument)

        if argument.startswith("-") and _SECRET_ARGUMENT_RE.search(argument):
            redact_next = True

    return json.dumps(redacted, ensure_ascii=False)


def load_principal_directory() -> Optional[StaticPrincipalDirectory]:
    """Load the optional principal directory that grant targets resolve against.

    Unset or empty:
        Return None so ``SecureWorkItemStore`` keeps ``DenyAllPrincipalDirectory``
        and every grant is rejected. Behaviour is unchanged.

    Set:
        It must contain a JSON array of
        ``{"principal_id": str, "tenant_id": str, "enabled": bool}``.
        Anything malformed is a startup error: silently degrading to deny-all
        would surface as a mysterious "grant failed" at call time instead.
    """
    raw = os.environ.get(PRINCIPAL_DIRECTORY_ENV, "").strip()

    if not raw:
        return None

    try:
        entries = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(
            PRINCIPAL_DIRECTORY_ENV
            + " must contain a valid JSON array: %s" % exc
        ) from exc

    if not isinstance(entries, list):
        raise RuntimeError(PRINCIPAL_DIRECTORY_ENV + " must be a JSON array")

    if not entries:
        # An empty array denies every grant, which is indistinguishable from a
        # typo; refusing to start beats a silent fail-closed surprise.
        raise RuntimeError(
            PRINCIPAL_DIRECTORY_ENV
            + " must not be an empty array: empty array is indistinguishable"
            " from unconfigured; remove the variable instead"
        )

    records = []

    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise RuntimeError(
                PRINCIPAL_DIRECTORY_ENV
                + " entry %d must be a JSON object" % index
            )

        unknown = sorted(set(entry) - PRINCIPAL_DIRECTORY_FIELDS)
        if unknown:
            # A misspelled "disabled" would silently default to enabled=true.
            raise RuntimeError(
                PRINCIPAL_DIRECTORY_ENV
                + " entry %d has an unknown field: %s"
                % (index, ", ".join(unknown))
            )

        for field in ("principal_id", "tenant_id"):
            value = entry.get(field)
            if not isinstance(value, str) or not value:
                raise RuntimeError(
                    PRINCIPAL_DIRECTORY_ENV
                    + " entry %d is missing a non-empty string %s"
                    % (index, field)
                )

        principal_id = entry["principal_id"]
        if not PRINCIPAL_ID_RE.fullmatch(principal_id):
            raise RuntimeError(
                PRINCIPAL_DIRECTORY_ENV
                + " entry %d has an invalid principal_id: %r"
                % (index, principal_id)
            )

        enabled = entry.get("enabled", True)
        if not isinstance(enabled, bool):
            raise RuntimeError(
                PRINCIPAL_DIRECTORY_ENV
                + " entry %d has a non-boolean enabled: %r"
                % (index, enabled)
            )

        records.append(
            PrincipalRecord(
                principal_id=principal_id,
                tenant_id=entry["tenant_id"],
                enabled=enabled,
            )
        )

    logging.getLogger("so-mcp").info(
        "Principal directory: %d entries", len(records)
    )
    return StaticPrincipalDirectory(records)


def load_stateless_http() -> bool:
    """Parse optional SO_MCP_STATELESS_HTTP boolean switch (default False)."""
    raw = os.environ.get(STATELESS_HTTP_ENV)
    if raw is None or not raw.strip():
        return False
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise RuntimeError(
        STATELESS_HTTP_ENV + " must be a boolean (true/false/1/0)"
    )


def _validate_https_url(name: str, value: str, *, require_path: bool) -> str:
    """Validate an absolute HTTPS URL without silently rewriting its value."""
    try:
        parsed = urlsplit(value)
        _ = parsed.port
    except ValueError as exc:
        raise RuntimeError(name + " is not a valid URL") from exc

    if parsed.scheme != "https" or not parsed.hostname or not parsed.netloc:
        raise RuntimeError(name + " must be an absolute HTTPS URL")

    if parsed.username is not None or parsed.password is not None:
        raise RuntimeError(name + " must not contain URL credentials")

    if parsed.query or parsed.fragment:
        raise RuntimeError(name + " must not contain a query or fragment")

    if require_path and (not parsed.path or parsed.path == "/"):
        raise RuntimeError(name + " must contain a non-root resource path")

    return value


def _realm_namespace_from_issuer(issuer: str) -> str:
    """Derive the Keycloak realm name from a standard issuer path."""
    parts = [part for part in urlsplit(issuer).path.split("/") if part]

    try:
        index = parts.index("realms")
        realm = parts[index + 1]
    except (ValueError, IndexError):
        raise RuntimeError(
            "cannot derive realm namespace from SO_MCP_ISSUER; "
            "set SO_MCP_REALM_NAMESPACE explicitly"
        )

    if not realm:
        raise RuntimeError("derived Keycloak realm namespace is empty")

    return realm


def load_config() -> dict[str, Any]:
    """Load and validate all deployment configuration."""
    issuer = _validate_https_url(
        "SO_MCP_ISSUER",
        required_env("SO_MCP_ISSUER"),
        require_path=True,
    ).rstrip("/")

    audience = _validate_https_url(
        "SO_MCP_AUDIENCE",
        required_env("SO_MCP_AUDIENCE"),
        require_path=True,
    )

    database_path = required_env("SO_MCP_DB")
    if database_path == ":memory:":
        raise RuntimeError("SO_MCP_DB must be a persistent filesystem path")

    tenant_claim = required_env("SO_MCP_TENANT_CLAIM")

    realm_namespace = os.environ.get("SO_MCP_REALM_NAMESPACE", "").strip()
    if not realm_namespace:
        realm_namespace = _realm_namespace_from_issuer(issuer)

    host = os.environ.get("SO_MCP_HOST", "127.0.0.1").strip()
    if not host:
        raise RuntimeError("SO_MCP_HOST must not be empty; loopback-only binding is required (127.0.0.1 or ::1)")
    # MCP is private behind the TLS-terminating reverse proxy. Never expose
    # the application listener on a non-loopback interface.
    if host not in {"127.0.0.1", "::1"}:
        raise RuntimeError(
            "SO_MCP_HOST must be loopback-only (127.0.0.1 or ::1)"
        )

    try:
        port = int(os.environ.get("SO_MCP_PORT", "8791"))
    except ValueError as exc:
        raise RuntimeError("SO_MCP_PORT must be an integer") from exc

    if not 1 <= port <= 65535:
        raise RuntimeError("SO_MCP_PORT must be between 1 and 65535")

    log_level = os.environ.get("UVICORN_LOG_LEVEL", "info").strip().lower()
    if log_level not in {
        "critical",
        "error",
        "warning",
        "info",
        "debug",
        "trace",
    }:
        raise RuntimeError("UVICORN_LOG_LEVEL is invalid")

    raw_keep_alive = os.environ.get(
        UVICORN_KEEP_ALIVE_ENV,
        str(DEFAULT_UVICORN_KEEP_ALIVE_SEC),
    ).strip()
    try:
        timeout_keep_alive = int(raw_keep_alive)
    except ValueError as exc:
        raise RuntimeError(
            UVICORN_KEEP_ALIVE_ENV + " must be an integer"
        ) from exc

    if not 1 <= timeout_keep_alive <= 600:
        raise RuntimeError(
            UVICORN_KEEP_ALIVE_ENV + " must be between 1 and 600"
        )

    stateless_http = load_stateless_http()

    discovery_url = os.environ.get("SO_MCP_DISCOVERY_URL", "").strip() or None

    memory_adapter_command = load_memory_adapter_command()

    config = {
        "issuer": issuer,
        "audience": audience,
        "database_path": database_path,
        "tenant_claim": tenant_claim,
        "realm_namespace": realm_namespace,
        "host": host,
        "port": port,
        "log_level": log_level,
        "timeout_keep_alive": timeout_keep_alive,
        "stateless_http": stateless_http,
        "discovery_url": discovery_url,
        "memory_adapter_command": memory_adapter_command,
    }

    raw_role = os.environ.get(SERVICE_ROLE_ENV)
    if raw_role is not None and raw_role.strip():
        config["role"] = load_service_role(raw_role)

    # Only present when SO_MCP_PRINCIPAL_DIRECTORY is set, so the unset case
    # stays byte-identical to the deny-all default.
    principal_directory = load_principal_directory()
    if principal_directory is not None:
        config["principal_directory"] = principal_directory

    return config


def _load_events_encryption_key(path_value: str) -> bytes:
    """Read a private raw 32-byte Events key without following symlinks."""
    path = Path(path_value)
    if not path.is_absolute():
        raise RuntimeError(EVENTS_KEY_FILE_ENV + " must be an absolute path")
    nofollow = getattr(os, "O_NOFOLLOW", None)
    if nofollow is None or nofollow == 0:
        raise RuntimeError(
            EVENTS_KEY_FILE_ENV + " cannot be loaded safely: platform lacks O_NOFOLLOW support"
        )
    nonblock = getattr(os, "O_NONBLOCK", None)
    if nonblock is None or nonblock == 0:
        raise RuntimeError(
            EVENTS_KEY_FILE_ENV + " cannot be loaded safely: platform lacks O_NONBLOCK support"
        )
    try:
        path_metadata = path.lstat()
        if not stat.S_ISREG(path_metadata.st_mode):
            raise RuntimeError(EVENTS_KEY_FILE_ENV + " must reference a regular non-symlink file")
        flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | nofollow | nonblock
        descriptor = os.open(str(path), flags)
    except OSError as exc:
        raise RuntimeError(EVENTS_KEY_FILE_ENV + " is unavailable") from exc
    try:
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_dev != path_metadata.st_dev
            or metadata.st_ino != path_metadata.st_ino
        ):
            raise RuntimeError(EVENTS_KEY_FILE_ENV + " must reference a regular non-symlink file")
        if metadata.st_uid != os.geteuid() or stat.S_IMODE(metadata.st_mode) not in (0o400, 0o600):
            raise RuntimeError(EVENTS_KEY_FILE_ENV + " must be owned by the MCP service user and mode 0400/0600")
        content = bytearray()
        while len(content) < 33:
            chunk = os.read(descriptor, 33 - len(content))
            if not chunk:
                break
            content.extend(chunk)
        key = bytes(content)
    except OSError as exc:
        raise RuntimeError(EVENTS_KEY_FILE_ENV + " is unavailable") from exc
    finally:
        os.close(descriptor)
    if len(key) != 32:
        raise RuntimeError(EVENTS_KEY_FILE_ENV + " must contain exactly 32 raw bytes")
    return key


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


def _cleanup_event_consumer_prompt_paths(client, conn, prompt_paths: list[str]) -> None:
    """Delete only unreferenced prompt files created by a rolled-back admission."""
    for prompt_path in prompt_paths:
        referenced = conn.execute(
            "SELECT 1 FROM chatgpt_jobs WHERE prompt_path=? LIMIT 1",
            (prompt_path,),
        ).fetchone()
        if referenced is None and not client._cleanup_prompt_file(prompt_path):
            raise OSError("secure prompt cleanup failed")


def _rollback_event_consumer_prompt_paths(client, prompt_paths: list[str]) -> None:
    """Run rollback cleanup with a short DB reference check under the client lock."""
    if not prompt_paths:
        return
    with client._db_lock, client._connect() as conn:
        _cleanup_event_consumer_prompt_paths(client, conn, prompt_paths)


def _load_github_webhook_secret(secret_file: str) -> bytes:
    try:
        secret = Path(secret_file).read_bytes().strip()
    except OSError as exc:
        raise RuntimeError(
            f"Failed to read SO_MCP_GITHUB_WEBHOOK_SECRET_FILE ({secret_file}): {exc}"
        ) from exc
    if not secret:
        raise RuntimeError(
            "SO_MCP_GITHUB_WEBHOOK_SECRET_FILE must not be empty"
        )
    return secret


def create_application(
    config: dict[str, Any],
    *,
    session_ops: Any = None,
) -> Any:
    """Initialize the canonical DB, direct ChatGPT client, and optional Events."""
    role = load_service_role(config.get("role"))
    if role == "worker":
        raise RuntimeError(
            "create_application cannot be called with role='worker'; use run_worker()"
        )
    database_value = str(config["database_path"])
    events_key_file = os.environ.get(EVENTS_KEY_FILE_ENV, "").strip()
    events_db_path = os.environ.get(EVENTS_DB_ENV, "").strip()
    if events_db_path and not events_key_file:
        raise RuntimeError(EVENTS_DB_ENV + " requires " + EVENTS_KEY_FILE_ENV)
    if database_value == ":memory:" and events_key_file:
        raise RuntimeError("MCP Events requires a file-backed WorkItem database")
    database_path = (
        Path(database_value)
        if database_value == ":memory:"
        else Path(os.path.abspath(os.path.expanduser(database_value)))
    )
    if events_db_path and not Path(events_db_path).is_absolute():
        raise RuntimeError(EVENTS_DB_ENV + " must be an absolute path")

    events_store = None
    github_webhook_ingress = None
    if events_key_file:
        encryption_key = _load_events_encryption_key(events_key_file)
        if (
            events_db_path
            and Path(os.path.abspath(os.path.expanduser(events_db_path)))
            != database_path
        ):
            raise RuntimeError(
                EVENTS_DB_ENV
                + " must use the WorkItem database for atomic completion events"
            )
        if role == "gateway":
            events_store = MCPEventsStore(
                str(database_path),
                encryption_key=encryption_key,
                recover_inflight=False,
            )
        else:
            events_store = MCPEventsStore(
                str(database_path),
                encryption_key=encryption_key,
            )

    secret_file = (
        config.get("github_webhook_secret_file")
        or os.environ.get("SO_MCP_GITHUB_WEBHOOK_SECRET_FILE")
    )
    if secret_file:
        if events_store is None:
            raise RuntimeError(
                "SO_MCP_GITHUB_WEBHOOK_SECRET_FILE requires SO_MCP_EVENTS_KEY_FILE"
            )
        secret = _load_github_webhook_secret(str(secret_file))
        github_webhook_ingress = GitHubWebhookIngress(events_store, secret)

    store = SecureWorkItemStore(
        database_path,
        principal_directory=config.get("principal_directory"),
        completion_event_publisher=(
            events_store.publish_work_item_terminal_in_transaction
            if events_store is not None
            else None
        ),
        completion_event_notifier=(
            events_store.notify_dispatcher if events_store is not None else None
        ),
    )
    store.initialize()

    verifier = JWTVerifier(
        issuer=config["issuer"],
        audience=config["audience"],
        realm_namespace=config["realm_namespace"],
        tenant_claim=config["tenant_claim"],
        discovery_url=config["discovery_url"],
    )

    if session_ops is None:
        session_ops = ChatGPTDirectClient.from_env(
            store.database_path,
            events_store=events_store,
            execution_mode=role,
        )
    logging.getLogger("so-mcp").info(
        "ChatGPT session engine: in-process repository adapter"
    )

    service = MCPToolService(
        store,
        memory_adapter=config.get("memory_adapter_command"),
        session_ops=session_ops,
        events_store=events_store,
    )

    background_tasks: list[Any] = []
    if isinstance(session_ops, ChatGPTDirectClient):
        background_tasks.append(session_ops)

    readiness_snapshot = None
    reconciler = None
    reconcile_sweeper = None

    if role == "all":
        reconciler = ExecutionUnknownReconciler(store.connection_factory())
        reconcile_sweeper = ExecutionReconcileSweeper(reconciler)
        background_tasks.append(reconcile_sweeper)

    if role == "gateway" and (events_store is not None or isinstance(session_ops, ChatGPTDirectClient)):
        def _gateway_readiness_snapshot() -> dict[str, Any]:
            snapshot: dict[str, Any] = {"role": "gateway"}
            if events_store is not None:
                snapshot["store"] = events_store.health_snapshot()
            if isinstance(session_ops, ChatGPTDirectClient):
                snapshot["worker"] = session_ops.worker_heartbeat_snapshot()
            return snapshot

        readiness_snapshot = _gateway_readiness_snapshot

    if events_store is not None and role == "all":

        def authorize_event(
            *,
            tenant_id: str,
            principal_id: str,
            event_name: str,
            job_id: str | None,
            work_item_id: str | None,
            event_data: dict[str, Any],
        ) -> bool:
            return _authorize_event_resource(
                store,
                tenant_id=tenant_id,
                principal_id=principal_id,
                event_name=event_name,
                job_id=job_id,
                work_item_id=work_item_id,
                event_data=event_data,
            )

        consumer = None
        reconciler = None
        if isinstance(session_ops, ChatGPTDirectClient):
            from src.session_ops.event_reconciler import EventReconciler

            class _WorkItemEnqueueBridge:
                def __init__(self, client: ChatGPTDirectClient) -> None:
                    self.client = client

                def enqueue_locked(
                    self, conn, *, created_prompt_paths, **kwargs
                ):
                    with self.client._db_lock:
                        return self.client._enqueue_locked(
                            conn,
                            created_prompt_paths=created_prompt_paths,
                            **kwargs,
                        )

                def on_commit(self, job_ids: list[str]) -> None:
                    for job_id in job_ids:
                        try:
                            self.client._executor.submit(
                                self.client._execute_job, job_id
                            )
                        except RuntimeError:
                            # Durable queued jobs are recovered on restart.
                            pass
                    if job_ids:
                        self.client._notify_job_waiters()

                def cleanup_prompt_paths(self, conn, prompt_paths: list[str]) -> None:
                    _cleanup_event_consumer_prompt_paths(self.client, conn, prompt_paths)

                def on_rollback(self, prompt_paths: list[str]) -> None:
                    try:
                        # Same committed-job reference check as caught failures.
                        _rollback_event_consumer_prompt_paths(self.client, prompt_paths)
                    except Exception as exc:
                        logging.getLogger("so-mcp").error(
                            "event_consumer_rollback_prompt_cleanup_failed error=%s",
                            type(exc).__name__,
                        )

            events_store.set_enqueue_bridge(
                _WorkItemEnqueueBridge(session_ops)
            )
            consumer = events_store.consume_pending
            reconciler = EventReconciler(
                session_ops
            ).reconcile_pending

        dispatcher = MCPEventDispatcher(
            events_store,
            authorize=authorize_event,
            consumer=consumer,
            reconciler=reconciler,
        )
        background_tasks.append(dispatcher)

        def readiness_snapshot() -> dict[str, Any]:
            return {
                "store": events_store.health_snapshot(),
                "dispatcher": dispatcher.health_snapshot(),
                "reconcile_sweeper": reconcile_sweeper.health_snapshot(),
            }

    mcp_app = build_mcp_server(
        service,
        verifier,
        events_store=events_store,
        stateless_http=bool(config.get("stateless_http", False)),
    )
    return DeploymentASGI(
        mcp_app,
        issuer=config["issuer"],
        audience=config["audience"],
        background_tasks=background_tasks,
        readiness_snapshot=readiness_snapshot,
        shutdown_wait_timeout=DEFAULT_SHUTDOWN_WAIT_TIMEOUT_SEC,
        github_webhook_ingress=github_webhook_ingress,
    )


def run_worker(
    config: dict[str, Any],
    *,
    stop_event: Any = None,
    session_ops: Any = None,
) -> bool:
    import signal
    import threading

    role = load_service_role(config.get("role", "worker"))
    if role != "worker":
        raise RuntimeError("run_worker requires role='worker'")

    database_value = str(config["database_path"])
    events_key_file = os.environ.get(EVENTS_KEY_FILE_ENV, "").strip()
    events_db_path = os.environ.get(EVENTS_DB_ENV, "").strip()
    if events_db_path and not events_key_file:
        raise RuntimeError(EVENTS_DB_ENV + " requires " + EVENTS_KEY_FILE_ENV)
    if database_value == ":memory:" and events_key_file:
        raise RuntimeError("MCP Events requires a file-backed WorkItem database")
    database_path = (
        Path(database_value)
        if database_value == ":memory:"
        else Path(os.path.abspath(os.path.expanduser(database_value)))
    )
    if events_db_path and not Path(events_db_path).is_absolute():
        raise RuntimeError(EVENTS_DB_ENV + " must be an absolute path")

    events_store = None
    if events_key_file:
        encryption_key = _load_events_encryption_key(events_key_file)
        if (
            events_db_path
            and Path(os.path.abspath(os.path.expanduser(events_db_path)))
            != database_path
        ):
            raise RuntimeError(
                EVENTS_DB_ENV
                + " must use the WorkItem database for atomic completion events"
            )
        events_store = MCPEventsStore(
            str(database_path),
            encryption_key=encryption_key,
        )

    store = SecureWorkItemStore(
        database_path,
        principal_directory=config.get("principal_directory"),
        completion_event_publisher=(
            events_store.publish_work_item_terminal_in_transaction
            if events_store is not None
            else None
        ),
        completion_event_notifier=(
            events_store.notify_dispatcher if events_store is not None else None
        ),
    )
    store.initialize()

    if session_ops is None:
        session_ops = ChatGPTDirectClient.from_env(
            store.database_path,
            events_store=events_store,
            execution_mode="worker",
            memory_adapter_command=config.get("memory_adapter_command"),
        )

    reconcile_sweeper = ExecutionReconcileSweeper(
        ExecutionUnknownReconciler(store.connection_factory())
    )
    tasks: list[Any] = []
    if isinstance(session_ops, ChatGPTDirectClient):
        tasks.append(session_ops)
    tasks.append(reconcile_sweeper)

    if events_store is not None:
        def authorize_event(
            *,
            tenant_id: str,
            principal_id: str,
            event_name: str,
            job_id: str | None,
            work_item_id: str | None,
            event_data: dict[str, Any],
        ) -> bool:
            return _authorize_event_resource(
                store,
                tenant_id=tenant_id,
                principal_id=principal_id,
                event_name=event_name,
                job_id=job_id,
                work_item_id=work_item_id,
                event_data=event_data,
            )

        consumer = None
        event_reconciler = None
        if isinstance(session_ops, ChatGPTDirectClient):
            from src.session_ops.event_reconciler import EventReconciler

            class _WorkerEnqueueBridge:
                def __init__(self, client: ChatGPTDirectClient) -> None:
                    self.client = client

                def enqueue_locked(self, conn, *, created_prompt_paths, **kwargs):
                    with self.client._db_lock:
                        return self.client._enqueue_locked(
                            conn,
                            created_prompt_paths=created_prompt_paths,
                            **kwargs,
                        )

                def on_commit(self, job_ids: list[str]) -> None:
                    for job_id in job_ids:
                        self.client._dispatch_queued_work_item_job(job_id)
                    if job_ids:
                        self.client._notify_job_waiters()

                def cleanup_prompt_paths(self, conn, prompt_paths: list[str]) -> None:
                    _cleanup_event_consumer_prompt_paths(self.client, conn, prompt_paths)

                def on_rollback(self, prompt_paths: list[str]) -> None:
                    try:
                        _rollback_event_consumer_prompt_paths(self.client, prompt_paths)
                    except Exception as exc:
                        logging.getLogger("so-mcp").error(
                            "event_consumer_rollback_prompt_cleanup_failed error=%s",
                            type(exc).__name__,
                        )

            events_store.set_enqueue_bridge(_WorkerEnqueueBridge(session_ops))
            consumer = events_store.consume_pending
            event_reconciler = EventReconciler(session_ops).reconcile_pending

        dispatcher = MCPEventDispatcher(
            events_store,
            authorize=authorize_event,
            consumer=consumer,
            reconciler=event_reconciler,
        )
        tasks.append(dispatcher)

    if stop_event is None:
        stop_event = threading.Event()

        def request_stop(signum, frame):
            stop_event.set()

        signal.signal(signal.SIGTERM, request_stop)
        signal.signal(signal.SIGINT, request_stop)

    worker_shutdown_timeout = _load_worker_shutdown_wait_timeout()
    started_tasks: list[Any] = []
    try:
        for task in tasks:
            task.start()
            started_tasks.append(task)
        stop_event.wait()
    finally:
        stop_failed = False
        for task in reversed(started_tasks):
            try:
                try:
                    stop_parameters = inspect.signature(task.stop).parameters
                except (TypeError, ValueError):
                    stop_parameters = {}
                if "wait_timeout" in stop_parameters:
                    task.stop(wait_timeout=worker_shutdown_timeout)
                else:
                    task.stop()
            except Exception:
                logging.getLogger("so-mcp").exception(
                    "worker_task_stop_failed task=%s", type(task).__name__
                )
                stop_failed = True

    return stop_failed or any(
        getattr(task, "_shutdown_timed_out", False)
        for task in started_tasks
    )


def main() -> None:
    import argparse

    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stdout,
    )

    logger = logging.getLogger("so-mcp")

    try:
        parser = argparse.ArgumentParser()
        parser.add_argument(
            "--role",
            choices=("all", "gateway", "worker"),
            default=None,
        )
        args, _ = parser.parse_known_args()
        config = load_config()
        role = load_service_role(
            args.role if args.role is not None else config.get("role")
        )
        if args.role is not None:
            config["role"] = role

        if role == "worker":
            worker_timed_out = run_worker(config)
            if worker_timed_out:
                logger.warning(
                    "Worker shutdown timed out; exiting immediately so "
                    "the OS releases the process lock and in-flight work "
                    "can be recovered on next startup"
                )
                logging.shutdown()
                sys.stdout.flush()
                sys.stderr.flush()
                os._exit(0)
            return

        app = create_application(config)
    except Exception:
        logger.exception("Session Ops MCP startup failed")
        raise

    logger.info(
        "Starting Session Ops MCP: issuer=%s audience=%s host=%s port=%d "
        "internal_discovery=%s timeout_keep_alive=%d stateless_http=%s",
        config["issuer"],
        config["audience"],
        config["host"],
        config["port"],
        bool(config["discovery_url"]),
        config.get("timeout_keep_alive", DEFAULT_UVICORN_KEEP_ALIVE_SEC),
        bool(config.get("stateless_http", False)),
    )

    logger.info(
        "Memory adapter command: %s",
        _redact_memory_command(config["memory_adapter_command"]),
    )

    uvicorn.run(
        app,
        host=config["host"],
        port=config["port"],
        log_level=config["log_level"],
        access_log=True,
        timeout_graceful_shutdown=5,
        timeout_keep_alive=config.get(
            "timeout_keep_alive", DEFAULT_UVICORN_KEEP_ALIVE_SEC
        ),
    )
    if getattr(app, "shutdown_timed_out", False):
        logger.warning(
            "Exiting immediately after bounded shutdown timeout; "
            "in-flight jobs will be reconciled on next startup"
        )
        logging.shutdown()
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(0)


if __name__ == "__main__":
    main()
