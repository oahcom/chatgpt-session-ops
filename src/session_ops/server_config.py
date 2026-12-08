from __future__ import annotations

import json
import logging
import math
import os
import re
import shutil
import stat

from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

from src.session_ops.authority import (
    PRINCIPAL_ID_RE,
    PrincipalRecord,
    StaticPrincipalDirectory,
)

MEMORY_STDIO_ENV = "SO_MCP_MEMORY_STDIO"
PRINCIPAL_DIRECTORY_ENV = "SO_MCP_PRINCIPAL_DIRECTORY"
EVENTS_KEY_FILE_ENV = "SO_MCP_EVENTS_KEY_FILE"
EVENTS_DB_ENV = "SO_MCP_EVENTS_DB"
EVENTS_RETENTION_SECONDS_ENV = "SO_MCP_EVENTS_RETENTION_SECONDS"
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


def load_events_retention_seconds() -> Optional[int]:
    """Parse optional SO_MCP_EVENTS_RETENTION_SECONDS (1..365 days; unset -> None)."""
    raw = os.environ.get(EVENTS_RETENTION_SECONDS_ENV)
    if raw is None or not raw.strip():
        return None
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise RuntimeError(
            EVENTS_RETENTION_SECONDS_ENV + " must be an integer"
        ) from exc
    if not 86400 <= value <= 365 * 24 * 60 * 60:
        raise RuntimeError(
            EVENTS_RETENTION_SECONDS_ENV + " must be between 86400 and 31536000"
        )
    return value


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

    events_retention_seconds = load_events_retention_seconds()
    if events_retention_seconds is not None:
        config["events_retention_seconds"] = events_retention_seconds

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
