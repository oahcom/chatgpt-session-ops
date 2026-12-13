from __future__ import annotations

import logging

import sys

from typing import Any

import fcntl

import hashlib

import importlib

import json

import logging

import math

import os

import random

import re

import sqlite3

import stat

import sys

import threading

import weakref

import time

import uuid

from contextlib import nullcontext

from concurrent.futures import ThreadPoolExecutor

from datetime import datetime, timedelta, timezone

from pathlib import Path

from typing import Any

from src.session_ops.sqlite_security import (
    prepare_private_sqlite_path,
    secure_sqlite_artifacts,
)

from src.session_ops.reconciliation import (
    AccountReconcileLease,
    ensure_schema as ensure_reconciliation_schema,
    max_age_seconds as reconcile_max_age_seconds,
    max_attempts as reconcile_max_attempts,
    reconciliation_retry_delay,
    reconciliation_candidate_pacing_seconds,
    canonical_conversation_id,
    select_fair_reconciliation_rows,
)

logger = logging.getLogger("src.session_ops.chatgpt_direct_client")
_LOGGER = logging.getLogger("so-mcp.chatgpt-direct")

def _facade_attr(name: str, default: Any) -> Any:
    facade = sys.modules.get("src.session_ops.chatgpt_direct_client")
    if facade is None:
        return default
    return getattr(facade, name, default)


class _ChatGPTDirectClientProxyMeta(type):
    def __getattr__(cls, name: str) -> Any:
        target = _facade_attr(
            "ChatGPTDirectClient",
            globals().get("ChatGPTDirectClient"),
        )
        if target is None or target is cls:
            raise AttributeError(name)
        return getattr(target, name)


class ChatGPTDirectClient(metaclass=_ChatGPTDirectClientProxyMeta):
    """Runtime proxy resolved to the assembled package client class."""
    pass


CHATGPT_CREATE_RECONCILE_TRANSIENT_MAX_ATTEMPTS = 5

CHATGPT_AUTH_RECOVERY_SCAN_INTERVAL_SECONDS = 30.0

CHATGPT_AUTH_RECOVERY_PROBE_COOLDOWN_SECONDS = 60.0

CHATGPT_AUTH_RECOVERY_PROBE_TIMEOUT_SECONDS = 15.0

VALID_EXECUTION_MODES = frozenset(("all", "gateway", "worker"))

CHATGPT_WORKER_QUEUED_POLL_INTERVAL_SECONDS = 0.5

CHATGPT_WORKER_HEARTBEAT_INTERVAL_SECONDS = 10.0

CHATGPT_WORKER_HEARTBEAT_STALE_SECONDS = 60.0

CHATGPT_WORKER_HEARTBEAT_MAX_FUTURE_SKEW_SECONDS = 5.0

CHATGPT_SNAPSHOT_SCHEMA_VERSION = 1

CHATGPT_SNAPSHOT_MAX_BYTES = 4 * 1024 * 1024

CHATGPT_SNAPSHOT_REFRESH_LEASE_SECONDS = 60.0

CHATGPT_SNAPSHOT_REFRESH_DEFAULT_TIMEOUT_SECONDS = 35.0

CHATGPT_SNAPSHOT_REFRESH_POLL_INTERVAL_SECONDS = 0.15

CHATGPT_SNAPSHOT_REFRESH_POLL_MAX_INTERVAL_SECONDS = 0.5

CHATGPT_SNAPSHOT_REFRESH_HEARTBEAT_CHECK_INTERVAL_SECONDS = 2.0

CHATGPT_SNAPSHOT_TTL_DAYS = 3

CHATGPT_SNAPSHOT_MAX_TOTAL_BYTES = 64 * 1024 * 1024

CHATGPT_SNAPSHOT_EVICT_INTERVAL_SECONDS = 600.0

CHATGPT_STALL_QUEUED_THRESHOLD_SECONDS = 300

CHATGPT_STALL_RUNNING_THRESHOLD_SECONDS = 900

SESSION_READ_CONTENT_BUDGET_BYTES = 40000

PER_MESSAGE_METADATA_OVERHEAD_BYTES = 256

def _message_metadata_budget_bytes(message: dict) -> int:
    shell = {
        "message_id": message.get("message_id"),
        "role": message.get("role"),
        "created_at": message.get("created_at"),
        "content": "",
        "content_truncated": True,
        "next_content_offset": 99999999,
        "total_chars": 99999999,
    }
    measured = len(
        json.dumps(
            json.dumps(shell, ensure_ascii=False, separators=(",", ":")),
            ensure_ascii=False,
        ).encode("utf-8")
    )
    return max(PER_MESSAGE_METADATA_OVERHEAD_BYTES, measured)

def _utf8_prefix_by_budget(value: str, max_bytes: int):
    """Return a complete-character prefix within conservative UTF-8 budgets."""
    raw_used = 0
    json_used = 0
    for index, character in enumerate(value):
        raw_size = len(character.encode("utf-8"))
        codepoint = ord(character)
        if 0x20 <= codepoint <= 0x7E:
            json_size = 4 if character in ('"', "\\") else 1
        elif codepoint < 0x20:
            json_size = 4 if character in "\b\f\n\r\t" else 7
        else:
            json_size = raw_size
        if raw_used + raw_size > max_bytes or json_used + json_size > max_bytes:
            return value[:index], index, True, raw_used, json_used
        raw_used += raw_size
        json_used += json_size
    return value, len(value), False, raw_used, json_used

class SessionOpsError(RuntimeError):
    def __init__(self, code: str, detail: str = "", *, retryable: bool = False, status=None):
        self.code = code
        self.retryable = bool(retryable)
        self.status = status
        super().__init__(detail or code)

class _AccountSubmitLock:
    """客户端线程互斥 + CLI 跨进程文件锁的组合上下文管理器。"""

    def __init__(self, thread_lock, cli, account):
        self._thread_lock = thread_lock
        self._cli = cli
        self._account = account
        self._file_context = None
        self._owner_thread_id = None

    @property
    def file_lock_path(self):
        return self._cli.account_submit_lock_path(self._account)

    def acquire(self, blocking=True, timeout=-1):
        if timeout != -1 and not blocking:
            raise ValueError("can't specify a timeout for a non-blocking call")
        deadline = time.monotonic() + timeout if timeout != -1 else None
        if timeout == -1:
            acquired = self._thread_lock.acquire(blocking)
        else:
            acquired = self._thread_lock.acquire(blocking, timeout)

        if not acquired:
            return False

        try:
            if blocking and deadline is None:
                file_context = self._cli.account_submit_lock(self._account)
            elif blocking:
                remaining = max(0.0, deadline - time.monotonic())
                file_context = self._cli.account_submit_lock(
                    self._account, timeout=remaining
                )
            else:
                file_context = self._cli.account_submit_lock(
                    self._account, timeout=0
                )

            file_context.__enter__()
            self._file_context = file_context
            self._owner_thread_id = threading.get_ident()
            return True
        except BaseException as exc:
            self._thread_lock.release()
            # The CLI's non-blocking file-lock attempt reports contention
            # through LockTimeout. Do not turn other locking errors into
            # successful or silently failed acquisitions.
            lock_timeout_type = getattr(self._cli, "LockTimeout", None)
            if (
                not blocking
                or timeout != -1
            ) and (
                isinstance(lock_timeout_type, type)
                and issubclass(lock_timeout_type, BaseException)
                and isinstance(exc, lock_timeout_type)
            ):
                return False
            raise

    def release(self):
        file_context = self._file_context
        if (
            file_context is None
            or self._owner_thread_id != threading.get_ident()
        ):
            raise RuntimeError("release unlocked account submit lock")

        self._file_context = None
        self._owner_thread_id = None
        try:
            file_context.__exit__(None, None, None)
        finally:
            self._thread_lock.release()

    def __enter__(self):
        if not self.acquire():
            raise RuntimeError("failed to acquire account submit lock")
        return self

    def __exit__(self, exc_type, exc, tb):
        file_context = self._file_context
        if (
            file_context is None
            or self._owner_thread_id != threading.get_ident()
        ):
            raise RuntimeError("exit unlocked account submit lock")
        self._file_context = None
        self._owner_thread_id = None
        try:
            return file_context.__exit__(exc_type, exc, tb)
        finally:
            self._thread_lock.release()

def _require_secure_runtime_directory_support() -> None:
    """Fail closed unless descriptor-relative, no-follow directory I/O is available."""
    if (
        not getattr(os, "O_DIRECTORY", 0)
        or not getattr(os, "O_NOFOLLOW", 0)
        or not getattr(os, "O_NONBLOCK", 0)
        or os.open not in getattr(os, "supports_dir_fd", set())
        or os.mkdir not in getattr(os, "supports_dir_fd", set())
        or os.stat not in getattr(os, "supports_dir_fd", set())
        or os.stat not in getattr(os, "supports_follow_symlinks", set())
        or not hasattr(os, "fchmod")
        or not hasattr(os, "geteuid")
    ):
        raise SessionOpsError(
            "DEPENDENCY_UNAVAILABLE",
            "secure runtime directories require O_DIRECTORY, O_NOFOLLOW, O_NONBLOCK, dir_fd, lstat-at, fchmod, and effective-UID support",
        )

def _open_private_runtime_directory(parent_fd: int, name: str) -> int:
    """Create/open one private child directory without following symlinks."""
    _require_secure_runtime_directory_support()
    try:
        try:
            metadata = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            try:
                os.mkdir(name, mode=0o700, dir_fd=parent_fd)
            except FileExistsError:
                pass
        else:
            if not stat.S_ISDIR(metadata.st_mode):
                raise SessionOpsError(
                    "DEPENDENCY_UNAVAILABLE",
                    "runtime directory must not be a symlink and must be a real directory: " + name,
                )
        child_fd = os.open(
            name,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
            dir_fd=parent_fd,
        )
    except SessionOpsError:
        raise
    except OSError as exc:
        raise SessionOpsError(
            "DEPENDENCY_UNAVAILABLE",
            "cannot safely create or open runtime directory " + name,
        ) from exc
    try:
        metadata = os.fstat(child_fd)
        if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.geteuid():
            raise SessionOpsError(
                "DEPENDENCY_UNAVAILABLE",
                "runtime directory must be owned by the service user: " + name,
            )
        os.fchmod(child_fd, 0o700)
        metadata = os.fstat(child_fd)
        if not stat.S_ISDIR(metadata.st_mode) or stat.S_IMODE(metadata.st_mode) != 0o700:
            raise SessionOpsError(
                "DEPENDENCY_UNAVAILABLE",
                "runtime directory must have mode 0700: " + name,
            )
        return child_fd
    except BaseException:
        os.close(child_fd)
        raise

_PROCESS_CLI_OWNER_LOCK = threading.Lock()

_ACTIVE_DIRECT_CLIENTS: "weakref.WeakSet[ChatGPTDirectClient]" = weakref.WeakSet()

_CLI_GLOBAL_STATE_LOCK = threading.RLock()

def _release_process_lock_files(lock_files: Any, *, suppress_errors: bool = True) -> None:
    first_os_error = None
    first_non_os_error = None
    for lock_file in reversed(tuple(lock_files or ())):
        try:
            if not lock_file.closed:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        except (AttributeError, OSError, ValueError) as exc:
            if isinstance(exc, OSError):
                if first_os_error is None:
                    first_os_error = exc
            elif first_non_os_error is None:
                first_non_os_error = exc
        try:
            lock_file.close()
        except (AttributeError, OSError, ValueError) as exc:
            if isinstance(exc, OSError):
                if first_os_error is None:
                    first_os_error = exc
            elif first_non_os_error is None:
                first_non_os_error = exc
    # A non-OSError is never best-effort, even if an earlier OSError occurred.
    if first_non_os_error is not None:
        raise first_non_os_error
    if first_os_error is not None and not suppress_errors:
        raise first_os_error

def _finalize_process_cli_owner(lock_files: Any, owner_lock: threading.Lock) -> None:
    """Release DB/runtime flocks before making the process-global CLI owner available."""
    try:
        _facade_attr("_release_process_lock_files", _release_process_lock_files)(lock_files)
    finally:
        try:
            owner_lock.release()
        except RuntimeError:
            pass

class _ClosingSQLiteConnection(sqlite3.Connection):
    """Close SQLite handles after context-managed commit/rollback.

    sqlite3.Connection.__exit__ commits or rolls back but does not close.
    DirectClient uses with self._connect() in its long-lived worker path;
    returning this subclass prevents one leaked file descriptor per operation.
    """

    def __exit__(self, exc_type, exc_value, traceback):
        try:
            return super().__exit__(exc_type, exc_value, traceback)
        finally:
            self.close()

CHATGPT_READ_HTTP_TIMEOUT_SECONDS = 15.0


def resolve_unique_terminal(
    mapping: dict,
    uid: str,
    terms: list[str],
    in_active: list[str],
    active_depth: dict[str, int],
) -> str | None:
    if not terms:
        return None
    active_candidates = [n for n in in_active if n in active_depth]
    if active_candidates:
        return min(active_candidates, key=lambda n: active_depth[n])
    if len(terms) == 1:
        return terms[0]
    strict_ancestors: set[str] = set()
    for t in terms:
        node = mapping.get(t)
        cur = node.get("parent") if isinstance(node, dict) else None
        seen = {t}
        while isinstance(cur, str) and cur != uid and cur not in seen:
            seen.add(cur)
            strict_ancestors.add(cur)
            pnode = mapping.get(cur)
            cur = pnode.get("parent") if isinstance(pnode, dict) else None
    tips = [t for t in terms if t not in strict_ancestors]
    return tips[0] if len(tips) == 1 else None

_DEFAULT_ACCOUNT_HEALTH = (
    ("acct4", "auth_unavailable", "upstream HTTP 401; awaiting authorized reauthentication and read-only probe"),
    ("acct5", "operator_disabled", "operator disabled; do not reauthenticate"),
)

MAX_PROMPT_CHARS = 32768

def _prepend_turn1_baseline(prompt: str, *, repository: str | None = None) -> str:
    try:
        from scripts.baseline_prefix import prepend_baseline_digest
    except ImportError:
        try:
            from baseline_prefix import prepend_baseline_digest
        except ImportError:
            return prompt
    return prepend_baseline_digest(
        prompt,
        max_total_chars=MAX_PROMPT_CHARS,
        repository=repository,
    )

def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")

__all__ = ['fcntl', 'hashlib', 'importlib', 'json', 'logging', 'math', 'os', 'random', 're', 'sqlite3', 'stat', 'sys', 'threading', 'weakref', 'time', 'uuid', 'nullcontext', 'ThreadPoolExecutor', 'datetime', 'timedelta', 'timezone', 'Path', 'Any', 'prepare_private_sqlite_path', 'secure_sqlite_artifacts', 'AccountReconcileLease', 'ensure_reconciliation_schema', 'reconcile_max_age_seconds', 'reconcile_max_attempts', 'reconciliation_retry_delay', 'reconciliation_candidate_pacing_seconds', 'canonical_conversation_id', 'select_fair_reconciliation_rows', '_LOGGER', 'CHATGPT_CREATE_RECONCILE_TRANSIENT_MAX_ATTEMPTS', 'CHATGPT_AUTH_RECOVERY_SCAN_INTERVAL_SECONDS', 'CHATGPT_AUTH_RECOVERY_PROBE_COOLDOWN_SECONDS', 'CHATGPT_AUTH_RECOVERY_PROBE_TIMEOUT_SECONDS', 'VALID_EXECUTION_MODES', 'CHATGPT_WORKER_QUEUED_POLL_INTERVAL_SECONDS', 'CHATGPT_WORKER_HEARTBEAT_INTERVAL_SECONDS', 'CHATGPT_WORKER_HEARTBEAT_STALE_SECONDS', 'CHATGPT_WORKER_HEARTBEAT_MAX_FUTURE_SKEW_SECONDS', 'CHATGPT_SNAPSHOT_SCHEMA_VERSION', 'CHATGPT_SNAPSHOT_MAX_BYTES', 'CHATGPT_SNAPSHOT_REFRESH_LEASE_SECONDS', 'CHATGPT_SNAPSHOT_REFRESH_DEFAULT_TIMEOUT_SECONDS', 'CHATGPT_SNAPSHOT_REFRESH_POLL_INTERVAL_SECONDS', 'CHATGPT_SNAPSHOT_REFRESH_POLL_MAX_INTERVAL_SECONDS', 'CHATGPT_SNAPSHOT_REFRESH_HEARTBEAT_CHECK_INTERVAL_SECONDS', 'CHATGPT_SNAPSHOT_TTL_DAYS', 'CHATGPT_SNAPSHOT_MAX_TOTAL_BYTES', 'CHATGPT_SNAPSHOT_EVICT_INTERVAL_SECONDS', 'CHATGPT_STALL_QUEUED_THRESHOLD_SECONDS', 'CHATGPT_STALL_RUNNING_THRESHOLD_SECONDS', 'SESSION_READ_CONTENT_BUDGET_BYTES', 'PER_MESSAGE_METADATA_OVERHEAD_BYTES', '_message_metadata_budget_bytes', '_utf8_prefix_by_budget', 'SessionOpsError', '_AccountSubmitLock', '_require_secure_runtime_directory_support', '_open_private_runtime_directory', '_PROCESS_CLI_OWNER_LOCK', '_ACTIVE_DIRECT_CLIENTS', '_CLI_GLOBAL_STATE_LOCK', '_release_process_lock_files', '_finalize_process_cli_owner', '_ClosingSQLiteConnection', 'logger', 'CHATGPT_READ_HTTP_TIMEOUT_SECONDS', 'resolve_unique_terminal', '_DEFAULT_ACCOUNT_HEALTH', 'MAX_PROMPT_CHARS', '_prepend_turn1_baseline', '_now', '_facade_attr', 'ChatGPTDirectClient']
