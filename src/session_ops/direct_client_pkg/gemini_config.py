"""Fail-Closed environment configuration for the so-mcp Gemini channel router."""

from __future__ import annotations

import ipaddress
import math
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping
from urllib.parse import urlsplit

VALID_PROVIDERS = frozenset({"chatgpt", "gemini", "auto"})
VALID_ROUTING_POLICIES = frozenset({"chatgpt_only", "gemini_only", "gemini_first"})
VALID_TARGET_CHANNELS = frozenset({"chatgpt", "gemini", "gemini_first"})

MAX_GEMINI_NODES = 4
LOCAL_VM43_BRIDGE_PORT = 3393
LOCAL_VM43_HARD_MAX_CONCURRENCY = 2
MAX_TOTAL_COMBINED_WORKERS = 28
SO_MCP_DEFAULT_PORT = 8791


class GeminiConfigError(RuntimeError):
    """Raised when Gemini channel configuration violates Fail-Closed bounds."""


@dataclass(frozen=True)
class GeminiNodeConfig:
    url: str
    host: str
    port: int
    priority: int
    max_concurrency: int


@dataclass(frozen=True)
class GeminiRuntimeConfig:
    enabled: bool
    nodes: tuple[GeminiNodeConfig, ...]
    max_workers: int
    max_queue_size: int
    connect_timeout_sec: float
    first_byte_timeout_sec: float
    total_timeout_sec: float
    queue_wait_timeout_sec: float
    fallback_wait_sec: float
    health_interval_sec: float
    health_timeout_sec: float
    cb_failure_threshold: int
    cb_cooldown_sec: float
    local_min_free_mb: int
    max_reply_bytes: int
    default_routing_policy: str
    forbidden_port: int = SO_MCP_DEFAULT_PORT
    bridge_token: str | None = None
    bridge_token_file: str | None = None
    probe_interval_sec: float = 12.0


def _parse_bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = env.get(name)
    if raw is None or not raw.strip():
        return default
    val = raw.strip().lower()
    if val in ("1", "true"):
        return True
    if val in ("0", "false"):
        return False
    raise GeminiConfigError(f"invalid boolean for {name}: {raw!r}")


def _parse_int(
    env: Mapping[str, str], name: str, default: int, *, min_val: int, max_val: int
) -> int:
    raw = env.get(name)
    if raw is None or not raw.strip():
        return default
    text = raw.strip()
    if text.lower() in ("true", "false"):
        raise GeminiConfigError(f"invalid integer for {name}: {raw!r}")
    try:
        value = int(text, 10)
    except ValueError as exc:
        raise GeminiConfigError(f"invalid integer for {name}: {raw!r}") from exc
    if not (min_val <= value <= max_val):
        raise GeminiConfigError(
            f"{name}={value} out of allowed bounds [{min_val}, {max_val}]"
        )
    return value


def _parse_float(
    env: Mapping[str, str], name: str, default: float, *, min_val: float, max_val: float
) -> float:
    raw = env.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except (ValueError, OverflowError) as exc:
        raise GeminiConfigError(f"invalid float for {name}: {raw!r}") from exc
    if not math.isfinite(value) or not (min_val <= value <= max_val):
        raise GeminiConfigError(
            f"{name}={raw!r} out of allowed bounds [{min_val}, {max_val}]"
        )
    return value


def validate_loopback_bridge_url(raw_url: str, *, forbidden_port: int = SO_MCP_DEFAULT_PORT) -> tuple[str, str, int]:
    """Validate strict loopback-only http://127.0.0.1:<port> or http://[::1]:<port>."""
    text = raw_url.strip()
    if not text or any(ch.isspace() for ch in text):
        raise GeminiConfigError(f"invalid Gemini bridge URL: {raw_url!r}")
    parsed = urlsplit(text)
    if parsed.scheme != "http":
        raise GeminiConfigError(
            f"Gemini bridge URL must use http:// loopback scheme: {raw_url!r}"
        )
    if parsed.username is not None or parsed.password is not None:
        raise GeminiConfigError(f"Gemini bridge URL must not contain userinfo: {raw_url!r}")
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise GeminiConfigError(
            f"Gemini bridge URL must not contain path/query/fragment: {raw_url!r}"
        )
    host = parsed.hostname
    if host is None:
        raise GeminiConfigError(f"Gemini bridge URL missing host: {raw_url!r}")
    # Reject hostnames (including 'localhost'), octal/decimal IPs, 0.0.0.0, IPv4-mapped IPv6.
    if host not in ("127.0.0.1", "::1"):
        raise GeminiConfigError(
            f"Gemini bridge URL host must be literal 127.0.0.1 or ::1: {raw_url!r}"
        )
    try:
        addr = ipaddress.ip_address(host)
    except ValueError as exc:
        raise GeminiConfigError(f"invalid IP address in Gemini bridge URL: {raw_url!r}") from exc
    if not addr.is_loopback or getattr(addr, "ipv4_mapped", None) is not None:
        raise GeminiConfigError(f"non-loopback Gemini bridge URL rejected: {raw_url!r}")
    try:
        port = parsed.port
    except ValueError as exc:
        raise GeminiConfigError(f"invalid port in Gemini bridge URL: {raw_url!r}") from exc
    if port is None or not (1024 <= port <= 65535):
        raise GeminiConfigError(
            f"Gemini bridge URL port must be in [1024, 65535]: {raw_url!r}"
        )
    if port == forbidden_port:
        raise GeminiConfigError(
            f"Gemini bridge URL port must not collide with so-mcp port {forbidden_port}: {raw_url!r}"
        )
    canonical_host = f"[{host}]" if ":" in host else host
    return f"http://{canonical_host}:{port}", host, port


def _parse_nodes(
    env: Mapping[str, str],
    *,
    forbidden_port: int = SO_MCP_DEFAULT_PORT,
) -> tuple[GeminiNodeConfig, ...]:
    raw_nodes = (env.get("SO_MCP_GEMINI_NODES") or "").strip()
    if not raw_nodes:
        return ()
    entries = [part.strip() for part in raw_nodes.split(",") if part.strip()]
    if len(entries) > MAX_GEMINI_NODES:
        raise GeminiConfigError(
            f"SO_MCP_GEMINI_NODES specifies {len(entries)} nodes; max allowed is {MAX_GEMINI_NODES}"
        )
    nodes: list[GeminiNodeConfig] = []
    seen_urls: set[str] = set()
    default_priority = 100
    for idx, entry in enumerate(entries):
        parts = [p.strip() for p in entry.split("|")]
        if len(parts) > 3:
            raise GeminiConfigError(f"malformed SO_MCP_GEMINI_NODES entry: {entry!r}")
        canonical_url, host, port = validate_loopback_bridge_url(
            parts[0], forbidden_port=forbidden_port
        )
        if canonical_url in seen_urls:
            raise GeminiConfigError(f"duplicate Gemini bridge node URL: {canonical_url}")
        seen_urls.add(canonical_url)

        if len(parts) >= 2 and parts[1]:
            try:
                priority = int(parts[1], 10)
            except ValueError as exc:
                raise GeminiConfigError(
                    f"invalid priority in SO_MCP_GEMINI_NODES entry {entry!r}"
                ) from exc
            if not (1 <= priority <= 1000):
                raise GeminiConfigError(
                    f"node priority {priority} out of bounds [1, 1000] in {entry!r}"
                )
        else:
            priority = max(1, default_priority - idx * 20)

        default_conc = 1 if port == LOCAL_VM43_BRIDGE_PORT else 4
        if len(parts) == 3 and parts[2]:
            try:
                max_conc = int(parts[2], 10)
            except ValueError as exc:
                raise GeminiConfigError(
                    f"invalid max_concurrency in SO_MCP_GEMINI_NODES entry {entry!r}"
                ) from exc
        else:
            max_conc = default_conc

        max_allowed_conc = (
            LOCAL_VM43_HARD_MAX_CONCURRENCY
            if port == LOCAL_VM43_BRIDGE_PORT
            else 12
        )
        if not (1 <= max_conc <= max_allowed_conc):
            raise GeminiConfigError(
                f"node concurrency {max_conc} for {canonical_url} out of bounds [1, {max_allowed_conc}]"
            )
        nodes.append(
            GeminiNodeConfig(
                url=canonical_url,
                host=host,
                port=port,
                priority=priority,
                max_concurrency=max_conc,
            )
        )
    return tuple(nodes)


def _load_bridge_token(env: Mapping[str, str]) -> tuple[str | None, str | None]:
    raw_path = (env.get("SO_MCP_GEMINI_BRIDGE_TOKEN_FILE") or "").strip()
    if not raw_path:
        return None, None
    path = Path(raw_path)
    if not path.is_absolute():
        raise GeminiConfigError("SO_MCP_GEMINI_BRIDGE_TOKEN_FILE must be an absolute path")
    if os.name == "nt" and path.is_symlink():
        raise GeminiConfigError("SO_MCP_GEMINI_BRIDGE_TOKEN_FILE must be a regular non-symlink file")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError as exc:
        raise GeminiConfigError(
            f"cannot open SO_MCP_GEMINI_BRIDGE_TOKEN_FILE {raw_path!r}: {exc}"
        ) from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise GeminiConfigError("SO_MCP_GEMINI_BRIDGE_TOKEN_FILE must be a regular non-symlink file")
        if os.name != "nt":
            if stat.S_IMODE(info.st_mode) & 0o077:
                raise GeminiConfigError(
                    "SO_MCP_GEMINI_BRIDGE_TOKEN_FILE must have permissions 0600 or stricter"
                )
            if info.st_uid != os.geteuid():
                raise GeminiConfigError(
                    "SO_MCP_GEMINI_BRIDGE_TOKEN_FILE must be owned by the service user"
                )
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            fd = -1
            token = fh.read().strip()
    except (OSError, UnicodeDecodeError) as exc:
        raise GeminiConfigError(f"failed reading SO_MCP_GEMINI_BRIDGE_TOKEN_FILE: {exc}") from exc
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
    if not token:
        raise GeminiConfigError("SO_MCP_GEMINI_BRIDGE_TOKEN_FILE must not be empty")
    return token, str(path)


def resolve_routing_policy(
    *,
    provider: str | None,
    routing_policy: str | None,
    default_routing_policy: str = "chatgpt_only",
) -> tuple[str, str]:
    """Validate and resolve (routing_policy, target_channel) for a job."""
    if (
        not isinstance(default_routing_policy, str)
        or default_routing_policy not in VALID_ROUTING_POLICIES
    ):
        raise ValueError(f"invalid default_routing_policy: {default_routing_policy!r}")
    if provider is not None:
        if not isinstance(provider, str) or provider not in VALID_PROVIDERS:
            raise ValueError(f"invalid provider: {provider!r}")
    if routing_policy is not None:
        if not isinstance(routing_policy, str) or routing_policy not in VALID_ROUTING_POLICIES:
            raise ValueError(f"invalid routing_policy: {routing_policy!r}")
        resolved_policy = routing_policy
    elif provider == "gemini":
        resolved_policy = "gemini_only"
    elif provider == "chatgpt":
        resolved_policy = "chatgpt_only"
    else:
        resolved_policy = default_routing_policy

    if resolved_policy == "chatgpt_only":
        return resolved_policy, "chatgpt"
    if resolved_policy == "gemini_only":
        return resolved_policy, "gemini"
    return resolved_policy, "gemini_first"


def load_gemini_config_from_env(
    env: Mapping[str, str] | None = None,
    *,
    chatgpt_workers: int = 16,
) -> GeminiRuntimeConfig:
    """Parse and strictly validate Gemini channel settings from environment."""
    source = os.environ if env is None else env
    enabled = _parse_bool(source, "SO_MCP_GEMINI_ENABLED", False)

    raw_policy = (source.get("SO_MCP_DEFAULT_ROUTING_POLICY") or "chatgpt_only").strip()
    if raw_policy not in VALID_ROUTING_POLICIES:
        raise GeminiConfigError(
            f"invalid SO_MCP_DEFAULT_ROUTING_POLICY: {raw_policy!r}"
        )

    raw_so_mcp_port = (source.get("SO_MCP_PORT") or "").strip()
    forbidden_port = SO_MCP_DEFAULT_PORT
    if raw_so_mcp_port:
        try:
            forbidden_port = int(raw_so_mcp_port, 10)
        except ValueError as exc:
            raise GeminiConfigError(f"invalid SO_MCP_PORT: {raw_so_mcp_port!r}") from exc
        if not (1 <= forbidden_port <= 65535):
            raise GeminiConfigError(f"SO_MCP_PORT out of range [1, 65535]: {forbidden_port}")

    if not enabled and raw_policy == "gemini_only":
        raise GeminiConfigError(
            "SO_MCP_DEFAULT_ROUTING_POLICY=gemini_only requires SO_MCP_GEMINI_ENABLED=1"
        )

    nodes = _parse_nodes(source, forbidden_port=forbidden_port)
    max_workers = _parse_int(source, "SO_MCP_GEMINI_MAX_WORKERS", 8, min_val=1, max_val=12)
    max_queue_size = _parse_int(source, "SO_MCP_GEMINI_MAX_QUEUE_SIZE", 24, min_val=4, max_val=64)
    connect_timeout_sec = _parse_float(
        source, "SO_MCP_GEMINI_CONNECT_TIMEOUT_SEC", 3.0, min_val=1.0, max_val=10.0
    )
    first_byte_timeout_sec = _parse_float(
        source, "SO_MCP_GEMINI_FIRST_BYTE_TIMEOUT_SEC", 20.0, min_val=5.0, max_val=60.0
    )
    total_timeout_sec = _parse_float(
        source, "SO_MCP_GEMINI_TOTAL_TIMEOUT_SEC", 300.0, min_val=30.0, max_val=3600.0
    )
    queue_wait_timeout_sec = _parse_float(
        source, "SO_MCP_GEMINI_QUEUE_WAIT_TIMEOUT_SEC", 90.0, min_val=5.0, max_val=300.0
    )
    probe_interval_sec = _parse_float(
        source, "SO_MCP_GEMINI_PROBE_INTERVAL_SEC", 12.0, min_val=0.05, max_val=60.0
    )
    fallback_wait_sec = _parse_float(
        source, "SO_MCP_GEMINI_FALLBACK_WAIT_SEC", 20.0, min_val=0.0, max_val=120.0
    )
    health_interval_sec = _parse_float(
        source, "SO_MCP_GEMINI_HEALTH_INTERVAL_SEC", 10.0, min_val=3.0, max_val=60.0
    )
    health_timeout_sec = _parse_float(
        source, "SO_MCP_GEMINI_HEALTH_TIMEOUT_SEC", 3.0, min_val=1.0, max_val=10.0
    )
    cb_failure_threshold = _parse_int(
        source, "SO_MCP_GEMINI_CB_FAILURE_THRESHOLD", 3, min_val=1, max_val=10
    )
    cb_cooldown_sec = _parse_float(
        source, "SO_MCP_GEMINI_CB_COOLDOWN_SEC", 45.0, min_val=5.0, max_val=300.0
    )
    local_min_free_mb = _parse_int(
        source, "SO_MCP_GEMINI_LOCAL_MIN_FREE_MB", 768, min_val=256, max_val=2048
    )
    max_reply_bytes = _parse_int(
        source, "SO_MCP_GEMINI_MAX_REPLY_BYTES", 2097152, min_val=65536, max_val=4194304
    )
    if enabled:
        bridge_token, bridge_token_file = _load_bridge_token(source)
    else:
        bridge_token, bridge_token_file = None, None

    if first_byte_timeout_sec > total_timeout_sec:
        raise GeminiConfigError(
            "SO_MCP_GEMINI_FIRST_BYTE_TIMEOUT_SEC must be <= SO_MCP_GEMINI_TOTAL_TIMEOUT_SEC"
        )
    if enabled:
        if not nodes:
            raise GeminiConfigError(
                "SO_MCP_GEMINI_ENABLED=1 requires non-empty SO_MCP_GEMINI_NODES"
            )
        if chatgpt_workers + max_workers > MAX_TOTAL_COMBINED_WORKERS:
            raise GeminiConfigError(
                f"combined worker threads ({chatgpt_workers} + {max_workers}) exceed "
                f"hard cap {MAX_TOTAL_COMBINED_WORKERS}"
            )

    return GeminiRuntimeConfig(
        enabled=enabled,
        nodes=nodes,
        max_workers=max_workers,
        max_queue_size=max_queue_size,
        connect_timeout_sec=connect_timeout_sec,
        first_byte_timeout_sec=first_byte_timeout_sec,
        total_timeout_sec=total_timeout_sec,
        queue_wait_timeout_sec=queue_wait_timeout_sec,
        fallback_wait_sec=fallback_wait_sec,
        health_interval_sec=health_interval_sec,
        health_timeout_sec=health_timeout_sec,
        cb_failure_threshold=cb_failure_threshold,
        cb_cooldown_sec=cb_cooldown_sec,
        local_min_free_mb=local_min_free_mb,
        max_reply_bytes=max_reply_bytes,
        default_routing_policy=raw_policy,
        forbidden_port=forbidden_port,
        bridge_token=bridge_token,
        bridge_token_file=bridge_token_file,
        probe_interval_sec=probe_interval_sec,
    )
