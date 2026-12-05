"""In-process MCP adapter backed by a bounded, durable SQLite job queue.

There is no HTTP sidecar, mTLS client, Gateway service, or external worker.
The upstream CLI module remains the sole ChatGPT protocol implementation;
queued jobs are executed by a bounded in-process executor.
"""
from __future__ import annotations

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
)

_LOGGER = logging.getLogger("so-mcp.chatgpt-direct")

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
CHATGPT_SNAPSHOT_TTL_DAYS = 14
CHATGPT_SNAPSHOT_MAX_TOTAL_BYTES = 256 * 1024 * 1024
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


# scripts.chatgpt_send exposes process-global configuration. Exactly one
# DirectClient may own that module in a process, regardless of DB/runtime path.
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
        _release_process_lock_files(lock_files)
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


logger = logging.getLogger(__name__)

CHATGPT_READ_HTTP_TIMEOUT_SECONDS = 15.0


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


class ChatGPTDirectClient:
    def __init__(
        self,
        database_path: str | Path,
        *,
        repository_root: str | Path,
        accounts_dir: str | Path,
        runtime_dir: str | Path,
        legacy_database_path: str | Path | None = None,
        max_workers: int = 1,
        events_store: Any = None,
        # Capacity includes the active job: one executor slot plus eight
        # durable queued jobs. Keep this aligned with the MCP admission bound.
        max_queue_size: int = 9,
        allow_multi_worker: bool = False,
        enable_async_harvest: bool = False,
        submitting_timeout_seconds: float = 180.0,
        pre_submit_transient_retries: int = 2,
        pre_submit_retry_base_delay: float = 0.25,
        pre_submit_retry_max_delay: float = 1.5,
        sleep_fn=None,
        jitter_fn=None,
        completion_event_publisher: Any | None = None,
        memory_adapter_command: Any | None = None,
        execution_mode: str = "all",
    ):
        raw_database_path = os.fspath(database_path)
        if raw_database_path == ":memory:":
            raise ValueError("the durable ChatGPT job queue requires a file-backed SQLite database")
        self.database_path = Path(
            os.path.abspath(os.path.expanduser(raw_database_path))
        )
        self.events_store = events_store
        prepare_private_sqlite_path(self.database_path)
        self.repository_root = Path(repository_root).resolve()
        self.accounts_dir = Path(accounts_dir).resolve()
        self.runtime_dir = Path(runtime_dir).resolve()
        self.prompt_dir = self.runtime_dir / "prompts"
        if allow_multi_worker:
            if (
                type(max_workers) is not int
                or not 1 <= max_workers <= 32
                or type(max_queue_size) is not int
                or not 1 <= max_queue_size <= 512
            ):
                raise ValueError("multi-worker queue requires 1..32 workers and 1..512 max_queue_size")
        else:
            if (
                type(max_workers) is not int
                or max_workers != 1
                or type(max_queue_size) is not int
                or not 1 <= max_queue_size <= 9
            ):
                raise ValueError("the direct ChatGPT queue requires one consumer and at most nine outstanding jobs")
        self.max_workers = max_workers
        self.max_queue_size = max_queue_size
        self.allow_multi_worker = bool(allow_multi_worker)
        self.enable_async_harvest = bool(enable_async_harvest)
        self.submitting_timeout_seconds = max(1.0, float(submitting_timeout_seconds))
        self._active_job_workers = set()
        self._active_job_workers_lock = threading.RLock()
        self._pre_submit_transient_retries = max(
            0, int(pre_submit_transient_retries)
        )
        try:
            retry_base_delay = float(pre_submit_retry_base_delay)
            if not math.isfinite(retry_base_delay):
                retry_base_delay = 0.25
        except (TypeError, ValueError, OverflowError):
            retry_base_delay = 0.25
        self._pre_submit_retry_base_delay = max(0.0, retry_base_delay)
        try:
            retry_max_delay = float(pre_submit_retry_max_delay)
            if not math.isfinite(retry_max_delay):
                retry_max_delay = 1.5
        except (TypeError, ValueError, OverflowError):
            retry_max_delay = 1.5
        self._pre_submit_retry_max_delay = max(0.0, retry_max_delay)
        self._sleep_fn = sleep_fn or time.sleep
        self._jitter_fn = jitter_fn or random.uniform
        self.memory_adapter_command = tuple(memory_adapter_command) if memory_adapter_command else None
        self._completion_event_publisher = completion_event_publisher
        self._db_lock = threading.RLock()
        self._job_waiters = threading.Condition()
        self._rotation_lock = _CLI_GLOBAL_STATE_LOCK
        self._lifecycle_lock = threading.Lock()
        self._closed = False
        self._shutdown_timed_out = False
        self._locks_guard = threading.Lock()
        self._account_submit_locks: dict[str, threading.Lock] = {}
        self._conv_locks: dict[str, threading.Lock] = {}
        self._harvest_wakeup = threading.Event()
        self._harvest_rate_limit_lock = threading.Lock()
        self._harvest_get_locks: dict[str, threading.Lock] = {}
        self._harvest_account_cooldowns: dict[str, float] = {}
        self._harvest_account_last_get: dict[str, float] = {}
        self._harvest_account_429_strikes: dict[str, int] = {}
        # Generation counts 429 events, allowing stale successful GETs to be ignored.
        self._harvest_account_429_generations: dict[str, int] = {}
        self._harvest_in_flight_lock = threading.Lock()
        self._harvest_in_flight_accounts: set[str] = set()
        self._snapshot_refresh_in_flight_conversations: set[str] = set()
        self._reconcile_metrics_log_lock = threading.Lock()
        self._reconcile_metrics_last_at: float | None = None
        self._reconcile_metrics_last_key: tuple | None = None
        self._harvest_executor: ThreadPoolExecutor | None = None
        self._harvest_thread: threading.Thread | None = None
        self._emergency_unavailable_accounts = set()

        self._auth_recovery_lock = threading.Lock()
        self._auth_recovery_last_scan_at: float = 0.0
        self._auth_recovery_seen_fingerprints: dict[str, str] = {}
        self._auth_recovery_next_probe_at: dict[str, float] = {}
        self._worker_heartbeat_last_at: float = 0.0
        self._worker_heartbeat_seq: int = 0
        self._emergency_quarantine_deadlines = {}
        self._quarantine_storage_failed = False
        self._emergency_quarantine_path = self.runtime_dir / "account-quarantine.json"
        self._quarantine_fatal_path = self.runtime_dir / ".account-quarantine-fatal"
        if execution_mode not in VALID_EXECUTION_MODES:
            raise ValueError(
                f"execution_mode must be one of {sorted(VALID_EXECUTION_MODES)!r}"
            )
        self.execution_mode = execution_mode
        self._executor = None
        self._process_cli_owner_acquired = False
        self._process_lock_files = ()
        if self.execution_mode != "gateway":
            if not _PROCESS_CLI_OWNER_LOCK.acquire(blocking=False):
                raise SessionOpsError(
                    "SERVICE_UNAVAILABLE",
                    "another ChatGPTDirectClient instance already owns the process-global CLI runtime",
                )
            self._process_cli_owner_acquired = True
        try:
            if self.execution_mode != "gateway":
                self._process_lock_files = self._acquire_process_lock()
                self._process_cli_owner_finalizer = weakref.finalize(
                    self,
                    _finalize_process_cli_owner,
                    self._process_lock_files,
                    _PROCESS_CLI_OWNER_LOCK,
                )
                self._executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="chatgpt-session")
            self._prepare_runtime()
            self._initialize_database(legacy_database_path)
            self._cli = self._load_cli()
            self._load_emergency_quarantine()
            if self.execution_mode != "gateway":
                if self.enable_async_harvest:
                    self._harvest_executor = ThreadPoolExecutor(
                        max_workers=min(8, max(2, int(self.max_workers))),
                        thread_name_prefix="chatgpt-harvest-worker",
                    )
                    self._harvest_thread = threading.Thread(
                        target=self._harvest_loop,
                        name="chatgpt-harvest",
                        daemon=True,
                    )
                    self._harvest_thread.start()
                self._recover_queued_jobs()
                self._recover_finalization_jobs()
            _ACTIVE_DIRECT_CLIENTS.add(self)
        except BaseException:
            try:
                executor = getattr(self, "_executor", None)
                if executor is not None:
                    executor.shutdown(wait=True, cancel_futures=True)
                harvest_executor = getattr(self, "_harvest_executor", None)
                if harvest_executor is not None:
                    harvest_executor.shutdown(wait=True, cancel_futures=True)
            finally:
                try:
                    self._release_process_lock()
                finally:
                    self._release_process_cli_owner()
            raise

    @classmethod
    def from_env(
        cls,
        database_path: str | Path,
        *,
        events_store: Any = None,
        execution_mode: str | None = None,
        memory_adapter_command: Any | None = None,
    ):
        root = Path(os.environ.get("CHATGPT_SESSION_OPS_ROOT", Path(__file__).resolve().parents[2]))
        raw_workers = os.environ.get("SO_MCP_CHATGPT_WORKERS", "6").strip()
        try:
            workers = max(1, min(32, int(raw_workers)))
        except ValueError:
            workers = 6
        raw_qsize = os.environ.get("SO_MCP_CHATGPT_MAX_QUEUE_SIZE", "").strip()
        try:
            qsize = max(9, min(512, int(raw_qsize))) if raw_qsize else max(64, workers * 4)
        except ValueError:
            qsize = max(64, workers * 4)
        return cls(
            database_path,
            repository_root=root,
            accounts_dir=os.environ.get("CHATGPT_SESSION_OPS_ACCOUNTS_DIR", "/var/lib/chatgpt-session-ops/accounts"),
            runtime_dir=os.environ.get("CHATGPT_SESSION_OPS_RUNTIME_DIR", "/var/lib/so-mcp/chatgpt-session-ops"),
            # Legacy metadata is migrated once by the root-owned migration
            # command; the running MCP service never reads the old database.
            legacy_database_path=None,
            max_workers=workers,
            max_queue_size=qsize,
            allow_multi_worker=True,
            enable_async_harvest=True,
            events_store=events_store,
            memory_adapter_command=memory_adapter_command,
            execution_mode=(
                execution_mode
                if execution_mode is not None
                else os.environ.get("SO_MCP_ROLE", "all")
            ),
        )


    def start(self) -> None:
        """ASGI lifespan hook; the durable executor is initialized in __init__."""
        with self._lifecycle_lock:
            if self._closed:
                raise SessionOpsError("SERVICE_UNAVAILABLE", "ChatGPT executor is shutting down")

    @property
    def shutdown_timed_out(self) -> bool:
        """Return True if a bounded stop() returned with workers still running."""
        return self._shutdown_timed_out

    def stop(self, wait_timeout: float | None = None) -> None:
        """Drain active work and cancel queued futures for restart recovery.

        When ``wait_timeout`` is None (default), wait until all running
        executor workers finish cleanly. When ``wait_timeout`` is set (e.g.
        from ASGI ``lifespan.shutdown``), cancel queued futures immediately,
        wait at most ``wait_timeout`` seconds for active workers and the
        harvest thread, and return without blocking shutdown indefinitely.
        """
        with self._lifecycle_lock:
            if self._closed:
                return
            self._closed = True
        # Queued jobs remain status='queued' in SQLite and are recovered on
        # the next process start. Only the single active remote operation is
        # allowed to finish before the service exits.
        self._harvest_wakeup.set()
        self._notify_job_waiters()
        try:
            if wait_timeout is None:
                if self._executor is not None:
                    self._executor.shutdown(wait=True, cancel_futures=True)
                    harvest_timeout = 5.0
                else:
                    harvest_timeout = 0.0
            else:
                bounded_timeout = max(0.0, float(wait_timeout))
                deadline = time.monotonic() + bounded_timeout
                if self._executor is not None:
                    self._executor.shutdown(wait=False, cancel_futures=True)
                    threads = list(getattr(self._executor, "_threads", ()))
                else:
                    threads = []
                for thread in threads:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    if thread.is_alive():
                        thread.join(timeout=remaining)
                alive_workers = [t for t in threads if t.is_alive()]
                if alive_workers:
                    self._shutdown_timed_out = True
                    logger.warning(
                        "chatgpt_direct_client_stop_timed_out timeout=%.2f alive_workers=%d",
                        bounded_timeout,
                        len(alive_workers),
                    )
                harvest_timeout = max(0.0, deadline - time.monotonic())
            if self._harvest_thread is not None and self._harvest_thread.is_alive():
                self._harvest_thread.join(timeout=harvest_timeout)
                if wait_timeout is not None and self._harvest_thread.is_alive():
                    self._shutdown_timed_out = True
                    logger.warning(
                        "chatgpt_direct_client_harvest_stop_timed_out timeout=%.2f",
                        bounded_timeout,
                    )
            with self._lifecycle_lock:
                harvest_executor = self._harvest_executor
            if harvest_executor is not None:
                if wait_timeout is None:
                    harvest_executor.shutdown(wait=True, cancel_futures=True)
                else:
                    harvest_executor.shutdown(wait=False, cancel_futures=True)
                    harvest_threads = list(getattr(harvest_executor, "_threads", ()))
                    for thread in harvest_threads:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            break
                        if thread.is_alive():
                            thread.join(timeout=remaining)
                    alive_harvest_workers = [
                        t for t in harvest_threads if t.is_alive()
                    ]
                    if alive_harvest_workers:
                        self._shutdown_timed_out = True
                        logger.warning(
                            "chatgpt_direct_client_harvest_executor_stop_timed_out timeout=%.2f alive_workers=%d",
                            bounded_timeout,
                            len(alive_harvest_workers),
                        )
        finally:
            if getattr(self, "execution_mode", "all") != "gateway":
                self._clear_worker_heartbeat()
            try:
                # A timed-out worker may still have live threads using the
                # database. Keep its process lock until process exit so a
                # replacement Worker cannot start concurrently.
                if not getattr(self, "_shutdown_timed_out", False):
                    self._release_process_lock()
            finally:
                try:
                    self._release_process_cli_owner()
                finally:
                    _ACTIVE_DIRECT_CLIENTS.discard(self)

    def _release_process_cli_owner(self) -> None:
        if not getattr(self, "_process_cli_owner_acquired", False):
            return
        self._process_cli_owner_acquired = False
        finalizer = getattr(self, "_process_cli_owner_finalizer", None)
        if finalizer is not None and finalizer.alive:
            finalizer.detach()
        _PROCESS_CLI_OWNER_LOCK.release()

    def _acquire_process_lock(self) -> tuple[Any, ...]:
        """Enforce one process per DB and one process per account runtime.

        Acquire the durable queue DB lock first, then the shared account/runtime
        lock. The runtime directory and lock entry stay pinned through openat so
        a path replacement cannot redirect permission changes or lock creation.
        """
        self.runtime_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        required_dir_flags = ("O_DIRECTORY", "O_NOFOLLOW", "O_NONBLOCK")
        if (
            any(not hasattr(os, flag) for flag in required_dir_flags)
            or os.open not in getattr(os, "supports_dir_fd", set())
            or not hasattr(os, "fchmod")
        ):
            raise SessionOpsError(
                "DEPENDENCY_UNAVAILABLE",
                "secure runtime locking requires O_DIRECTORY, O_NOFOLLOW, dir_fd, and fchmod support",
            )

        runtime_dir_fd = None
        lock_files = []
        try:
            runtime_dir_fd = os.open(
                self.runtime_dir,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NONBLOCK,
            )
            runtime_info = os.fstat(runtime_dir_fd)
            if not stat.S_ISDIR(runtime_info.st_mode) or runtime_info.st_uid != os.geteuid():
                raise SessionOpsError(
                    "DEPENDENCY_UNAVAILABLE",
                    "runtime directory must be a real directory owned by the service user",
                )
            if runtime_info.st_mode & 0o077:
                os.fchmod(runtime_dir_fd, 0o700)
                runtime_info = os.fstat(runtime_dir_fd)
            if runtime_info.st_mode & 0o077:
                raise SessionOpsError(
                    "DEPENDENCY_UNAVAILABLE",
                    "runtime directory must be private (mode 0700)",
                )
            self._runtime_dir_identity = (runtime_info.st_dev, runtime_info.st_ino)

            lock_specs = (
                (
                    Path(str(self.database_path) + ".lock"),
                    None,
                    "another SO MCP process already owns this ChatGPT queue database",
                ),
                (
                    ".chatgpt-direct-client.lock",
                    runtime_dir_fd,
                    "another SO MCP process already owns this ChatGPT runtime directory",
                ),
            )
            for lock_path, directory_fd, conflict_detail in lock_specs:
                fd = None
                try:
                    flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
                    if directory_fd is None:
                        fd = os.open(lock_path, flags, 0o600)
                    else:
                        fd = os.open(lock_path, flags, 0o600, dir_fd=directory_fd)
                    info = os.fstat(fd)
                    if (
                        not stat.S_ISREG(info.st_mode)
                        or info.st_uid != os.geteuid()
                        or info.st_nlink != 1
                    ):
                        raise SessionOpsError(
                            "DEPENDENCY_UNAVAILABLE",
                            "direct ChatGPT process lock must be a singly-linked regular file owned by the service user",
                        )
                    os.fchmod(fd, 0o600)
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError as exc:
                        raise SessionOpsError("SERVICE_UNAVAILABLE", conflict_detail) from exc
                    lock_file = os.fdopen(fd, "a+")
                    fd = None
                    lock_files.append(lock_file)
                finally:
                    if fd is not None:
                        os.close(fd)

            # Confirm the path still names the directory whose fd owns the lock.
            path_info = os.stat(self.runtime_dir, follow_symlinks=False)
            if (
                not stat.S_ISDIR(path_info.st_mode)
                or (path_info.st_dev, path_info.st_ino) != self._runtime_dir_identity
            ):
                raise SessionOpsError(
                    "DEPENDENCY_UNAVAILABLE",
                    "runtime directory changed while process locks were being acquired",
                )
            return tuple(lock_files)
        except BaseException as primary_error:
            try:
                _release_process_lock_files(lock_files)
            except BaseException as cleanup_error:
                # Preserve the acquisition failure as the primary exception,
                # while retaining a non-OSError cleanup failure as its cause.
                raise primary_error from cleanup_error
            raise
        finally:
            if runtime_dir_fd is not None:
                os.close(runtime_dir_fd)

    def _release_process_lock(self) -> None:
        lock_files = self._process_lock_files
        self._process_lock_files = ()
        _release_process_lock_files(lock_files, suppress_errors=False)

    def _connect(self):
        prepare_private_sqlite_path(self.database_path)
        conn = sqlite3.connect(
            str(self.database_path), timeout=10, factory=_ClosingSQLiteConnection
        )
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=10000")
            secure_sqlite_artifacts(self.database_path)
            return conn
        except BaseException:
            conn.close()
            raise

    def _notify_events_dispatcher(self) -> None:
        events_store = getattr(self, "events_store", None)
        if events_store is not None:
            try:
                events_store.notify_dispatcher()
            except Exception:
                _LOGGER.exception("dispatcher notification failed after committed Job transition")

    def _prepare_runtime(self):
        if not self.accounts_dir.is_dir() or not os.access(self.accounts_dir, os.R_OK | os.X_OK):
            raise SessionOpsError("DEPENDENCY_UNAVAILABLE", "SO-MCP process cannot enumerate the ChatGPT account vault")
        _require_secure_runtime_directory_support()
        self.runtime_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            runtime_dir_fd = os.open(
                self.runtime_dir,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NONBLOCK,
            )
        except OSError as exc:
            raise SessionOpsError("DEPENDENCY_UNAVAILABLE", "runtime directory must be a real directory") from exc
        try:
            runtime_info = os.fstat(runtime_dir_fd)
            if not stat.S_ISDIR(runtime_info.st_mode) or runtime_info.st_uid != os.geteuid():
                raise SessionOpsError(
                    "DEPENDENCY_UNAVAILABLE",
                    "runtime directory must be a directory owned by the service user",
                )
            expected_identity = getattr(self, "_runtime_dir_identity", None)
            if expected_identity and (runtime_info.st_dev, runtime_info.st_ino) != expected_identity:
                raise SessionOpsError(
                    "DEPENDENCY_UNAVAILABLE",
                    "runtime directory changed after process lock acquisition",
                )
            if runtime_info.st_mode & 0o077:
                # Tighten an existing legacy directory through its pinned FD;
                # do not chmod a path that could be swapped for a symlink.
                os.fchmod(runtime_dir_fd, 0o700)
                runtime_info = os.fstat(runtime_dir_fd)
            if runtime_info.st_mode & 0o077:
                raise SessionOpsError(
                    "DEPENDENCY_UNAVAILABLE",
                    "runtime directory must be private (mode 0700)",
                )
            runtime_identity = (runtime_info.st_dev, runtime_info.st_ino)
        finally:
            os.close(runtime_dir_fd)

        # Re-open and compare the root identity before creating any children.
        # Both logs and prompts are created relative to this pinned descriptor;
        # no unverified path-based mkdir/chmod is permitted here.
        try:
            runtime_dir_fd = os.open(
                self.runtime_dir,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NONBLOCK,
            )
        except (AttributeError, OSError) as exc:
            raise SessionOpsError(
                "DEPENDENCY_UNAVAILABLE",
                "runtime directory must support no-follow directory handles",
            ) from exc
        try:
            reopened_info = os.fstat(runtime_dir_fd)
            if (
                not stat.S_ISDIR(reopened_info.st_mode)
                or reopened_info.st_uid != os.geteuid()
                or reopened_info.st_mode & 0o077
                or (reopened_info.st_dev, reopened_info.st_ino) != runtime_identity
            ):
                raise SessionOpsError(
                    "DEPENDENCY_UNAVAILABLE",
                    "runtime directory changed or lost its private service identity while preparing child directories",
                )
            for child_name in ("logs", "prompts"):
                child_fd = _open_private_runtime_directory(runtime_dir_fd, child_name)
                os.close(child_fd)
        finally:
            os.close(runtime_dir_fd)
        if getattr(self, "execution_mode", "all") != "gateway":
            self._sync_runtime_accounts()

    def _sync_runtime_accounts(self):
        """Mirror newly added read-only vault credentials into writable runtime dirs."""
        _require_secure_runtime_directory_support()
        accounts_runtime = self.runtime_dir / "accounts"
        try:
            runtime_dir_fd = os.open(
                self.runtime_dir,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
            )
        except (AttributeError, OSError) as exc:
            raise SessionOpsError(
                "DEPENDENCY_UNAVAILABLE",
                "runtime directory must support no-follow directory handles",
            ) from exc
        try:
            runtime_info = os.fstat(runtime_dir_fd)
            expected_identity = getattr(self, "_runtime_dir_identity", None)
            if (
                not stat.S_ISDIR(runtime_info.st_mode)
                or runtime_info.st_uid != os.geteuid()
                or runtime_info.st_mode & 0o077
                or (expected_identity and (runtime_info.st_dev, runtime_info.st_ino) != expected_identity)
            ):
                raise SessionOpsError(
                    "DEPENDENCY_UNAVAILABLE",
                    "runtime directory must remain the verified private service directory",
                )
            accounts_runtime_fd = _open_private_runtime_directory(runtime_dir_fd, "accounts")
        finally:
            os.close(runtime_dir_fd)
        try:
            entries = list(self.accounts_dir.iterdir())
        except FileNotFoundError:
            entries = []
        except OSError as exc:
            os.close(accounts_runtime_fd)
            raise SessionOpsError("DEPENDENCY_UNAVAILABLE", "cannot enumerate the ChatGPT account vault") from exc
        sources = [
            (entry.name, entry) for entry in entries
            if re.fullmatch(r"acct[1-9][0-9]*", entry.name)
        ]
        # Backward compatibility: when no canonical accounts/acct1 directory
        # exists, accept the legacy credential pair at the vault root.
        if not (self.accounts_dir / "acct1").is_dir():
            legacy_root = self.accounts_dir.parent
            if (legacy_root / "cookies.json").is_file() and (legacy_root / "access_token.txt").is_file():
                sources.append(("acct1", legacy_root))
        sources.sort(key=lambda item: int(item[0][4:]))
        try:
            for account_name, source in sources:
                if source.is_symlink() or not source.is_dir():
                    continue
                target = accounts_runtime / account_name
                target_fd = _open_private_runtime_directory(accounts_runtime_fd, account_name)
                try:
                    for filename in ("cookies.json", "access_token.txt"):
                        link, credential = target / filename, source / filename
                        if credential.is_symlink():
                            raise SessionOpsError("DEPENDENCY_UNAVAILABLE", "account vault credentials must not be symlinks")
                        if not credential.is_file() or not os.access(credential, os.R_OK):
                            continue
                        if link.is_symlink():
                            try:
                                current_target = link.resolve(strict=True)
                            except FileNotFoundError:
                                link.unlink()
                                link.symlink_to(credential)
                            else:
                                if current_target != credential.resolve(strict=True):
                                    raise SessionOpsError("DEPENDENCY_UNAVAILABLE", "runtime credential link target mismatch")
                        elif link.exists():
                            if not link.is_file():
                                raise SessionOpsError("DEPENDENCY_UNAVAILABLE", "runtime credential path is not a regular file")
                        else:
                            link.symlink_to(credential)
                    for dirname in ("replies", "conv-api", "timeouts"):
                        child_fd = _open_private_runtime_directory(target_fd, dirname)
                        os.close(child_fd)
                finally:
                    os.close(target_fd)
        finally:
            os.close(accounts_runtime_fd)

    def _initialize_database(self, legacy_database_path):
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        with self._db_lock, self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            secure_sqlite_artifacts(self.database_path)
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS chatgpt_session_owners (
                    conversation_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    principal_id TEXT NOT NULL,
                    account TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_chatgpt_owners_principal
                    ON chatgpt_session_owners(tenant_id, principal_id, created_at DESC);
                CREATE TABLE IF NOT EXISTS chatgpt_account_health (
                    account TEXT PRIMARY KEY,
                    state TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS chatgpt_account_cooldowns (
                    account TEXT PRIMARY KEY,
                    cooldown_until TEXT,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS chatgpt_conversation_snapshots (
                    conversation_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    principal_id TEXT NOT NULL,
                    account TEXT NOT NULL,
                    schema_version INTEGER NOT NULL DEFAULT 1,
                    snapshot_epoch INTEGER NOT NULL DEFAULT 1,
                    snapshot_seq INTEGER NOT NULL DEFAULT 1,
                    messages_json TEXT NOT NULL,
                    complete INTEGER NOT NULL DEFAULT 0,
                    source TEXT NOT NULL,
                    source_job_id TEXT,
                    captured_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS chatgpt_snapshot_refresh_requests (
                    conversation_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    principal_id TEXT NOT NULL,
                    account TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('pending','running','succeeded','failed')),
                    request_gen INTEGER NOT NULL DEFAULT 1,
                    completed_gen INTEGER NOT NULL DEFAULT 0,
                    failed_gen INTEGER NOT NULL DEFAULT 0,
                    claim_token TEXT,
                    lease_expires_at TEXT,
                    rerun_requested INTEGER NOT NULL DEFAULT 0,
                    error_code TEXT,
                    error_detail TEXT,
                    retryable INTEGER NOT NULL DEFAULT 0,
                    requested_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT
                );
                CREATE TABLE IF NOT EXISTS chatgpt_worker_heartbeat (
                    worker_role TEXT PRIMARY KEY,
                    pid INTEGER NOT NULL,
                    loop_seq INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS chatgpt_jobs (
                    job_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    principal_id TEXT NOT NULL,
                    operation TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('queued','running','succeeded','failed')),
                    conversation_id TEXT,
                    requested_account TEXT,
                    resolved_account TEXT,
                    prompt_path TEXT,
                    created_at TEXT NOT NULL,
                    started_at TEXT,
                    completed_at TEXT,
                    result_json TEXT,
                    error_json TEXT,
                    outcome_unknown INTEGER NOT NULL DEFAULT 0,
                    terminal_version INTEGER NOT NULL DEFAULT 0 CHECK(terminal_version >= 0),
                    arguments_json TEXT NOT NULL DEFAULT '{}',
                    UNIQUE(tenant_id, principal_id, operation, idempotency_key)
                );
                CREATE TABLE IF NOT EXISTS chatgpt_session_send_attempts (
                    job_id TEXT PRIMARY KEY NOT NULL REFERENCES chatgpt_jobs(job_id) ON DELETE RESTRICT,
                    attempt_id TEXT NOT NULL UNIQUE,
                    idempotency_key TEXT NOT NULL,
                    state TEXT NOT NULL CHECK(state IN (
                        'PREPARED','DISPATCH_ARMED','SUBMITTED','FINALIZED',
                        'OUTCOME_UNKNOWN','NOT_SUBMITTED','RECONCILIATION_BLOCKED'
                    )),
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TRIGGER IF NOT EXISTS trg_session_send_attempt_identity_immutable
                BEFORE UPDATE ON chatgpt_session_send_attempts
                WHEN OLD.job_id != NEW.job_id OR OLD.attempt_id != NEW.attempt_id
                  OR OLD.idempotency_key != NEW.idempotency_key OR OLD.created_at != NEW.created_at
                BEGIN SELECT RAISE(ABORT, 'session.send attempt identity is immutable'); END;
                CREATE TRIGGER IF NOT EXISTS trg_session_send_attempt_state_transition
                BEFORE UPDATE OF state ON chatgpt_session_send_attempts
                WHEN NOT (
                    OLD.state=NEW.state OR
                    (OLD.state='PREPARED' AND NEW.state IN ('DISPATCH_ARMED','NOT_SUBMITTED')) OR
                    (OLD.state='DISPATCH_ARMED' AND NEW.state IN ('SUBMITTED','FINALIZED','OUTCOME_UNKNOWN','NOT_SUBMITTED')) OR
                    (OLD.state='SUBMITTED' AND NEW.state IN ('FINALIZED','OUTCOME_UNKNOWN')) OR
                    (OLD.state='NOT_SUBMITTED' AND NEW.state='PREPARED') OR
                    (OLD.state='OUTCOME_UNKNOWN' AND NEW.state='RECONCILIATION_BLOCKED') OR
                    (OLD.state='RECONCILIATION_BLOCKED' AND NEW.state='RECONCILIATION_BLOCKED')
                )
                BEGIN SELECT RAISE(ABORT, 'invalid session.send attempt state transition'); END;
                CREATE TABLE IF NOT EXISTS chatgpt_session_create_receipts (
                    job_id TEXT PRIMARY KEY NOT NULL REFERENCES chatgpt_jobs(job_id) ON DELETE RESTRICT,
                    tenant_id TEXT NOT NULL,
                    principal_id TEXT NOT NULL,
                    requested_account TEXT NOT NULL,
                    account TEXT,
                    state TEXT NOT NULL CHECK(state IN (
                        'PREPARED','POST_STARTED','SUBMITTED','FINALIZED','OUTCOME_UNKNOWN','NOT_SUBMITTED'
                    )),
                    user_message_id TEXT,
                    submitted_at TEXT,
                    http_status INTEGER,
                    conversation_id TEXT,
                    archive_path TEXT,
                    archive_sha256 TEXT,
                    archive_size INTEGER,
                    created_at TEXT NOT NULL,
                    CHECK (state != 'FINALIZED' OR
                           (conversation_id IS NOT NULL AND archive_path IS NOT NULL
                            AND archive_sha256 IS NOT NULL AND archive_size IS NOT NULL
                            AND archive_size > 0))
                );
                CREATE INDEX IF NOT EXISTS idx_chatgpt_session_create_recovery
                    ON chatgpt_session_create_receipts(state, created_at);
                CREATE TRIGGER IF NOT EXISTS trg_session_create_receipt_no_delete
                BEFORE DELETE ON chatgpt_session_create_receipts
                BEGIN SELECT RAISE(ABORT, 'session.create receipt cannot be deleted'); END;
                CREATE TRIGGER IF NOT EXISTS trg_session_create_receipt_immutable
                BEFORE UPDATE ON chatgpt_session_create_receipts
                WHEN OLD.tenant_id IS NOT NEW.tenant_id
                  OR OLD.principal_id IS NOT NEW.principal_id
                  OR OLD.requested_account IS NOT NEW.requested_account
                  OR OLD.created_at IS NOT NEW.created_at
                  OR (OLD.account IS NOT NULL AND OLD.account IS NOT NEW.account)
                  OR (OLD.user_message_id IS NOT NULL AND OLD.user_message_id IS NOT NEW.user_message_id)
                  OR (OLD.submitted_at IS NOT NULL AND OLD.submitted_at IS NOT NEW.submitted_at)
                  OR (OLD.http_status IS NOT NULL AND OLD.http_status IS NOT NEW.http_status)
                  OR (OLD.conversation_id IS NOT NULL AND OLD.conversation_id IS NOT NEW.conversation_id)
                  OR (OLD.archive_path IS NOT NULL AND OLD.archive_path IS NOT NEW.archive_path)
                  OR (OLD.archive_sha256 IS NOT NULL AND OLD.archive_sha256 IS NOT NEW.archive_sha256)
                  OR (OLD.archive_size IS NOT NULL AND OLD.archive_size IS NOT NEW.archive_size)
                BEGIN SELECT RAISE(ABORT, 'session.create receipt identity/checkpoint is immutable'); END;
                CREATE TRIGGER IF NOT EXISTS trg_session_create_receipt_state_transition
                BEFORE UPDATE OF state ON chatgpt_session_create_receipts
                WHEN NOT (
                    OLD.state=NEW.state
                    OR (OLD.state='PREPARED' AND NEW.state IN ('POST_STARTED','NOT_SUBMITTED'))
                    OR (OLD.state='POST_STARTED' AND NEW.state IN ('SUBMITTED','OUTCOME_UNKNOWN'))
                    OR (OLD.state='SUBMITTED' AND NEW.state IN ('FINALIZED','OUTCOME_UNKNOWN'))
                    OR (OLD.state='OUTCOME_UNKNOWN' AND NEW.state='FINALIZED')
                )
                BEGIN SELECT RAISE(ABORT, 'invalid session.create receipt state transition'); END;
                CREATE INDEX IF NOT EXISTS idx_chatgpt_jobs_owner
                    ON chatgpt_jobs(tenant_id, principal_id, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_chatgpt_jobs_owner_created
                    ON chatgpt_jobs(
                        tenant_id, principal_id, created_at DESC, job_id DESC
                    );
                CREATE TABLE IF NOT EXISTS chatgpt_work_item_attempts (
                    attempt_id TEXT PRIMARY KEY NOT NULL
                        CHECK(length(attempt_id)=40 AND substr(attempt_id,1,4)='att_'),
                    job_id TEXT NOT NULL UNIQUE REFERENCES chatgpt_jobs(job_id) ON DELETE RESTRICT,
                    work_item_id TEXT NOT NULL REFERENCES work_items(work_item_id) ON DELETE RESTRICT,
                    tenant_id TEXT NOT NULL,
                    principal_id TEXT NOT NULL,
                    account TEXT NOT NULL,
                    work_item_created_at TEXT NOT NULL,
                    operation TEXT NOT NULL CHECK(operation = 'work_item.submit.v1'),
                    request_digest TEXT NOT NULL CHECK(length(request_digest) = 64),
                    conversation_id TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL CHECK(length(idempotency_key)=36),
                    created_at TEXT NOT NULL,
                    UNIQUE(tenant_id, principal_id, operation, idempotency_key),
                    FOREIGN KEY(work_item_id) REFERENCES work_item_owners(work_item_id) ON DELETE RESTRICT
                );
                CREATE TRIGGER IF NOT EXISTS trg_work_item_attempt_immutable
                BEFORE UPDATE ON chatgpt_work_item_attempts
                BEGIN SELECT RAISE(ABORT, 'WorkItem Attempt intent is immutable'); END;
                CREATE TRIGGER IF NOT EXISTS trg_work_item_attempt_no_delete
                BEFORE DELETE ON chatgpt_work_item_attempts
                BEGIN SELECT RAISE(ABORT, 'WorkItem Attempt intent cannot be deleted'); END;
                CREATE TABLE IF NOT EXISTS chatgpt_work_item_submit_receipts (
                    attempt_id TEXT PRIMARY KEY NOT NULL
                        REFERENCES chatgpt_work_item_attempts(attempt_id) ON DELETE RESTRICT,
                    job_id TEXT NOT NULL UNIQUE
                        REFERENCES chatgpt_jobs(job_id) ON DELETE RESTRICT,
                    work_item_id TEXT NOT NULL,
                    tenant_id TEXT NOT NULL,
                    principal_id TEXT NOT NULL,
                    account TEXT NOT NULL,
                    conversation_id TEXT NOT NULL,
                    session_link_id TEXT NOT NULL REFERENCES session_links(link_id) ON DELETE RESTRICT,
                    user_message_id TEXT,
                    submitted_at TEXT,
                    http_status INTEGER,
                    state TEXT NOT NULL CHECK(state IN (
                        'PREPARED','POST_STARTED','EVIDENCE_DURABLE',
                        'FINALIZED','OUTCOME_UNKNOWN','NOT_SUBMITTED','REJECTED'
                    )),
                    evidence_json TEXT,
                    evidence_sha256 TEXT,
                    archive_path TEXT,
                    archive_sha256 TEXT,
                    archive_size INTEGER,
                    created_at TEXT NOT NULL,
                    post_started_at TEXT,
                    evidence_durable_at TEXT,
                    finalized_at TEXT,
                    CHECK (
                        state NOT IN ('EVIDENCE_DURABLE','FINALIZED') OR
                        (evidence_json IS NOT NULL AND evidence_sha256 IS NOT NULL
                         AND archive_path IS NOT NULL AND archive_sha256 IS NOT NULL
                         AND archive_size IS NOT NULL AND archive_size > 0)
                    ),
                    CHECK (state NOT IN ('POST_STARTED','EVIDENCE_DURABLE','FINALIZED','OUTCOME_UNKNOWN')
                           OR post_started_at IS NOT NULL)
                );
                CREATE INDEX IF NOT EXISTS idx_work_item_submit_receipts_recovery
                    ON chatgpt_work_item_submit_receipts(state, created_at);
                CREATE TRIGGER IF NOT EXISTS trg_work_item_submit_receipt_identity_immutable
                BEFORE UPDATE ON chatgpt_work_item_submit_receipts
                WHEN OLD.attempt_id != NEW.attempt_id
                  OR OLD.job_id != NEW.job_id
                  OR OLD.work_item_id != NEW.work_item_id
                  OR OLD.tenant_id != NEW.tenant_id
                  OR OLD.principal_id != NEW.principal_id
                  OR OLD.account != NEW.account
                  OR OLD.conversation_id != NEW.conversation_id
                  OR OLD.created_at != NEW.created_at
                BEGIN SELECT RAISE(ABORT, 'WorkItem submit receipt identity is immutable'); END;
                CREATE TRIGGER IF NOT EXISTS trg_work_item_submit_receipt_state_transition
                BEFORE UPDATE OF state ON chatgpt_work_item_submit_receipts
                WHEN NOT (
                    OLD.state = NEW.state OR
                    (OLD.state='PREPARED' AND NEW.state IN ('POST_STARTED','NOT_SUBMITTED')) OR
                    (OLD.state='POST_STARTED' AND NEW.state IN ('EVIDENCE_DURABLE','OUTCOME_UNKNOWN')) OR
                    (OLD.state='EVIDENCE_DURABLE' AND NEW.state IN ('FINALIZED','REJECTED'))
                )
                BEGIN SELECT RAISE(ABORT, 'invalid WorkItem submit receipt state transition'); END;
                CREATE TRIGGER IF NOT EXISTS trg_work_item_submit_receipt_evidence_immutable
                BEFORE UPDATE ON chatgpt_work_item_submit_receipts
                WHEN OLD.state IN ('EVIDENCE_DURABLE','FINALIZED','REJECTED')
                  AND (OLD.evidence_json IS NOT NEW.evidence_json
                    OR OLD.evidence_sha256 IS NOT NEW.evidence_sha256
                    OR OLD.archive_path IS NOT NEW.archive_path
                    OR OLD.archive_sha256 IS NOT NEW.archive_sha256
                    OR OLD.archive_size IS NOT NEW.archive_size)
                BEGIN SELECT RAISE(ABORT, 'WorkItem submit evidence is immutable'); END;
                CREATE TRIGGER IF NOT EXISTS trg_work_item_submit_receipt_no_delete
                BEFORE DELETE ON chatgpt_work_item_submit_receipts
                BEGIN SELECT RAISE(ABORT, 'WorkItem submit receipt cannot be deleted'); END;
                CREATE TABLE IF NOT EXISTS chatgpt_migrations (
                    name TEXT PRIMARY KEY,
                    source_path TEXT NOT NULL,
                    completed_at TEXT NOT NULL,
                    owners_migrated INTEGER NOT NULL,
                    health_migrated INTEGER NOT NULL
                );
            """)
            # Schema setup is required in every role. Gateway must not run
            # versioned migrations or mutate existing job/receipt state.
            ensure_reconciliation_schema(conn)
            if getattr(self, "execution_mode", "all") == "gateway":
                return

            # Versioned append-only session.create Attempt migration.
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1):
                raise RuntimeError(f"unsupported database schema version: {version}")
            if version == 0:
                conn.execute("BEGIN IMMEDIATE")
                version = conn.execute("PRAGMA user_version").fetchone()[0]
                if version == 0:
                    conn.execute("CREATE TABLE chatgpt_session_create_attempts (attempt_id TEXT PRIMARY KEY NOT NULL, job_id TEXT NOT NULL REFERENCES chatgpt_jobs(job_id) ON DELETE RESTRICT, created_at TEXT NOT NULL, UNIQUE(job_id,attempt_id))")
                    conn.execute("ALTER TABLE chatgpt_jobs ADD COLUMN active_attempt_id TEXT REFERENCES chatgpt_session_create_attempts(attempt_id)")
                    conn.execute("CREATE UNIQUE INDEX uq_chatgpt_jobs_active_attempt ON chatgpt_jobs(active_attempt_id) WHERE active_attempt_id IS NOT NULL")
                    conn.execute("CREATE TRIGGER trg_session_create_active_attempt_same_job BEFORE UPDATE OF active_attempt_id ON chatgpt_jobs WHEN NEW.active_attempt_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM chatgpt_session_create_attempts a WHERE a.attempt_id=NEW.active_attempt_id AND a.job_id=NEW.job_id) BEGIN SELECT RAISE(ABORT,'active Attempt belongs to another Job'); END")
                    conn.execute("DROP TRIGGER IF EXISTS trg_session_create_receipt_no_delete")
                    conn.execute("DROP TRIGGER IF EXISTS trg_session_create_receipt_immutable")
                    conn.execute("DROP TRIGGER IF EXISTS trg_session_create_receipt_state_transition")
                    conn.execute("DROP INDEX IF EXISTS idx_chatgpt_session_create_recovery")
                    conn.execute("ALTER TABLE chatgpt_session_create_receipts RENAME TO chatgpt_session_create_receipts_v0")
                    conn.execute("CREATE TABLE chatgpt_session_create_receipts (attempt_id TEXT PRIMARY KEY NOT NULL, job_id TEXT NOT NULL, tenant_id TEXT NOT NULL, principal_id TEXT NOT NULL, requested_account TEXT NOT NULL, account TEXT, state TEXT NOT NULL CHECK(state IN ('PREPARED','POST_STARTED','SUBMITTED','FINALIZED','OUTCOME_UNKNOWN','NOT_SUBMITTED')), user_message_id TEXT, submitted_at TEXT, http_status INTEGER, conversation_id TEXT, archive_path TEXT, archive_sha256 TEXT, archive_size INTEGER, created_at TEXT NOT NULL, CHECK(state!='FINALIZED' OR (conversation_id IS NOT NULL AND archive_path IS NOT NULL AND archive_sha256 IS NOT NULL AND archive_size IS NOT NULL AND archive_size>0)), FOREIGN KEY(job_id,attempt_id) REFERENCES chatgpt_session_create_attempts(job_id,attempt_id) ON DELETE RESTRICT)")
                    conn.execute("CREATE TRIGGER trg_session_create_attempt_immutable BEFORE UPDATE ON chatgpt_session_create_attempts BEGIN SELECT RAISE(ABORT,'session.create Attempt is immutable'); END")
                    conn.execute("CREATE TRIGGER trg_session_create_attempt_no_delete BEFORE DELETE ON chatgpt_session_create_attempts BEGIN SELECT RAISE(ABORT,'session.create Attempt cannot be deleted'); END")
                    conn.execute("CREATE TRIGGER trg_session_create_attempt_same_job BEFORE INSERT ON chatgpt_session_create_receipts WHEN NOT EXISTS (SELECT 1 FROM chatgpt_session_create_attempts a WHERE a.job_id=NEW.job_id AND a.attempt_id=NEW.attempt_id) BEGIN SELECT RAISE(ABORT,'receipt Attempt belongs to another Job'); END")
                    conn.execute("CREATE TRIGGER trg_session_create_receipt_no_delete BEFORE DELETE ON chatgpt_session_create_receipts BEGIN SELECT RAISE(ABORT,'session.create receipt cannot be deleted'); END")
                    conn.execute("CREATE TRIGGER trg_session_create_receipt_immutable BEFORE UPDATE ON chatgpt_session_create_receipts WHEN OLD.attempt_id IS NOT NEW.attempt_id OR OLD.job_id IS NOT NEW.job_id OR OLD.tenant_id IS NOT NEW.tenant_id OR OLD.principal_id IS NOT NEW.principal_id OR OLD.requested_account IS NOT NEW.requested_account OR OLD.created_at IS NOT NEW.created_at OR (OLD.account IS NOT NULL AND OLD.account IS NOT NEW.account) OR (OLD.user_message_id IS NOT NULL AND OLD.user_message_id IS NOT NEW.user_message_id) OR (OLD.submitted_at IS NOT NULL AND OLD.submitted_at IS NOT NEW.submitted_at) OR (OLD.http_status IS NOT NULL AND OLD.http_status IS NOT NEW.http_status) OR (OLD.conversation_id IS NOT NULL AND OLD.conversation_id IS NOT NEW.conversation_id) OR (OLD.archive_path IS NOT NULL AND OLD.archive_path IS NOT NEW.archive_path) OR (OLD.archive_sha256 IS NOT NULL AND OLD.archive_sha256 IS NOT NEW.archive_sha256) OR (OLD.archive_size IS NOT NULL AND OLD.archive_size IS NOT NEW.archive_size) BEGIN SELECT RAISE(ABORT,'session.create receipt identity/checkpoint is immutable'); END")
                    conn.execute("CREATE TRIGGER trg_session_create_receipt_state_transition BEFORE UPDATE OF state ON chatgpt_session_create_receipts WHEN NOT (OLD.state=NEW.state OR (OLD.state='PREPARED' AND NEW.state IN ('POST_STARTED','NOT_SUBMITTED')) OR (OLD.state='POST_STARTED' AND NEW.state IN ('SUBMITTED','OUTCOME_UNKNOWN')) OR (OLD.state='SUBMITTED' AND NEW.state IN ('FINALIZED','OUTCOME_UNKNOWN')) OR (OLD.state='OUTCOME_UNKNOWN' AND NEW.state='FINALIZED')) BEGIN SELECT RAISE(ABORT,'invalid session.create receipt state transition'); END")
                    old_rows = conn.execute("SELECT * FROM chatgpt_session_create_receipts_v0 ORDER BY created_at,job_id").fetchall()
                    for old in old_rows:
                        aid = "sca_" + uuid.uuid4().hex
                        conn.execute("INSERT INTO chatgpt_session_create_attempts VALUES(?,?,?)", (aid, old["job_id"], old["created_at"]))
                        conn.execute("INSERT INTO chatgpt_session_create_receipts VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (aid, old["job_id"], old["tenant_id"], old["principal_id"], old["requested_account"], old["account"], old["state"], old["user_message_id"], old["submitted_at"], old["http_status"], old["conversation_id"], old["archive_path"], old["archive_sha256"], old["archive_size"], old["created_at"]))
                        conn.execute("UPDATE chatgpt_jobs SET active_attempt_id=? WHERE job_id=?", (aid, old["job_id"]))
                    conn.execute("DROP TABLE chatgpt_session_create_receipts_v0")
                    conn.execute("CREATE INDEX idx_chatgpt_session_create_recovery ON chatgpt_session_create_receipts(state,created_at)")
                    conn.execute("PRAGMA user_version=1")
                    violations = conn.execute("PRAGMA foreign_key_check").fetchall()
                    if violations:
                        raise RuntimeError(f"session.create migration foreign-key violations: {violations!r}")
                conn.execute("COMMIT")
            # CREATE TRIGGER IF NOT EXISTS leaves an older definition in place.
            # Reinstall the legacy-column-safe transition guard here; the
            # accepted-checkpoint extension is installed after its additive
            # columns have been migrated below.
            conn.execute("DROP TRIGGER IF EXISTS trg_work_item_submit_receipt_state_transition")
            conn.execute(
                "CREATE TRIGGER trg_work_item_submit_receipt_state_transition "
                "BEFORE UPDATE OF state ON chatgpt_work_item_submit_receipts "
                "WHEN NOT ("
                "OLD.state = NEW.state OR "
                "(OLD.state='PREPARED' AND NEW.state IN ('POST_STARTED','NOT_SUBMITTED')) OR "
                "(OLD.state='POST_STARTED' AND NEW.state IN ('EVIDENCE_DURABLE','OUTCOME_UNKNOWN')) OR "
                "(OLD.state='EVIDENCE_DURABLE' AND NEW.state IN ('FINALIZED','REJECTED'))"
                ") "
                "BEGIN SELECT RAISE(ABORT, 'invalid WorkItem submit receipt state transition'); END"
            )
            conn.executemany(
                "INSERT OR IGNORE INTO chatgpt_account_health(account,state,reason,updated_at) VALUES(?,?,?,?)",
                [(account, state, reason, _now()) for account, state, reason in _DEFAULT_ACCOUNT_HEALTH],
            )
            # Additive Job terminal-event migration. SAVEPOINT is used because
            # this initializer may already own an outer migration transaction;
            # it still gives this schema change an explicit rollback boundary.
            conn.execute("SAVEPOINT job_terminal_event_schema")
            try:
                job_columns = {row["name"] for row in conn.execute("PRAGMA table_info(chatgpt_jobs)")}
                if "terminal_version" not in job_columns:
                    conn.execute(
                        "ALTER TABLE chatgpt_jobs ADD COLUMN terminal_version INTEGER NOT NULL DEFAULT 0 "
                        "CHECK(terminal_version >= 0)"
                    )
                events_store = getattr(self, "events_store", None)
                if events_store is not None:
                    events_store.install_job_terminal_event_triggers_in_transaction(conn)
                conn.execute("RELEASE SAVEPOINT job_terminal_event_schema")
            except BaseException:
                conn.execute("ROLLBACK TO SAVEPOINT job_terminal_event_schema")
                conn.execute("RELEASE SAVEPOINT job_terminal_event_schema")
                raise
            job_columns = {row["name"] for row in conn.execute("PRAGMA table_info(chatgpt_jobs)")}
            if "payload_hash" not in job_columns:
                conn.execute("ALTER TABLE chatgpt_jobs ADD COLUMN payload_hash TEXT")
            if "phase" not in job_columns:
                conn.execute("ALTER TABLE chatgpt_jobs ADD COLUMN phase TEXT")
            if "harvest_after" not in job_columns:
                conn.execute("ALTER TABLE chatgpt_jobs ADD COLUMN harvest_after TEXT")
            if "harvest_attempts" not in job_columns:
                conn.execute("ALTER TABLE chatgpt_jobs ADD COLUMN harvest_attempts INTEGER NOT NULL DEFAULT 0")
            if "submitted_at" not in job_columns:
                conn.execute("ALTER TABLE chatgpt_jobs ADD COLUMN submitted_at TEXT")
            if "base_asst_count" not in job_columns:
                conn.execute("ALTER TABLE chatgpt_jobs ADD COLUMN base_asst_count INTEGER")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_chatgpt_jobs_harvest_due "
                "ON chatgpt_jobs(status, phase, harvest_after, created_at) "
                "WHERE status='running' AND phase='harvesting'"
            )
            if "arguments_json" not in job_columns:
                conn.execute(
                    "ALTER TABLE chatgpt_jobs "
                    "ADD COLUMN arguments_json TEXT NOT NULL DEFAULT '{}'"
                )
            refresh_columns = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(chatgpt_snapshot_refresh_requests)")
            }
            if "completed_gen" not in refresh_columns:
                conn.execute(
                    "ALTER TABLE chatgpt_snapshot_refresh_requests ADD COLUMN completed_gen INTEGER NOT NULL DEFAULT 0"
                )
            if "failed_gen" not in refresh_columns:
                conn.execute(
                    "ALTER TABLE chatgpt_snapshot_refresh_requests ADD COLUMN failed_gen INTEGER NOT NULL DEFAULT 0"
                )
            conn.execute("""CREATE TABLE IF NOT EXISTS chatgpt_memory_harvests (
                job_id TEXT PRIMARY KEY REFERENCES chatgpt_jobs(job_id) ON DELETE RESTRICT,
                work_item_id TEXT NOT NULL, session_id TEXT NOT NULL,
                idempotency_key TEXT NOT NULL UNIQUE, payload_digest TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('PERSISTED','FAILED','OUTCOME_UNKNOWN')),
                memory_id TEXT, request_id TEXT NOT NULL, updated_at TEXT NOT NULL
            )""")
            attempt_columns = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(chatgpt_work_item_attempts)")
            }
            if "account" not in attempt_columns:
                # Old intents cannot prove the originally resolved account.
                # Leave them invalid rather than inferring from mutable rows.
                conn.execute(
                    "ALTER TABLE chatgpt_work_item_attempts "
                    "ADD COLUMN account TEXT NOT NULL DEFAULT ''"
                )
            receipt_columns = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(chatgpt_work_item_submit_receipts)")
            }
            if "session_link_id" not in receipt_columns:
                conn.execute(
                    "ALTER TABLE chatgpt_work_item_submit_receipts "
                    "ADD COLUMN session_link_id TEXT REFERENCES session_links(link_id) ON DELETE RESTRICT"
                )
                # Backfill only when exactly one historical link identifies
                # the original admission target. Ambiguous history stays NULL
                # and fails closed instead of guessing.
                conn.execute(
                    "UPDATE chatgpt_work_item_submit_receipts AS r SET session_link_id=("
                    "SELECT s.link_id FROM session_links s WHERE s.session_id=r.conversation_id "
                    "AND s.work_item_id=r.work_item_id ORDER BY s.linked_at DESC LIMIT 1) "
                    "WHERE (SELECT COUNT(*) FROM session_links s WHERE s.session_id=r.conversation_id "
                    "AND s.work_item_id=r.work_item_id)=1"
                )
            receipt_columns = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(chatgpt_work_item_submit_receipts)")
            }
            for column, declaration in (
                ("user_message_id", "TEXT"),
                ("submitted_at", "TEXT"),
                ("http_status", "INTEGER"),
            ):
                if column not in receipt_columns:
                    conn.execute(
                        "ALTER TABLE chatgpt_work_item_submit_receipts ADD COLUMN %s %s"
                        % (column, declaration)
                    )
            # The accepted-checkpoint transition can only be installed
            # after legacy databases have the three additive columns.
            conn.execute("DROP TRIGGER IF EXISTS trg_work_item_submit_receipt_state_transition")
            conn.execute(
                "CREATE TRIGGER trg_work_item_submit_receipt_state_transition "
                "BEFORE UPDATE OF state ON chatgpt_work_item_submit_receipts "
                "WHEN NOT ("
                "OLD.state = NEW.state OR "
                "(OLD.state='PREPARED' AND NEW.state IN ('POST_STARTED','NOT_SUBMITTED')) OR "
                "(OLD.state='POST_STARTED' AND NEW.state IN ('EVIDENCE_DURABLE','OUTCOME_UNKNOWN')) OR "
                "(OLD.state='OUTCOME_UNKNOWN' AND NEW.state='EVIDENCE_DURABLE' "
                "AND OLD.submitted_at IS NOT NULL AND OLD.http_status=200 AND OLD.user_message_id IS NOT NULL) OR "
                "(OLD.state='EVIDENCE_DURABLE' AND NEW.state IN ('FINALIZED','REJECTED'))"
                ") "
                "BEGIN SELECT RAISE(ABORT, 'invalid WorkItem submit receipt state transition'); END"
            )
            # Recreate after the additive migration so the trigger always
            # protects the session-link identity on old and new databases.
            conn.execute("DROP TRIGGER IF EXISTS trg_work_item_submit_receipt_identity_immutable")
            conn.execute(
                "CREATE TRIGGER trg_work_item_submit_receipt_identity_immutable "
                "BEFORE UPDATE ON chatgpt_work_item_submit_receipts "
                "WHEN OLD.attempt_id != NEW.attempt_id OR OLD.job_id != NEW.job_id "
                "OR OLD.work_item_id != NEW.work_item_id OR OLD.tenant_id != NEW.tenant_id "
                "OR OLD.principal_id != NEW.principal_id OR OLD.account != NEW.account "
                "OR OLD.conversation_id != NEW.conversation_id "
                "OR OLD.session_link_id IS NOT NEW.session_link_id OR OLD.created_at != NEW.created_at "
                "BEGIN SELECT RAISE(ABORT, 'WorkItem submit receipt identity is immutable'); END"
            )
            conn.execute("DROP TRIGGER IF EXISTS trg_work_item_submit_receipt_submission_immutable")
            conn.execute(
                "CREATE TRIGGER trg_work_item_submit_receipt_submission_immutable "
                "BEFORE UPDATE ON chatgpt_work_item_submit_receipts "
                "WHEN (OLD.user_message_id IS NOT NULL AND OLD.user_message_id IS NOT NEW.user_message_id) "
                "OR (OLD.submitted_at IS NOT NULL AND OLD.submitted_at IS NOT NEW.submitted_at) "
                "OR (OLD.http_status IS NOT NULL AND OLD.http_status IS NOT NEW.http_status) "
                "BEGIN SELECT RAISE(ABORT, 'WorkItem submit acceptance checkpoint is immutable'); END"
            )
            # The durable POST marker divides safe pre-send recovery from an
            # ambiguous remote side effect. PREPARED has not crossed the POST
            # boundary and may be re-queued; POST_STARTED must never replay.
            # Legacy queued creates have not been claimed; seed their PREPARED
            # receipt. Running legacy creates are intentionally not upgraded to
            # PREPARED because their remote POST certainty cannot be reconstructed.
            missing_create_jobs = conn.execute(
                "SELECT job_id,tenant_id,principal_id,requested_account,created_at FROM chatgpt_jobs "
                "WHERE operation='session.create' AND status='queued' AND active_attempt_id IS NULL AND requested_account IS NOT NULL"
            ).fetchall()
            for missing in missing_create_jobs:
                aid = "sca_" + uuid.uuid4().hex
                conn.execute("INSERT INTO chatgpt_session_create_attempts(attempt_id,job_id,created_at) VALUES(?,?,?)",
                             (aid, missing["job_id"], missing["created_at"]))
                conn.execute("INSERT INTO chatgpt_session_create_receipts(attempt_id,job_id,tenant_id,principal_id,requested_account,state,created_at) VALUES(?,?,?,?,?,'PREPARED',?)",
                             (aid, missing["job_id"], missing["tenant_id"], missing["principal_id"], missing["requested_account"], missing["created_at"]))
                conn.execute("UPDATE chatgpt_jobs SET active_attempt_id=? WHERE job_id=?", (aid, missing["job_id"]))
            # A create that has not crossed the durable POST marker is safe to
            # replay. Once POST_STARTED exists, restart recovery must never POST.
            conn.execute(
                "UPDATE chatgpt_jobs SET status='queued',started_at=NULL,completed_at=NULL,"
                "outcome_unknown=0,error_json=NULL WHERE status='running' AND (phase IS NULL OR phase!='harvesting') AND operation='session.create' "
                "AND EXISTS (SELECT 1 FROM chatgpt_session_create_receipts r "
                "WHERE r.job_id=chatgpt_jobs.job_id AND r.attempt_id=chatgpt_jobs.active_attempt_id AND r.state='PREPARED')"
            )
            conn.execute(
                "UPDATE chatgpt_session_create_receipts SET state='OUTCOME_UNKNOWN' "
                "WHERE state='POST_STARTED' AND EXISTS (SELECT 1 FROM chatgpt_jobs j "
                "WHERE j.job_id=chatgpt_session_create_receipts.job_id AND j.active_attempt_id=chatgpt_session_create_receipts.attempt_id AND j.status='running')"
            )
            now = _now()
            conn.execute(
                "UPDATE chatgpt_jobs SET status='queued',started_at=NULL,completed_at=NULL,"
                "outcome_unknown=0,error_json=NULL WHERE status='running' AND (phase IS NULL OR phase!='harvesting') "
                "AND operation='work_item.submit.v1' AND EXISTS ("
                "SELECT 1 FROM chatgpt_work_item_submit_receipts r "
                "WHERE r.job_id=chatgpt_jobs.job_id AND r.state='PREPARED')"
            )
            conn.execute(
                "UPDATE chatgpt_jobs SET status='queued',started_at=NULL,completed_at=NULL,"
                "outcome_unknown=0,error_json=NULL WHERE status IN ('running','failed') "
                "AND operation='work_item.submit.v1' AND EXISTS ("
                "SELECT 1 FROM chatgpt_work_item_submit_receipts r "
                "WHERE r.job_id=chatgpt_jobs.job_id "
                "AND ((chatgpt_jobs.status='running' AND r.state='POST_STARTED') OR "
                "(chatgpt_jobs.status='failed' AND chatgpt_jobs.outcome_unknown=1 AND r.state='OUTCOME_UNKNOWN')) "
                "AND r.submitted_at IS NOT NULL AND r.http_status=200 AND r.user_message_id IS NOT NULL)"
            )
            conn.execute(
                "UPDATE chatgpt_jobs SET status='failed',completed_at=?,outcome_unknown=0,error_json=? "
                "WHERE status='running' AND (phase IS NULL OR phase!='harvesting') AND operation='work_item.submit.v1' AND EXISTS ("
                "SELECT 1 FROM chatgpt_work_item_submit_receipts r "
                "WHERE r.job_id=chatgpt_jobs.job_id AND r.state='EVIDENCE_DURABLE')",
                (now, json.dumps({"code": "FINALIZATION_PENDING", "retryable": True})),
            )
            conn.execute(
                "UPDATE chatgpt_jobs SET status='failed',completed_at=?,outcome_unknown=0,error_json=? "
                "WHERE status='running' AND (phase IS NULL OR phase!='harvesting') AND operation='work_item.submit.v1' AND EXISTS ("
                "SELECT 1 FROM chatgpt_work_item_submit_receipts r "
                "WHERE r.job_id=chatgpt_jobs.job_id AND r.state='NOT_SUBMITTED')",
                (now, json.dumps({"code": "NOT_SUBMITTED", "retryable": False})),
            )
            conn.execute(
                "UPDATE chatgpt_jobs SET status='failed',completed_at=?,outcome_unknown=1,error_json=? "
                "WHERE status='running' AND (phase IS NULL OR phase!='harvesting') AND (operation!='work_item.submit.v1' OR NOT EXISTS ("
                "SELECT 1 FROM chatgpt_work_item_submit_receipts r "
                "WHERE r.job_id=chatgpt_jobs.job_id AND r.state IN "
                "('PREPARED','EVIDENCE_DURABLE','NOT_SUBMITTED'))) ",
                (now, json.dumps({"code": "OUTCOME_UNKNOWN", "retryable": False})),
            )
            finalized_creates = conn.execute(
                "SELECT j.job_id,j.prompt_path,c.conversation_id,c.account FROM chatgpt_jobs j "
                "JOIN chatgpt_session_create_receipts c ON c.job_id=j.job_id AND c.attempt_id=j.active_attempt_id "
                "WHERE j.operation='session.create' AND j.status IN ('running','failed') "
                "AND c.state='FINALIZED' AND c.conversation_id IS NOT NULL"
            ).fetchall()
            for finalized in finalized_creates:
                conn.execute(
                    "UPDATE chatgpt_jobs SET status='succeeded',conversation_id=?,resolved_account=?,"
                    "result_json=?,completed_at=?,outcome_unknown=0,error_json=NULL "
                    "WHERE job_id=? AND status IN ('running','failed')",
                    (finalized["conversation_id"], finalized["account"], json.dumps({
                        "conversation_id": finalized["conversation_id"],
                        "account": finalized["account"], "reply_state": "captured",
                        "receipt_durable": True,
                    }), now, finalized["job_id"]),
                )
                if finalized["prompt_path"] and self._cleanup_prompt_file(finalized["prompt_path"]):
                    conn.execute(
                        "UPDATE chatgpt_jobs SET prompt_path=NULL WHERE job_id=? AND prompt_path=?",
                        (finalized["job_id"], finalized["prompt_path"]),
                    )
            conn.execute(
                "UPDATE chatgpt_jobs SET status='queued',started_at=NULL,completed_at=NULL,"
                "outcome_unknown=0,error_json=NULL WHERE status='failed' AND operation='session.create' "
                "AND outcome_unknown=1 AND EXISTS ("
                "SELECT 1 FROM chatgpt_session_create_receipts r WHERE r.job_id=chatgpt_jobs.job_id AND r.attempt_id=chatgpt_jobs.active_attempt_id "
                "AND r.state IN ('SUBMITTED','OUTCOME_UNKNOWN') AND r.submitted_at IS NOT NULL "
                "AND r.http_status=200 AND r.user_message_id IS NOT NULL) "
                "AND NOT EXISTS (SELECT 1 FROM chatgpt_job_reconciliations r "
                "WHERE r.job_id = chatgpt_jobs.job_id AND r.state = 'outcome_unknown')"
            )
            conn.execute(
                "UPDATE chatgpt_work_item_submit_receipts SET state='OUTCOME_UNKNOWN' "
                "WHERE state='POST_STARTED' AND EXISTS ("
                "SELECT 1 FROM chatgpt_jobs j WHERE j.job_id=chatgpt_work_item_submit_receipts.job_id "
                "AND j.status='failed' AND j.outcome_unknown=1)"
            )
            conn.execute(
                "UPDATE chatgpt_jobs SET harvest_after=? WHERE status='running' AND phase='harvesting'",
                (_now(),),
            )
            stale_rows = conn.execute(
                "SELECT job_id, prompt_path FROM chatgpt_jobs WHERE status IN ('succeeded','failed') AND prompt_path IS NOT NULL AND operation NOT IN ('work_item.submit.v1','session.create')"
            ).fetchall()
            if stale_rows:
                for stale in stale_rows:
                    sp = stale["prompt_path"]
                    if sp:
                        try:
                            Path(sp).unlink(missing_ok=True)
                        except OSError as exc:
                            logger.warning("prompt_cleanup_failed job_id=%s stage=startup_recovery exc=%s", stale["job_id"], type(exc).__name__)
                conn.execute("UPDATE chatgpt_jobs SET prompt_path=NULL WHERE status IN ('succeeded','failed') AND prompt_path IS NOT NULL AND operation NOT IN ('work_item.submit.v1','session.create')")

        if legacy_database_path:
            legacy = Path(legacy_database_path)
            if legacy.is_file():
                try:
                    src = sqlite3.connect(f"file:{legacy}?mode=ro", uri=True, timeout=3)
                    src.row_factory = sqlite3.Row
                    with self._db_lock, self._connect() as dst:
                        marker = dst.execute(
                            "SELECT 1 FROM chatgpt_migrations WHERE name='legacy_sender_gateway_v1'"
                        ).fetchone()
                        if not marker:
                            owner_rows = []
                            health_rows = []
                            if src.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_owners'").fetchone():
                                owner_rows = src.execute("SELECT conversation_id,tenant_id,principal_id,account,created_at FROM session_owners").fetchall()
                                dst.executemany("INSERT OR IGNORE INTO chatgpt_session_owners VALUES(?,?,?,?,?)", [tuple(row) for row in owner_rows])
                            if src.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='account_health'").fetchone():
                                health_rows = src.execute("SELECT account,state,reason,updated_at FROM account_health").fetchall()
                                dst.executemany("INSERT OR REPLACE INTO chatgpt_account_health VALUES(?,?,?,?)", [tuple(row) for row in health_rows])
                            dst.execute(
                                "INSERT INTO chatgpt_migrations VALUES(?,?,?,?,?)",
                                ("legacy_sender_gateway_v1", str(legacy), _now(), len(owner_rows), len(health_rows)),
                            )
                    src.close()
                except sqlite3.Error as exc:
                    raise SessionOpsError("DEPENDENCY_UNAVAILABLE", "legacy session metadata migration failed") from exc

    def _load_cli(self):
        sys.path.insert(0, str(self.repository_root))
        cli = importlib.import_module("scripts.chatgpt_send")
        cli.BASE = str(self.runtime_dir)
        # Credential discovery rejects symlinked credential files with
        # O_NOFOLLOW. Runtime account entries point into the canonical vault,
        # so AUTH_BASE must resolve the vault itself, not the runtime links.
        cli.AUTH_BASE = str(self.accounts_dir.parent)
        cli.ROTATION_FILE = str(self.runtime_dir / "account-rotation.json")
        cli.CONV_MAP_FILE = str(self.runtime_dir / "conv-accounts.json")
        cli.ANON_SESSIONS_FILE = str(self.runtime_dir / "anon-sessions.json")
        cli.PROXY_FILE = str(self.runtime_dir / "proxy.json")
        # Do not replace cli.ChatGPTAPI: scripts.chatgpt_send is imported by
        # other callers and tests in this process. Its native account-aware
        # constructor already resolves runtime_dir/accounts/acctN correctly.
        return cli

    def _read_emergency_quarantine(self):
        """Read and validate the private marker; return only unexpired deadlines."""
        path = self._emergency_quarantine_path
        try:
            info = path.lstat()
        except FileNotFoundError as exc:
            if os.path.lexists(path):
                raise SessionOpsError(
                    "DEPENDENCY_UNAVAILABLE",
                    "emergency account quarantine is a dangling link; refusing startup",
                ) from exc
            return {}
        except OSError as exc:
            raise SessionOpsError(
                "DEPENDENCY_UNAVAILABLE",
                "emergency account quarantine cannot be inspected; refusing startup",
            ) from exc
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o077
        ):
            raise SessionOpsError(
                "DEPENDENCY_UNAVAILABLE",
                "emergency account quarantine has unsafe type/owner/mode; refusing startup",
            )
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise SessionOpsError(
                "DEPENDENCY_UNAVAILABLE",
                "emergency account quarantine is unreadable; refusing startup",
            ) from exc
        if (
            not isinstance(raw, dict)
            or type(raw.get("version")) is not int
            or raw.get("version") != 1
            or not isinstance(raw.get("accounts"), dict)
        ):
            raise SessionOpsError(
                "DEPENDENCY_UNAVAILABLE",
                "emergency account quarantine has an invalid schema; refusing startup",
            )
        now = time.time()
        max_deadline = now + float(self._cli.COOLDOWN_429) + 5.0
        deadlines = {}
        for account, item in raw["accounts"].items():
            if not isinstance(account, str) or not re.fullmatch(r"acct[1-9][0-9]*", account) or not isinstance(item, dict):
                raise SessionOpsError(
                    "DEPENDENCY_UNAVAILABLE",
                    "emergency account quarantine has an invalid entry; refusing startup",
                )
            value = item.get("until")
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise SessionOpsError(
                    "DEPENDENCY_UNAVAILABLE",
                    "emergency account quarantine has a non-numeric deadline; refusing startup",
                )
            try:
                deadline = float(value)
            except OverflowError as exc:
                raise SessionOpsError(
                    "DEPENDENCY_UNAVAILABLE",
                    "emergency account quarantine has an out-of-range deadline; refusing startup",
                ) from exc
            if not math.isfinite(deadline) or deadline < 0 or deadline > max_deadline:
                raise SessionOpsError(
                    "DEPENDENCY_UNAVAILABLE",
                    "emergency account quarantine has an invalid deadline; refusing startup",
                )
            if "reason" in item and not isinstance(item["reason"], str):
                raise SessionOpsError(
                    "DEPENDENCY_UNAVAILABLE",
                    "emergency account quarantine has an invalid reason; refusing startup",
                )
            if deadline > now:
                deadlines[account] = deadline
        return deadlines

    def _refresh_emergency_quarantine(self):
        marker = str(self._emergency_quarantine_path)
        with self._cli._file_lock(marker):
            deadlines = self._read_emergency_quarantine()
        self._emergency_quarantine_deadlines = deadlines
        self._emergency_unavailable_accounts = set(deadlines)

    def _load_emergency_quarantine(self):
        """Load emergency state and refuse startup after an unpersistable quarantine."""
        if os.path.lexists(self._quarantine_fatal_path):
            raise SessionOpsError(
                "DEPENDENCY_UNAVAILABLE",
                "a prior account quarantine could not be persisted; operator recovery is required",
            )
        self._refresh_emergency_quarantine()

    def _persist_emergency_quarantine(self):
        marker = str(self._emergency_quarantine_path)
        with self._cli._file_lock(marker):
            merged = self._read_emergency_quarantine()
            now = time.time()
            for account, deadline in self._emergency_quarantine_deadlines.items():
                if deadline > now:
                    merged[account] = deadline
            self._emergency_quarantine_deadlines = merged
            self._emergency_unavailable_accounts = set(merged)
            payload = {
                "version": 1,
                "accounts": {
                    account: {
                        "until": deadline,
                        "reason": "cooldown persistence failed",
                    }
                    for account, deadline in merged.items()
                },
            }
            self._cli._atomic_write(
                marker,
                json.dumps(payload, ensure_ascii=False, sort_keys=True),
            )

    def _persist_quarantine_fatal_marker(self, account: str, reason: str):
        """Best-effort independent startup interlock when both normal stores fail."""
        payload = json.dumps({
            "account": account,
            "reason": reason,
            "created_at": _now(),
        }, ensure_ascii=False).encode("utf-8")
        fd = os.open(
            self._quarantine_fatal_path,
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        try:
            os.write(fd, payload)
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            directory_fd = os.open(self.runtime_dir, os.O_RDONLY)
        except OSError:
            directory_fd = None
        if directory_fd is not None:
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)

    def _credential_fingerprint_with_mtime(self, account: str) -> tuple[str, float] | None:
        import hashlib
        import re
        import stat

        if not re.fullmatch(r"acct[1-9][0-9]*", str(account)):
            return None

        if self.accounts_dir.is_symlink():
            return None

        source = self.accounts_dir / account

        if account == "acct1" and not source.is_dir():
            source = self.accounts_dir.parent
            if source.is_symlink():
                return None

        if source.is_symlink() or not source.is_dir():
            return None

        digest = hashlib.sha256()
        max_mtime = 0.0

        for filename in ("access_token.txt", "cookies.json"):
            path = source / filename
            fd = None

            try:
                fd = os.open(
                    path,
                    os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
                )
                st = os.fstat(fd)

                if not stat.S_ISREG(st.st_mode):
                    return None

                digest.update(filename.encode("utf-8") + b"\0")
                digest.update(str(st.st_size).encode("ascii") + b"\0")

                with os.fdopen(fd, "rb") as handle:
                    fd = None
                    while True:
                        chunk = handle.read(65536)
                        if not chunk:
                            break
                        digest.update(chunk)

                max_mtime = max(max_mtime, st.st_mtime)

            except OSError:
                return None
            finally:
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass

        return digest.hexdigest(), max_mtime

    def _mark_account_auth_unavailable(self, account: str, reason: str) -> bool:
        """Durably exclude an account after an authoritative upstream 401."""
        if not account or not re.fullmatch(r"acct[1-9][0-9]*", str(account)):
            return False
        updated_at = _now()
        try:
            with self._db_lock, self._connect() as conn:
                conn.execute(
                    """INSERT INTO chatgpt_account_health(account,state,reason,updated_at)
                       VALUES(?, 'auth_unavailable', ?, ?)
                       ON CONFLICT(account) DO UPDATE SET
                           state=CASE WHEN chatgpt_account_health.state='operator_disabled'
                                      THEN chatgpt_account_health.state ELSE 'auth_unavailable' END,
                           reason=CASE WHEN chatgpt_account_health.state='operator_disabled'
                                       THEN chatgpt_account_health.reason ELSE excluded.reason END,
                           updated_at=excluded.updated_at""",
                    (account, reason, updated_at),
                )
            logger.warning(
                "chatgpt_account_marked_auth_unavailable account=%s reason=%s",
                account,
                reason,
            )
            try:
                rotation_reason = f"HTTP 401 auth_unavailable: {reason}"
                rotation = self._cli.mutate_rotation(
                    lambda state: self._cli.mark_unavailable(
                        state, account, rotation_reason
                    )
                )
                if (
                    not isinstance(rotation, dict)
                    or account not in rotation.get("unavailable", {})
                ):
                    logger.warning(
                        "chatgpt_account_rotation_unavailable_sync_failed account=%s",
                        account,
                    )
            except Exception:
                logger.warning(
                    "chatgpt_account_rotation_unavailable_sync_failed account=%s",
                    account,
                    exc_info=True,
                )

            try:
                fp_info = self._credential_fingerprint_with_mtime(account)
            except Exception:
                fp_info = None

            if fp_info is not None:
                with self._auth_recovery_lock:
                    self._auth_recovery_seen_fingerprints[account] = fp_info[0]

            return True
        except Exception:
            # A 401 is authoritative. If the durable health transition cannot
            # be recorded, fail closed for all future account admissions.
            self._emergency_unavailable_accounts.add(account)
            self._quarantine_storage_failed = True
            try:
                self._persist_quarantine_fatal_marker(account, reason)
            except Exception:
                pass
            print(
                "CRITICAL: account auth failure could not be persisted; "
                "all subsequent ChatGPT account admissions are disabled",
                file=sys.stderr,
                flush=True,
            )
            return False

    def _account_health(self, account: str) -> tuple[str, str]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT state, reason FROM chatgpt_account_health WHERE account=?",
                (account,),
            ).fetchone()
        return (row["state"], row["reason"]) if row else ("active", "")

    def _retry_after_seconds(self, api, body=None) -> float:
        retry_after = getattr(api, "_retry_after", None)
        try:
            value = retry_after(60, body) if callable(retry_after) else self._cli.COOLDOWN_429
            value = float(value)
        except Exception:
            value = float(self._cli.COOLDOWN_429)
        if not math.isfinite(value):
            value = float(self._cli.COOLDOWN_429)
        return max(5.0, min(value, 3600.0))

    def _quarantine_account(self, account: str, reason: str, *, cooldown_seconds=None):
        """Persist an emergency cooldown independently of rotation and SQLite state."""
        try:
            cooldown = float(self._cli.COOLDOWN_429 if cooldown_seconds is None else cooldown_seconds)
        except (TypeError, ValueError, OverflowError):
            cooldown = float(self._cli.COOLDOWN_429)
        cooldown = max(5.0, min(cooldown, 3600.0))
        deadline = time.time() + cooldown
        self._emergency_unavailable_accounts.add(account)
        self._emergency_quarantine_deadlines[account] = deadline
        marker_persisted = False
        try:
            self._persist_emergency_quarantine()
            marker_persisted = True
        except Exception:
            pass
        database_persisted = False
        try:
            with self._db_lock, self._connect() as conn:
                conn.execute(
                    """INSERT INTO chatgpt_account_health(account,state,reason,updated_at)
                       VALUES(?, 'cooldown_persistence_failed', ?, ?)
                       ON CONFLICT(account) DO UPDATE SET
                           state=excluded.state, reason=excluded.reason,
                           updated_at=excluded.updated_at""",
                    (account, reason, _now()),
                )
            database_persisted = True
        except Exception:
            pass
        if not marker_persisted and not database_persisted:
            # Neither durable fallback accepted the quarantine. Disable every
            # subsequent account admission in this process rather than risk a
            # second send. The definitive upstream 429 remains RESOURCE_EXHAUSTED.
            self._quarantine_storage_failed = True
            try:
                self._persist_quarantine_fatal_marker(account, reason)
            except Exception:
                # No persistence channel is available. Keep this process
                # disabled and emit a critical operator-visible error; a later
                # restart will also fail if the fatal marker was written.
                pass
            print(
                "CRITICAL: account quarantine could not be persisted; "
                "all subsequent ChatGPT sends are disabled and startup is "
                "interlocked when the fatal marker can be written",
                file=sys.stderr,
                flush=True,
            )

    def _cooldown_bound_account_after_429(
        self, account: str, *, cooldown_seconds=None
    ) -> bool:
        """Persist a definitive, bounded 429 cooldown for a pinned account."""
        reason = "HTTP 429 限速冷却"
        try:
            cooldown = float(
                self._cli.COOLDOWN_429
                if cooldown_seconds is None else cooldown_seconds
            )
        except (TypeError, ValueError, OverflowError):
            cooldown = float(self._cli.COOLDOWN_429)
        cooldown = max(5.0, min(cooldown, 3600.0))

        def record_rate_limit(state):
            failures = state.setdefault("failures", {})
            failures[account] = int(failures.get(account, 0) or 0) + 1
            self._cli.mark_unavailable(
                state, account, reason, int(cooldown)
            )

        # Keep the upstream-derived duration separate from the persisted
        # rotation entry. mutate_rotation may return an empty mapping when its
        # lock/write path fails without raising; that must not erase Retry-After.
        requested_cooldown = cooldown
        cooldown_persisted = False
        try:
            rotation = self._cli.mutate_rotation(record_rate_limit)
            persisted_entry = (
                rotation.get("unavailable", {}).get(account)
                if isinstance(rotation, dict) else None
            )
            cooldown_persisted = bool(
                persisted_entry and persisted_entry.get("reason") == reason
            )
        except Exception:
            # The upstream 429 is authoritative even if local state persistence fails.
            cooldown_persisted = False
        if not cooldown_persisted:
            self._quarantine_account(
                account,
                "HTTP 429 received but rotation cooldown persistence failed; "
                "manual account recovery required",
                cooldown_seconds=requested_cooldown,
            )
        self._persist_account_cooldown(account, time.time() + requested_cooldown)
        return cooldown_persisted

    def _persist_account_cooldown(
        self, account: str, cooldown_until_epoch: float | None
    ) -> None:
        if not account:
            return
        cooldown_ts = (
            self._format_harvest_after(cooldown_until_epoch)
            if cooldown_until_epoch is not None and cooldown_until_epoch > 0
            else None
        )
        now_ts = _now()
        try:
            with self._db_lock, self._connect() as conn:
                conn.execute(
                    """INSERT INTO chatgpt_account_cooldowns(
                           account, cooldown_until, updated_at
                       ) VALUES(?, ?, ?)
                       ON CONFLICT(account) DO UPDATE SET
                           cooldown_until = excluded.cooldown_until,
                           updated_at = excluded.updated_at""",
                    (account, cooldown_ts, now_ts),
                )
        except Exception:
            logger.warning(
                "chatgpt_account_cooldown_persist_failed account=%s",
                account,
                exc_info=True,
            )

    def _read_account_cooldown_remaining_seconds(
        self, account: str | None, *, worker_stale: bool
    ) -> float | None:
        if not account:
            return None
        try:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT cooldown_until FROM chatgpt_account_cooldowns WHERE account=?",
                    (account,),
                ).fetchone()
        except Exception:
            return None
        if row is None:
            return None if worker_stale else 0.0
        raw_ts = row["cooldown_until"]
        if not raw_ts:
            return None if worker_stale else 0.0
        try:
            dt = datetime.fromisoformat(str(raw_ts).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            remaining = dt.timestamp() - time.time()
            if remaining > 0:
                return round(remaining, 1)
            return None if worker_stale else 0.0
        except (TypeError, ValueError, OverflowError):
            return None

    def _pre_submit_retry_delay(self, retry_number: int) -> float:
        ceiling = min(
            self._pre_submit_retry_max_delay,
            self._pre_submit_retry_base_delay * (2 ** max(0, retry_number - 1)),
        )
        if ceiling <= 0:
            return 0.0
        try:
            delay = float(self._jitter_fn(0.0, ceiling))
        except (TypeError, ValueError, OverflowError):
            delay = ceiling
        if not math.isfinite(delay):
            delay = ceiling
        return max(0.0, min(delay, ceiling))

    def _pre_submit_retry_state_allows(
        self,
        job_id: str,
        *,
        attempt_id: str | None = None,
        require_prepared_receipt: bool = False,
    ) -> bool:
        """Re-read durable state before a pre-submit retry.

        A lower-level NOT_SUBMITTED signal is insufficient on its own:
        a previous attempt may already have crossed the durable POST boundary.
        """
        try:
            with self._db_lock, self._connect() as conn:
                job = conn.execute(
                    """
                    SELECT status, submitted_at, outcome_unknown,
                           active_attempt_id
                    FROM chatgpt_jobs
                    WHERE job_id=?
                    """,
                    (job_id,),
                ).fetchone()
                if job is None:
                    return False
                if (
                    job["status"] != "running"
                    or job["submitted_at"] is not None
                    or bool(job["outcome_unknown"])
                ):
                    return False
                if attempt_id is not None and job["active_attempt_id"] != attempt_id:
                    return False
                if require_prepared_receipt:
                    if not attempt_id:
                        return False
                    receipt = conn.execute(
                        """
                        SELECT state
                        FROM chatgpt_session_create_receipts
                        WHERE job_id=? AND attempt_id=?
                        """,
                        (job_id, attempt_id),
                    ).fetchone()
                    if receipt is None or receipt["state"] != "PREPARED":
                        return False
                return True
        except (sqlite3.Error, KeyError, TypeError):
            # Fail closed: a failed durable-state check must never authorize replay.
            return False

    @staticmethod
    def _is_pre_submit_transient_requirements_failure(api, status) -> bool:
        stage = getattr(api, "last_send_stage", None)
        if stage != "requirements":
            return False
        certainty = getattr(api, "last_send_certainty", None)
        if certainty != "NOT_SUBMITTED":
            return False
        failure_status = getattr(api, "last_failure_status", None)
        if failure_status is not None:
            status = failure_status
        return (
            status == 0
            or (
                type(status) is int
                and status >= 500
            )
        )

    def _load_rotation_state(self):
        """Read account rotation state before any send; failures are pre-submit."""
        try:
            return self._cli.load_rotation()
        except Exception as exc:
            raise SessionOpsError(
                "DEPENDENCY_UNAVAILABLE",
                "account rotation state cannot be read; send was not attempted",
            ) from exc

    def _active_accounts(self):
        # The vault is intentionally read-only. Validate cookie/token structure
        # from the runtime mirror; writable state remains under runtime_dir.
        if getattr(self, "execution_mode", "all") != "gateway":
            self._sync_runtime_accounts()
        # Validate the canonical vault paths, not the runtime mirror: runtime
        # credential links intentionally point back to the vault, while the
        # vault itself must contain real directories and regular files.
        accounts = self._cli.discover_configured_accounts(str(self.accounts_dir.parent))
        rotation = self._load_rotation_state()
        operator_disabled = set(rotation.get("operator_disabled", []))
        with self._connect() as conn:
            health = {row["account"]: row["state"] for row in conn.execute("SELECT account,state FROM chatgpt_account_health")}
        if getattr(self, "_quarantine_storage_failed", False):
            raise SessionOpsError(
                "DEPENDENCY_UNAVAILABLE",
                "account quarantine persistence failed; all ChatGPT sends are disabled",
            )
        if hasattr(self, "_emergency_quarantine_path"):
            self._refresh_emergency_quarantine()
        emergency_unavailable = set(
            getattr(self, "_emergency_unavailable_accounts", set())
        )
        return tuple(
            account for account in accounts
            if health.get(account, "active") == "active"
            and account not in operator_disabled
            and account not in emergency_unavailable
            and not self._cli.is_unavailable(rotation, account)
        )

    def _validate_create_account(self, requested_account: str) -> tuple[str, ...]:
        """Fail before enqueue when a pinned account is unhealthy or unavailable."""
        active = self._active_accounts()
        if requested_account == "auto":
            if not active:
                raise SessionOpsError("RESOURCE_EXHAUSTED", "no active logged-in accounts")
            return active
        if not re.fullmatch(r"acct[1-9][0-9]*", requested_account):
            raise SessionOpsError("INVALID_ARGUMENT", "invalid account")
        if requested_account not in active:
            state, reason = self._account_health(requested_account)
            operator_disabled = set(self._load_rotation_state().get("operator_disabled", []))
            if requested_account in operator_disabled:
                detail = f"account {requested_account} is operator-disabled"
            elif requested_account not in self._available_credential_accounts():
                detail = f"account {requested_account} has no complete credential set"
            else:
                detail = f"account {requested_account} is unavailable ({state})"
                if reason:
                    detail += f": {reason}"
            raise SessionOpsError("RESOURCE_EXHAUSTED", detail)
        return active

    def _available_credential_accounts(self):
        self._sync_runtime_accounts()
        return tuple(self._cli.discover_configured_accounts(str(self.accounts_dir.parent)))

    def _write_prompt(self, prompt: str):
        if not isinstance(prompt, str) or not prompt or len(prompt) > 32768:
            raise SessionOpsError("INVALID_ARGUMENT", "prompt must contain 1..32768 characters")
        filename = uuid.uuid4().hex + ".txt"
        path = self.prompt_dir / filename
        dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        dir_fd = os.open(self.prompt_dir, dir_flags)
        fd = None
        try:
            directory_stat = os.fstat(dir_fd)
            if not stat.S_ISDIR(directory_stat.st_mode):
                raise SessionOpsError("DEPENDENCY_UNAVAILABLE", "prompt directory is not a directory")
            os.fchmod(dir_fd, 0o700)
            flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(filename, flags, 0o600, dir_fd=dir_fd)
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fd = None
                fh.write(prompt)
        except BaseException:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                os.unlink(filename, dir_fd=dir_fd)
            except OSError:
                pass
            raise
        finally:
            os.close(dir_fd)
        return str(path)

    def _notify_job_waiters(self) -> None:
        waiters = getattr(self, "_job_waiters", None)
        if waiters is not None:
            with waiters:
                waiters.notify_all()

    def _recover_queued_jobs(self):
        """Resubmit durable jobs accepted before the previous process stopped."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT job_id FROM chatgpt_jobs WHERE status='queued' ORDER BY created_at, job_id"
            ).fetchall()
        for row in rows:
            self._executor.submit(self._execute_job, row["job_id"])

    def _recover_finalization_jobs(self):
        """Replay only local finalization for already durable WorkItem evidence."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT r.job_id FROM chatgpt_work_item_submit_receipts r "
                "JOIN chatgpt_jobs j ON j.job_id=r.job_id "
                "WHERE r.state='EVIDENCE_DURABLE' AND j.status='failed' "
                "ORDER BY r.evidence_durable_at, r.job_id"
            ).fetchall()
        for row in rows:
            with self._connect() as conn:
                job = conn.execute(
                    "SELECT error_json FROM chatgpt_jobs WHERE job_id=?",
                    (row["job_id"],),
                ).fetchone()
            try:
                code = json.loads(job["error_json"] or "{}").get("code") if job else None
            except (TypeError, ValueError):
                code = None
            if code == "FINALIZATION_PENDING":
                self._executor.submit(self._finalize_work_item_job, row["job_id"])

    def _verify_work_item_submit_receipt_archive(self, job_id):
        with self._connect() as conn:
            row = conn.execute(
                "SELECT archive_path,archive_sha256,archive_size,state,account "
                "FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
                (job_id,),
            ).fetchone()
        if not row or row["state"] != "EVIDENCE_DURABLE":
            raise SessionOpsError("CONFLICT", "durable WorkItem evidence receipt is unavailable")
        archive_path = row["archive_path"]
        base_dir = os.path.abspath(os.fspath(
            self._cli._account_credentials_dir(row["account"], str(self.runtime_dir))
        ))
        replies_dir = os.path.join(base_dir, "replies")
        if (
            not isinstance(archive_path, str)
            or os.path.dirname(os.path.abspath(archive_path)) != replies_dir
            or not re.fullmatch(r"reply-[0-9a-f]{8}-[0-9]{6}(?:-[0-9]+)?\.md", os.path.basename(archive_path))
        ):
            raise SessionOpsError("CONFLICT", "durable WorkItem archive path is invalid")
        directory_fd = archive_fd = None
        try:
            directory_fd = os.open(
                replies_dir,
                os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
            )
            directory_stat = os.fstat(directory_fd)
            if (
                not stat.S_ISDIR(directory_stat.st_mode)
                or directory_stat.st_uid != os.geteuid()
                or stat.S_IMODE(directory_stat.st_mode) != 0o700
            ):
                raise SessionOpsError("CONFLICT", "durable WorkItem archive directory is unsafe")
            archive_fd = os.open(
                os.path.basename(archive_path),
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=directory_fd,
            )
            info = os.fstat(archive_fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_size != row["archive_size"]
                or info.st_size <= 0
                or info.st_size > 32 * 1024 * 1024
            ):
                raise SessionOpsError("CONFLICT", "durable WorkItem archive metadata changed")
            digest = hashlib.sha256()
            total = 0
            while True:
                chunk = os.read(archive_fd, 1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > 32 * 1024 * 1024:
                    raise SessionOpsError("CONFLICT", "durable WorkItem archive exceeds the size limit")
                digest.update(chunk)
            if total != row["archive_size"] or digest.hexdigest() != row["archive_sha256"]:
                raise SessionOpsError("CONFLICT", "durable WorkItem archive digest changed")
        except OSError as exc:
            raise SessionOpsError("CONFLICT", "durable WorkItem archive cannot be securely reopened") from exc
        finally:
            if archive_fd is not None:
                os.close(archive_fd)
            if directory_fd is not None:
                os.close(directory_fd)
        return True

    def _finalize_work_item_job(self, job_id, *, lease_guard=None):
        """Finalize an already durable receipt without any remote request."""
        from src.session_ops.authority import Principal, SecureWorkItemStore

        with self._connect() as conn:
            row = conn.execute(
                "SELECT a.attempt_id,a.tenant_id,a.principal_id,r.state AS receipt_state "
                "FROM chatgpt_work_item_attempts a "
                "JOIN chatgpt_work_item_submit_receipts r ON r.attempt_id=a.attempt_id "
                "WHERE r.job_id=? AND r.state IN ('EVIDENCE_DURABLE','FINALIZED','REJECTED')",
                (job_id,),
            ).fetchone()
        if row is None:
            return None
        try:
            if row["receipt_state"] == "EVIDENCE_DURABLE":
                self._verify_work_item_submit_receipt_archive(job_id)
            authority = SecureWorkItemStore(self.database_path)
            authority.initialize()
            principal = Principal(tenant_id=row["tenant_id"], principal_id=row["principal_id"])
            if lease_guard is None:
                return authority.finalize_work_item_submit(principal, job_id, row["attempt_id"])
            return authority.finalize_work_item_submit(
                principal, job_id, row["attempt_id"], pre_commit_guard=lease_guard
            )
        except Exception as exc:
            if lease_guard is not None and not lease_guard():
                raise
            if row["receipt_state"] != "EVIDENCE_DURABLE":
                raise
            with self._db_lock, self._connect() as conn:
                conn.execute(
                    "UPDATE chatgpt_jobs SET status='failed',error_json=?,outcome_unknown=0,completed_at=? "
                    "WHERE job_id=? AND status IN ('running','failed') "
                    "AND EXISTS (SELECT 1 FROM chatgpt_work_item_submit_receipts r "
                    "WHERE r.job_id=chatgpt_jobs.job_id AND r.state='EVIDENCE_DURABLE')",
                    (json.dumps({"code": "FINALIZATION_PENDING", "retryable": True,
                                 "detail": type(exc).__name__}), _now(), job_id),
                )
            return None
        finally:
            # The authority finalizer may transition the linked Job through
            # the terminal-event trigger in its own committed transaction.
            self._notify_events_dispatcher()

    def _retry_not_submitted_create(
        self, conn, existing, prompt, prompt_path=None, *,
        created_prompt_paths=None,
        repository=None,
    ):
        """Append a fresh Attempt inside the caller-owned admission transaction."""
        if not conn.in_transaction:
            raise SessionOpsError(
                "CONFLICT", "session.create retry requires an active admission transaction"
            )
        if existing["operation"] != "session.create" or existing["status"] != "failed":
            return False
        try:
            failure = json.loads(existing["error_json"] or "{}")
        except (TypeError, ValueError):
            return False
        if not failure.get("retryable") or existing["outcome_unknown"]:
            return False
        prior = conn.execute(
            "SELECT state FROM chatgpt_session_create_receipts WHERE job_id=? "
            "AND attempt_id=(SELECT active_attempt_id FROM chatgpt_jobs WHERE job_id=?)",
            (existing["job_id"], existing["job_id"]),
        ).fetchone()
        if not prior or prior["state"] != "NOT_SUBMITTED":
            return False
        if repository is None:
            try:
                stored_args = json.loads(existing["arguments_json"] or "{}")
                if isinstance(stored_args, dict):
                    repository = stored_args.get("repository")
            except (KeyError, IndexError, TypeError, ValueError):
                repository = None
        created = _now()
        if prompt_path is None:
            prompt_path = self._write_prompt(
                _prepend_turn1_baseline(prompt, repository=repository)
            )
            if created_prompt_paths is not None:
                created_prompt_paths.append(prompt_path)
        attempt_id = "sca_" + uuid.uuid4().hex
        conn.execute(
            "INSERT INTO chatgpt_session_create_attempts(attempt_id,job_id,created_at) VALUES(?,?,?)",
            (attempt_id, existing["job_id"], created),
        )
        conn.execute(
            "INSERT INTO chatgpt_session_create_receipts(attempt_id,job_id,tenant_id,principal_id,requested_account,state,created_at) "
            "VALUES(?,?,?,?,?,'PREPARED',?)",
            (attempt_id, existing["job_id"], existing["tenant_id"], existing["principal_id"], existing["requested_account"], created),
        )
        pointer_update = conn.execute(
            "UPDATE chatgpt_jobs SET active_attempt_id=?,prompt_path=?,status='queued',started_at=NULL,completed_at=NULL,"
            "outcome_unknown=0,error_json=NULL WHERE job_id=? AND status='failed' AND outcome_unknown=0",
            (attempt_id, prompt_path, existing["job_id"]),
        )
        if pointer_update.rowcount != 1:
            raise SessionOpsError(
                "CONFLICT", "session.create retry could not atomically activate the new Attempt"
            )
        return True

    def _enqueue_locked(
        self, conn, *, principal_id, tenant_id, operation, arguments,
        idempotency_key, created_prompt_paths, existing_checked=False,
    ):
        """Admit one job inside the caller-owned SQLite transaction."""
        if not conn.in_transaction:
            raise SessionOpsError("CONFLICT", "locked enqueue requires an active transaction")
        if getattr(self, "_closed", False):
            raise SessionOpsError("SERVICE_UNAVAILABLE", "ChatGPT executor is shutting down")
        if operation not in ("session.create", "session.send"):
            raise SessionOpsError("INVALID_ARGUMENT", "unsupported ChatGPT operation")
        args = dict(arguments or {})
        requested_account = args.get("account", "auto")
        effective_args = dict(args)
        effective_args.setdefault("account", "auto")
        if operation == "session.create":
            effective_args.setdefault("prompt", "ping")
            if effective_args.get("repository") is None:
                effective_args.pop("repository", None)
        payload_hash = hashlib.sha256(json.dumps(
            {"operation": operation, "arguments": effective_args},
            ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        ).encode("utf-8")).hexdigest()
        # Idempotent retries return the original job even if account health has
        # changed since it was accepted. New creates are preflighted before a
        # prompt file or queued job is created.
        existing = conn.execute(
            "SELECT * FROM chatgpt_jobs WHERE tenant_id=? AND principal_id=? AND idempotency_key=?",
            (tenant_id, principal_id, idempotency_key),
        ).fetchone()
        if existing:
            if existing["operation"] != operation or existing["payload_hash"] != payload_hash:
                raise SessionOpsError("CONFLICT", "idempotency key was already used for a different or unverifiable request")
            if operation == "session.send" and existing["status"] == "failed" and not existing["outcome_unknown"]:
                correlated_event = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='so_event_consumer_receipts'"
                ).fetchone()
                correlated_event = bool(correlated_event and conn.execute(
                    "SELECT 1 FROM so_event_consumer_receipts WHERE job_id=? LIMIT 1", (existing["job_id"],)
                ).fetchone()) if correlated_event else False
                send_attempt = conn.execute(
                    "SELECT state FROM chatgpt_session_send_attempts WHERE job_id=?",
                    (existing["job_id"],),
                ).fetchone()
                if correlated_event and send_attempt and send_attempt["state"] == "NOT_SUBMITTED":
                    conn.execute(
                        "UPDATE chatgpt_session_send_attempts SET state='PREPARED',updated_at=? WHERE job_id=? AND state='NOT_SUBMITTED'",
                        (_now(), existing["job_id"]),
                    )
                    conn.execute(
                        "UPDATE chatgpt_jobs SET status='queued',started_at=NULL,completed_at=NULL,error_json=NULL,outcome_unknown=0 WHERE job_id=? AND status='failed' AND outcome_unknown=0",
                        (existing["job_id"],),
                    )
                    existing = conn.execute("SELECT * FROM chatgpt_jobs WHERE job_id=?", (existing["job_id"],)).fetchone()
            if operation == "session.create" and existing["status"] == "failed" and existing["outcome_unknown"]:
                receipt = conn.execute(
                    "SELECT state,submitted_at,http_status,user_message_id "
                    "FROM chatgpt_session_create_receipts WHERE job_id=? "
                    "AND attempt_id=(SELECT active_attempt_id FROM chatgpt_jobs "
                    "WHERE job_id=chatgpt_session_create_receipts.job_id)",
                    (existing["job_id"],),
                ).fetchone()
                if (receipt and receipt["state"] in ("SUBMITTED", "OUTCOME_UNKNOWN")
                    and receipt["submitted_at"] and receipt["http_status"] == 200
                    and receipt["user_message_id"]):
                    conn.execute(
                        "UPDATE chatgpt_jobs SET status='queued',started_at=NULL,completed_at=NULL,"
                        "outcome_unknown=0,error_json=NULL WHERE job_id=? AND status='failed' AND outcome_unknown=1",
                        (existing["job_id"],),
                    )
                    existing = conn.execute(
                        "SELECT * FROM chatgpt_jobs WHERE job_id=?", (existing["job_id"],)
                    ).fetchone()
            if self._retry_not_submitted_create(
                conn, existing, args.get("prompt", "ping"),
                created_prompt_paths=created_prompt_paths,
                repository=args.get("repository"),
            ):
                existing = conn.execute(
                    "SELECT * FROM chatgpt_jobs WHERE job_id=?", (existing["job_id"],)
                ).fetchone()
            return self._job_payload(existing)
        if operation == "session.create":
            if not existing_checked:
                self._validate_create_account(requested_account)
        else:
            conversation_id = args.get("conversation_id")
            if not conversation_id:
                raise SessionOpsError("INVALID_ARGUMENT", "conversation_id is required")
            owner = self._owner(conversation_id, tenant_id, principal_id)
            if requested_account != "auto" and requested_account != owner["account"]:
                raise SessionOpsError("CONFLICT", "requested account does not match the recorded session owner")
            if owner["account"] not in self._active_accounts():
                raise SessionOpsError("RESOURCE_EXHAUSTED", "recorded session account is currently unavailable")
        prompt = args.get("prompt", "ping" if operation == "session.create" else None)
        outstanding = conn.execute(
            "SELECT count(*) FROM chatgpt_jobs WHERE status IN ('queued','running')"
        ).fetchone()[0]
        if outstanding >= self.max_queue_size:
            raise SessionOpsError(
                "RESOURCE_EXHAUSTED",
                f"ChatGPT job queue is full ({outstanding}/{self.max_queue_size}); retry after capacity is available",
            )
        if operation == "session.create" and prompt is not None:
            prompt = _prepend_turn1_baseline(prompt, repository=args.get("repository"))
        prompt_path = self._write_prompt(prompt) if prompt is not None else None
        if prompt_path:
            created_prompt_paths.append(prompt_path)
        created = _now()
        job_id = "cgj_" + str(uuid.uuid4())
        conn.execute(
            """INSERT INTO chatgpt_jobs(job_id,tenant_id,principal_id,operation,idempotency_key,status,
               conversation_id,requested_account,prompt_path,created_at,payload_hash,arguments_json)
               VALUES(?,?,?,?,?,'queued',?,?,?,?,?,?)""",
            (job_id, tenant_id, principal_id, operation, idempotency_key,
             args.get("conversation_id"), requested_account, prompt_path, created, payload_hash,
             json.dumps(args, ensure_ascii=False, sort_keys=True)),
        )
        if operation == "session.create":
            aid = "sca_" + uuid.uuid4().hex
            conn.execute(
                "INSERT INTO chatgpt_session_create_attempts(attempt_id,job_id,created_at) VALUES(?,?,?)",
                (aid, job_id, created),
            )
            conn.execute(
                "INSERT INTO chatgpt_session_create_receipts(attempt_id,job_id,tenant_id,principal_id,requested_account,state,created_at) "
                "VALUES(?,?,?,?,?,'PREPARED',?)",
                (aid, job_id, tenant_id, principal_id, requested_account, created),
            )
            conn.execute("UPDATE chatgpt_jobs SET active_attempt_id=? WHERE job_id=?", (aid, job_id))
        return {
            "job_id": job_id, "operation": operation, "status": "queued",
            "created_at": created, "conversation_id": args.get("conversation_id"),
        }

    def enqueue(self, *, principal_id, tenant_id, operation, arguments, idempotency_key):
        created_prompt_paths = []
        try:
            # Phase 1: idempotency lookup under the lock. A hit must not re-run
            # account preflight, and it returns the original job unchanged.
            result = None
            with self._db_lock:
                conn = self._connect()
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    # Additive migration for legacy databases. This must
                    # happen before _enqueue_locked() inserts arguments_json.
                    job_columns = {
                        row["name"]
                        for row in conn.execute("PRAGMA table_info(chatgpt_jobs)")
                    }
                    if "arguments_json" not in job_columns:
                        conn.execute(
                            "ALTER TABLE chatgpt_jobs "
                            "ADD COLUMN arguments_json TEXT NOT NULL DEFAULT '{}'"
                        )
                    existing = conn.execute(
                        "SELECT 1 FROM chatgpt_jobs "
                        "WHERE tenant_id=? AND principal_id=? AND idempotency_key=?",
                        (tenant_id, principal_id, idempotency_key),
                    ).fetchone()
                    if existing:
                        result = self._enqueue_locked(
                            conn, principal_id=principal_id, tenant_id=tenant_id,
                            operation=operation, arguments=arguments,
                            idempotency_key=idempotency_key,
                            created_prompt_paths=created_prompt_paths,
                            existing_checked=True,
                        )
                    conn.commit()
                except BaseException:
                    if conn.in_transaction:
                        conn.rollback()
                    raise
                finally:
                    conn.close()

            if result is None:
                # Phase 2: preflight outside _db_lock so concurrent creates can
                # reach the account check together instead of serializing on it.
                if operation == "session.create":
                    self._validate_create_account(dict(arguments or {}).get("account", "auto"))

                # Phase 3: recheck idempotency and insert atomically. A job
                # inserted by a racing caller is returned through the normal
                # idempotent path instead of being duplicated.
                with self._db_lock:
                    conn = self._connect()
                    try:
                        conn.execute("BEGIN IMMEDIATE")
                        result = self._enqueue_locked(
                            conn, principal_id=principal_id, tenant_id=tenant_id,
                            operation=operation, arguments=arguments,
                            idempotency_key=idempotency_key,
                            created_prompt_paths=created_prompt_paths,
                            existing_checked=True,
                        )
                        conn.commit()
                    except BaseException:
                        if conn.in_transaction:
                            conn.rollback()
                        raise
                    finally:
                        conn.close()
        except BaseException:
            for path in created_prompt_paths:
                Path(path).unlink(missing_ok=True)
            raise
        if result.get("status") == "queued":
            if self._executor is not None:
                try:
                    self._executor.submit(self._execute_job, result["job_id"])
                except RuntimeError:
                    pass
            self._notify_job_waiters()
        return result

    @staticmethod
    def _canonical_uuid4(value: str, field: str) -> str:
        try:
            parsed = uuid.UUID(value)
        except (ValueError, TypeError, AttributeError) as exc:
            raise SessionOpsError("INVALID_ARGUMENT", f"{field} must be a canonical UUIDv4") from exc
        if parsed.version != 4 or str(parsed) != value:
            raise SessionOpsError("INVALID_ARGUMENT", f"{field} must be a canonical lowercase UUIDv4")
        return value

    def _dispatch_queued_work_item_job(self, job_id):
        """Best-effort in-process dispatch after the durable Job commit.

        A crash between COMMIT and submit is recovered by _recover_queued_jobs.
        Executor shutdown races leave the Job queued for the next process start;
        they must never roll back or misreport the already durable Attempt.
        """
        if self._executor is None:
            return False
        try:
            self._executor.submit(self._execute_job, job_id)
        except RuntimeError:
            return False
        return True

    def _dispatch_finalization_job(self, job_id):
        """Best-effort local-only retry for an already durable receipt."""
        if self._executor is None:
            return False
        try:
            self._executor.submit(self._finalize_work_item_job, job_id)
        except RuntimeError:
            return False
        return True

    def prepare_work_item_submit_intent(
        self, *, tenant_id, principal_id, work_item_id, conversation_id,
        prompt, idempotency_key, account="auto", dispatch=True,
    ):
        """Serialize account-cooldown admission before entering the SQLite write transaction."""
        if type(dispatch) is not bool:
            raise SessionOpsError("INVALID_ARGUMENT", "dispatch must be a boolean")
        try:
            with self._cli._file_lock(
                self._cli.ROTATION_FILE,
                timeout=self._cli.LOCK_TIMEOUT_SEC,
                strict=True,
            ):
                return self._prepare_work_item_submit_intent_locked(
                    tenant_id=tenant_id,
                    principal_id=principal_id,
                    work_item_id=work_item_id,
                    conversation_id=conversation_id,
                    prompt=prompt,
                    idempotency_key=idempotency_key,
                    account=account,
                    dispatch=dispatch,
                )
        except self._cli.LockTimeout as exc:
            raise SessionOpsError(
                "RESOURCE_EXHAUSTED",
                "account rotation state lock unavailable before WorkItem submit admission",
            ) from exc

    def _prepare_work_item_submit_intent_locked(
        self, *, tenant_id, principal_id, work_item_id, conversation_id,
        prompt, idempotency_key, account="auto", dispatch=True,
    ):
        """Persist v1 Attempt intent + its sole chatgpt_jobs row atomically.

        This private v1 entrypoint backs the authenticated work_item.submit
        MCP tool and persists the immutable Attempt/Job/receipt contract before
        scheduling the committed Job on the in-process executor. The MCP
        service requires session_ops.work_item.write and
        session_ops.chatgpt.session.write and supplies tenant/principal from the
        verified AuthContext. Never source those identities from tool arguments
        or treat this as a generic enqueue API.
        """
        if self._closed:
            raise SessionOpsError("SERVICE_UNAVAILABLE", "ChatGPT executor is shutting down")
        self._canonical_uuid4(idempotency_key, "idempotency_key")
        if (
            not isinstance(tenant_id, str) or not tenant_id or len(tenant_id) > 128
            or not isinstance(principal_id, str) or not principal_id or len(principal_id) > 128
        ):
            raise SessionOpsError("INVALID_ARGUMENT", "tenant_id and principal_id must be non-empty bounded strings")
        if not isinstance(work_item_id, str) or not re.fullmatch(
            r"wi_[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}",
            work_item_id,
        ):
            raise SessionOpsError("INVALID_ARGUMENT", "work_item_id must be a canonical wi_ UUIDv4")
        try:
            parsed_conversation = uuid.UUID(conversation_id)
        except (ValueError, TypeError, AttributeError) as exc:
            raise SessionOpsError("INVALID_ARGUMENT", "conversation_id must be a canonical UUID") from exc
        if str(parsed_conversation) != conversation_id:
            raise SessionOpsError("INVALID_ARGUMENT", "conversation_id must be canonical")
        if not isinstance(prompt, str) or not prompt or len(prompt) > 32768:
            raise SessionOpsError("INVALID_ARGUMENT", "prompt must contain 1..32768 characters")
        if not isinstance(account, str) or (account != "auto" and not re.fullmatch(r"acct[1-9][0-9]*", account)):
            raise SessionOpsError("INVALID_ARGUMENT", "account must be auto or a canonical acctN")

        conn = self._connect()
        prompt_path = None
        try:
            conn.execute("BEGIN IMMEDIATE")
            owner = conn.execute(
                "SELECT tenant_id, owner_principal_id FROM work_item_owners WHERE work_item_id=?",
                (work_item_id,),
            ).fetchone()
            if not owner or owner["tenant_id"] != tenant_id or owner["owner_principal_id"] != principal_id:
                raise SessionOpsError("NOT_FOUND", "WorkItem not found")
            item = conn.execute(
                "SELECT created_at, status FROM work_items WHERE work_item_id=?",
                (work_item_id,),
            ).fetchone()
            if not item:
                raise SessionOpsError("NOT_FOUND", "WorkItem not found")
            session_owner = conn.execute(
                "SELECT tenant_id, principal_id, account FROM chatgpt_session_owners WHERE conversation_id=?",
                (conversation_id,),
            ).fetchone()
            if (
                not session_owner or session_owner["tenant_id"] != tenant_id
                or session_owner["principal_id"] != principal_id
            ):
                raise SessionOpsError("NOT_FOUND", "conversation not found")
            resolved_account = session_owner["account"]
            if account != "auto" and account != resolved_account:
                raise SessionOpsError("CONFLICT", "account does not match the recorded conversation owner")
            operation = "work_item.submit.v1"
            canonical_request = {
                "operation": operation,
                "work_item_id": work_item_id,
                "tenant_id": tenant_id,
                "principal_id": principal_id,
                "work_item_created_at": item["created_at"],
                "conversation_id": conversation_id,
                "prompt": prompt,
                "account": resolved_account,
            }
            request_digest = hashlib.sha256(json.dumps(
                canonical_request, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ).encode("utf-8")).hexdigest()
            # Match enqueue()'s cross-operation idempotency contract. The
            # database's historical UNIQUE constraint includes operation,
            # so this lookup is required to prevent another operation from
            # reusing the same tenant/principal key.
            existing_job = conn.execute(
                "SELECT job_id, operation, payload_hash, status, created_at, requested_account, error_json, outcome_unknown "
                "FROM chatgpt_jobs WHERE tenant_id=? AND principal_id=? AND idempotency_key=?",
                (tenant_id, principal_id, idempotency_key),
            ).fetchone()
            if existing_job:
                if existing_job["operation"] != operation or existing_job["payload_hash"] != request_digest:
                    raise SessionOpsError("CONFLICT", "idempotency key was already used for a different or unverifiable request")
                existing_attempt = conn.execute(
                    "SELECT attempt_id, job_id, request_digest, account FROM chatgpt_work_item_attempts "
                    "WHERE job_id=? AND tenant_id=? AND principal_id=? AND idempotency_key=?",
                    (existing_job["job_id"], tenant_id, principal_id, idempotency_key),
                ).fetchone()
                existing_receipt = conn.execute(
                    "SELECT job_id, work_item_id, tenant_id, principal_id, account, conversation_id, session_link_id, "
                    "state, submitted_at, http_status, user_message_id "
                    "FROM chatgpt_work_item_submit_receipts WHERE attempt_id=?",
                    (existing_attempt["attempt_id"],) if existing_attempt else ("",),
                ).fetchone()
                if (
                    not existing_attempt
                    or not existing_receipt
                    or existing_attempt["job_id"] != existing_job["job_id"]
                    or existing_attempt["request_digest"] != request_digest
                    or existing_attempt["account"] != resolved_account
                    or existing_job["requested_account"] != resolved_account
                    or existing_receipt["job_id"] != existing_job["job_id"]
                    or existing_receipt["work_item_id"] != work_item_id
                    or existing_receipt["tenant_id"] != tenant_id
                    or existing_receipt["principal_id"] != principal_id
                    or existing_receipt["account"] != resolved_account
                    or existing_receipt["conversation_id"] != conversation_id
                    or not existing_receipt["session_link_id"]
                ):
                    raise SessionOpsError("CONFLICT", "idempotency key has no matching immutable WorkItem Attempt")
                accepted_reconcile_retry = False
                finalization_retry = False
                if (
                    dispatch
                    and existing_job["status"] == "failed"
                    and bool(existing_job["outcome_unknown"])
                    and existing_receipt["state"] in ("POST_STARTED", "OUTCOME_UNKNOWN")
                    and existing_receipt["submitted_at"]
                    and existing_receipt["http_status"] == 200
                ):
                    try:
                        parsed_user_message_id = uuid.UUID(existing_receipt["user_message_id"])
                        canonical_user_message_id = (
                            parsed_user_message_id.version == 4
                            and str(parsed_user_message_id) == existing_receipt["user_message_id"]
                        )
                    except (TypeError, ValueError, AttributeError):
                        canonical_user_message_id = False
                    if canonical_user_message_id:
                        try:
                            rotation = self._load_rotation_state()
                            account_available = not self._cli.is_unavailable(
                                rotation, resolved_account
                            )
                        except Exception:
                            account_available = False
                        if account_available:
                            changed = conn.execute(
                                "UPDATE chatgpt_jobs SET status='queued',started_at=NULL,completed_at=NULL,"
                                "outcome_unknown=0,error_json=NULL "
                                "WHERE job_id=? AND status='failed' AND outcome_unknown=1",
                                (existing_job["job_id"],),
                            )
                            accepted_reconcile_retry = changed.rowcount == 1

                if (
                    dispatch
                    and existing_job["status"] == "failed"
                    and existing_receipt["state"] == "EVIDENCE_DURABLE"
                ):
                    try:
                        prior_error = json.loads(existing_job["error_json"] or "{}")
                    except (TypeError, ValueError):
                        prior_error = {}
                    finalization_retry = prior_error.get("code") == "FINALIZATION_PENDING"

                conn.execute("COMMIT")
                scheduled = False
                if dispatch and (existing_job["status"] == "queued" or accepted_reconcile_retry):
                    scheduled = self._dispatch_queued_work_item_job(existing_job["job_id"])
                elif finalization_retry:
                    # Durable evidence can only be retried through local finalization.
                    scheduled = self._dispatch_finalization_job(existing_job["job_id"])
                result_status = "queued" if accepted_reconcile_retry else existing_job["status"]
                return {
                    "attempt_id": existing_attempt["attempt_id"], "job_id": existing_job["job_id"],
                    "operation": operation, "status": result_status,
                    "created_at": existing_job["created_at"], "conversation_id": conversation_id,
                    "request_digest": request_digest, "scheduled": scheduled,
                }

            rotation = self._load_rotation_state()
            if self._cli.is_unavailable(rotation, resolved_account):
                raise SessionOpsError(
                    "RESOURCE_EXHAUSTED",
                    "pinned conversation account is in rotation cooldown; "
                    "conversation ownership prevents account rotation",
                )
            if item["status"] != "active":
                raise SessionOpsError("CONFLICT", "WorkItem is not active")
            active_link = conn.execute(
                "SELECT link_id FROM session_links WHERE session_id=? AND work_item_id=? "
                "AND unlinked_at IS NULL",
                (conversation_id, work_item_id),
            ).fetchone()
            if active_link is None:
                raise SessionOpsError("NOT_FOUND", "conversation is not actively linked to this WorkItem")
            session_link_id = active_link["link_id"]
            # A new idempotency key must not bypass an unresolved side effect
            # for this WorkItem. Same-key replay was handled above; all other
            # admissions wait for reconciliation/finalization of the prior
            # Attempt, including ambiguous POST outcomes.
            unresolved = conn.execute(
                "SELECT 1 FROM chatgpt_jobs j "
                "JOIN chatgpt_work_item_attempts a ON a.job_id=j.job_id "
                "JOIN chatgpt_work_item_submit_receipts r "
                "ON r.job_id=j.job_id AND r.attempt_id=a.attempt_id "
                "WHERE a.work_item_id=? AND a.operation='work_item.submit.v1' "
                "AND (j.status IN ('queued','running') "
                "OR (j.status='failed' AND j.outcome_unknown=1) "
                "OR r.state IN ('POST_STARTED','EVIDENCE_DURABLE','OUTCOME_UNKNOWN')) "
                "LIMIT 1",
                (work_item_id,),
            ).fetchone()
            if unresolved:
                raise SessionOpsError(
                    "CONFLICT",
                    "WorkItem has an unresolved submit Attempt; reconcile it before creating another",
                )
            health = conn.execute(
                "SELECT state FROM chatgpt_account_health WHERE account=?",
                (resolved_account,),
            ).fetchone()
            if health and health["state"] != "active":
                raise SessionOpsError("DEPENDENCY_UNAVAILABLE", "conversation account is not eligible for a new send")

            outstanding = conn.execute(
                "SELECT count(*) FROM chatgpt_jobs WHERE status IN ('queued','running')"
            ).fetchone()[0]
            if outstanding >= self.max_queue_size:
                raise SessionOpsError("RESOURCE_EXHAUSTED", "ChatGPT job queue is full")

            now = _now()
            job_id = "cgj_" + str(uuid.uuid4())
            attempt_id = "att_" + str(uuid.uuid4())
            prompt_path = self._write_prompt(prompt)
            conn.execute(
                "INSERT INTO chatgpt_jobs(job_id,tenant_id,principal_id,operation,idempotency_key,status,conversation_id,requested_account,prompt_path,created_at,payload_hash) "
                "VALUES(?,?,?,?,?,'queued',?,?,?,?,?)",
                (job_id, tenant_id, principal_id, operation, idempotency_key,
                 conversation_id, resolved_account, prompt_path, now, request_digest),
            )
            conn.execute(
                "INSERT INTO chatgpt_work_item_attempts(attempt_id,job_id,work_item_id,tenant_id,principal_id,account,work_item_created_at,operation,request_digest,conversation_id,idempotency_key,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (attempt_id, job_id, work_item_id, tenant_id, principal_id,
                 resolved_account, item["created_at"], operation, request_digest, conversation_id,
                 idempotency_key, now),
            )
            conn.execute(
                "INSERT INTO chatgpt_work_item_submit_receipts "
                "(attempt_id,job_id,work_item_id,tenant_id,principal_id,account,conversation_id,session_link_id,state,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,'PREPARED',?)",
                (attempt_id, job_id, work_item_id, tenant_id, principal_id,
                 resolved_account, conversation_id, session_link_id, now),
            )
            conn.execute("COMMIT")
            scheduled = self._dispatch_queued_work_item_job(job_id) if dispatch else False
            return {
                "attempt_id": attempt_id, "job_id": job_id, "operation": operation,
                "status": "queued", "created_at": now,
                "conversation_id": conversation_id, "request_digest": request_digest,
                "scheduled": scheduled,
            }
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            if prompt_path:
                Path(prompt_path).unlink(missing_ok=True)
            raise
        finally:
            conn.close()

    def work_item_attempt_context(self, job_id):
        """Return immutable Attempt context only after cross-checking its job row."""
        conn = self._connect()
        try:
            return self._work_item_attempt_context(conn, job_id)
        finally:
            conn.close()

    def _work_item_attempt_context(self, conn, job_id, allow_post_started=False):
        """Validate and load a WorkItem Attempt using the caller's transaction."""
        row = conn.execute(
                "SELECT a.*, j.operation AS job_operation, j.tenant_id AS job_tenant_id, "
                "j.principal_id AS job_principal_id, j.conversation_id AS job_conversation_id, "
                "j.idempotency_key AS job_idempotency_key, j.payload_hash AS job_payload_hash, "
                "j.prompt_path AS job_prompt_path, w.created_at AS current_work_item_created_at, "
                "w.status AS current_work_item_status, o.tenant_id AS current_tenant_id, "
                "o.owner_principal_id AS current_owner_principal_id, j.requested_account AS job_account, "
                "so.tenant_id AS current_conversation_tenant_id, so.principal_id AS current_conversation_principal_id, "
                "so.account AS current_conversation_account "
                "FROM chatgpt_work_item_attempts a JOIN chatgpt_jobs j ON j.job_id=a.job_id "
                "JOIN work_items w ON w.work_item_id=a.work_item_id "
                "JOIN work_item_owners o ON o.work_item_id=a.work_item_id "
                "JOIN chatgpt_session_owners so ON so.conversation_id=a.conversation_id "
                "WHERE a.job_id=?", (job_id,),
        ).fetchone()
        if row is None:
            raise SessionOpsError("NOT_FOUND", "WorkItem Attempt not found")
        receipt = conn.execute(
            "SELECT job_id, work_item_id, tenant_id, principal_id, account, conversation_id, "
            "session_link_id, state, user_message_id, submitted_at, http_status "
            "FROM chatgpt_work_item_submit_receipts WHERE attempt_id=?",
            (row["attempt_id"],),
        ).fetchone()
        if (
            not receipt
            or receipt["job_id"] != row["job_id"]
            or receipt["work_item_id"] != row["work_item_id"]
            or receipt["tenant_id"] != row["tenant_id"]
            or receipt["principal_id"] != row["principal_id"]
            or receipt["account"] != row["account"]
            or receipt["conversation_id"] != row["conversation_id"]
            or not receipt["session_link_id"]
        ):
            raise SessionOpsError("CONFLICT", "WorkItem submit receipt is missing or inconsistent")
        accepted_checkpoint = bool(
            receipt["submitted_at"]
            and receipt["http_status"] == 200
            and receipt["user_message_id"]
        )
        if receipt["state"] == "OUTCOME_UNKNOWN" and not (
            allow_post_started and accepted_checkpoint
        ):
            raise SessionOpsError(
                "OUTCOME_UNKNOWN",
                "remote POST may have started; this Attempt must not be claimed or replayed",
            )
        if receipt["state"] == "POST_STARTED" and not (
            allow_post_started and accepted_checkpoint
        ):
            raise SessionOpsError(
                "OUTCOME_UNKNOWN",
                "remote POST may have started; this Attempt must not be claimed or replayed",
            )
        allowed_receipt_states = {"PREPARED", "EVIDENCE_DURABLE"}
        if allow_post_started and accepted_checkpoint:
            allowed_receipt_states.update(("POST_STARTED", "OUTCOME_UNKNOWN"))
        if receipt["state"] not in allowed_receipt_states:
            raise SessionOpsError("CONFLICT", "WorkItem submit receipt is terminal and cannot be claimed")
        if (
            row["job_operation"] != row["operation"]
            or row["job_tenant_id"] != row["tenant_id"]
            or row["job_principal_id"] != row["principal_id"]
            or row["job_conversation_id"] != row["conversation_id"]
            or row["job_idempotency_key"] != row["idempotency_key"]
            or row["job_payload_hash"] != row["request_digest"]
            or not row["account"]
            or row["job_account"] != row["account"]
            or row["current_work_item_created_at"] != row["work_item_created_at"]
            or row["current_work_item_status"] != "active"
            or row["current_tenant_id"] != row["tenant_id"]
            or row["current_owner_principal_id"] != row["principal_id"]
            or row["current_conversation_tenant_id"] != row["tenant_id"]
            or row["current_conversation_principal_id"] != row["principal_id"]
            or row["current_conversation_account"] != row["account"]
        ):
            raise SessionOpsError("CONFLICT", "WorkItem Attempt and job binding mismatch")
        bound_link = conn.execute(
            "SELECT link_id,session_id,work_item_id,unlinked_at FROM session_links WHERE link_id=?",
            (receipt["session_link_id"],),
        ).fetchone()
        if (
            bound_link is None
            or bound_link["session_id"] != row["conversation_id"]
            or bound_link["work_item_id"] != row["work_item_id"]
            or (receipt["state"] != "EVIDENCE_DURABLE" and bound_link["unlinked_at"] is not None)
        ):
            raise SessionOpsError("CONFLICT", "WorkItem session link identity is missing or no longer active")
        prompt = self._read_attempt_prompt(row["job_prompt_path"])
        canonical_request = {
            "operation": row["operation"],
            "work_item_id": row["work_item_id"],
            "tenant_id": row["tenant_id"],
            "principal_id": row["principal_id"],
            "work_item_created_at": row["work_item_created_at"],
            "conversation_id": row["conversation_id"],
            "prompt": prompt,
            "account": row["account"],
        }
        actual_digest = hashlib.sha256(json.dumps(
            canonical_request, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")).hexdigest()
        if actual_digest != row["request_digest"] or actual_digest != row["job_payload_hash"]:
            raise SessionOpsError("CONFLICT", "WorkItem Attempt prompt digest mismatch")
        context = {key: row[key] for key in (
            "attempt_id", "job_id", "work_item_id", "tenant_id", "principal_id",
            "work_item_created_at", "operation", "request_digest", "conversation_id",
            "idempotency_key", "created_at",
        )}
        context["account"] = row["account"]
        context["session_link_id"] = receipt["session_link_id"]
        context["receipt_state"] = receipt["state"]
        context["user_message_id"] = receipt["user_message_id"]
        context["submitted_at"] = receipt["submitted_at"]
        context["http_status"] = receipt["http_status"]
        # The worker must send this exact verified text; reopening prompt_path
        # after validation would reintroduce a time-of-check/time-of-use race.
        context["_prompt_text"] = prompt
        return context

    def mark_work_item_submit_post_started(self, job_id, attempt_id, user_message_id):
        """Durably persist message correlation and cross the no-resend boundary."""
        try:
            parsed_user_message_id = uuid.UUID(user_message_id)
        except (ValueError, TypeError, AttributeError) as exc:
            raise SessionOpsError("NOT_SUBMITTED", "user message id must be a canonical UUIDv4") from exc
        if parsed_user_message_id.version != 4 or str(parsed_user_message_id) != user_message_id:
            raise SessionOpsError("NOT_SUBMITTED", "user message id must be a canonical UUIDv4")
        try:
            # Rotation mutations (including operator-disable) use this same
            # file lock. Hold it through account revalidation and the SQLite
            # POST_STARTED commit so the authorization has one linearization point.
            with self._cli._file_lock(
                self._cli.ROTATION_FILE,
                timeout=self._cli.LOCK_TIMEOUT_SEC,
                strict=True,
            ):
                with self._db_lock, self._connect() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    receipt = conn.execute(
                        "SELECT r.state, r.attempt_id, r.job_id, j.status, j.operation "
                        "FROM chatgpt_work_item_submit_receipts r "
                        "JOIN chatgpt_jobs j ON j.job_id=r.job_id "
                        "WHERE r.job_id=? AND r.attempt_id=?",
                        (job_id, attempt_id),
                    ).fetchone()
                    if not receipt or receipt["operation"] != "work_item.submit.v1":
                        raise SessionOpsError("NOT_FOUND", "WorkItem submit receipt not found")
                    if receipt["status"] != "running":
                        raise SessionOpsError("CONFLICT", "WorkItem submit job is not running")
                    if receipt["state"] == "POST_STARTED":
                        raise SessionOpsError(
                            "OUTCOME_UNKNOWN",
                            "WorkItem submit Attempt already crossed POST_STARTED; reconcile before retry",
                        )
                    if receipt["state"] != "PREPARED":
                        raise SessionOpsError("CONFLICT", "WorkItem submit is not eligible for a remote POST")
                    account_row = conn.execute(
                        "SELECT account FROM chatgpt_work_item_attempts WHERE job_id=? AND attempt_id=?",
                        (job_id, attempt_id),
                    ).fetchone()
                    if account_row is None:
                        raise SessionOpsError("NOT_FOUND", "WorkItem submit Attempt not found")
                    # Revalidate under the same IMMEDIATE transaction that consumes
                    # the POST_STARTED receipt. This serializes against account-health
                    # writers so admission-time state cannot become stale in the gap.
                    try:
                        self._validate_create_account(account_row["account"])
                    except SessionOpsError as exc:
                        raise SessionOpsError(
                            "NOT_SUBMITTED",
                            "pinned WorkItem submit account is no longer active: %s" % exc,
                        ) from exc
                    context = self._work_item_attempt_context(conn, job_id)
                    if context["attempt_id"] != attempt_id or context["receipt_state"] != "PREPARED":
                        raise SessionOpsError("CONFLICT", "WorkItem submit Attempt binding changed before POST")
                    now = _now()
                    changed = conn.execute(
                        "UPDATE chatgpt_work_item_submit_receipts "
                        "SET state='POST_STARTED',post_started_at=?,user_message_id=? "
                        "WHERE attempt_id=? AND job_id=? AND state='PREPARED'",
                        (now, user_message_id, attempt_id, job_id),
                    )
                    if changed.rowcount != 1:
                        raise SessionOpsError("CONFLICT", "WorkItem submit POST authorization was already consumed")
                    conn.execute("COMMIT")
                    return {"attempt_id": attempt_id, "job_id": job_id, "state": "POST_STARTED"}

        except self._cli.LockTimeout as exc:
            raise SessionOpsError(
                "NOT_SUBMITTED",
                "account rotation state lock unavailable before POST",
            ) from exc

    def mark_work_item_submit_submitted(
        self, job_id, attempt_id, user_message_id, http_status
    ):
        """Durably record HTTP acceptance immediately after response headers arrive."""
        if http_status != 200:
            raise SessionOpsError("CONFLICT", "only HTTP 200 proves WorkItem submission acceptance")
        with self._db_lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            receipt = conn.execute(
                "SELECT r.state,r.user_message_id,r.submitted_at,r.http_status,r.account,r.conversation_id,j.status,j.operation "
                "FROM chatgpt_work_item_submit_receipts r "
                "JOIN chatgpt_jobs j ON j.job_id=r.job_id "
                "WHERE r.job_id=? AND r.attempt_id=?",
                (job_id, attempt_id),
            ).fetchone()
            if not receipt or receipt["operation"] != "work_item.submit.v1":
                raise SessionOpsError("NOT_FOUND", "WorkItem submit receipt not found")
            if receipt["status"] != "running" or receipt["state"] != "POST_STARTED":
                raise SessionOpsError("CONFLICT", "WorkItem submission is not awaiting HTTP acceptance")
            if receipt["user_message_id"] != user_message_id:
                raise SessionOpsError("CONFLICT", "accepted message id does not match the POST checkpoint")
            if receipt["submitted_at"] is not None:
                if receipt["http_status"] != http_status:
                    raise SessionOpsError("CONFLICT", "WorkItem acceptance checkpoint changed")
                conn.execute(
                    "INSERT OR IGNORE INTO chatgpt_job_reconciliations "
                    "(job_id,account_id,user_message_id,submitted_at,http_status,state,next_probe_at,updated_at) "
                    "VALUES(?,?,?,?,200,'pending',?,?)",
                    (job_id, receipt["account"], user_message_id, receipt["submitted_at"], receipt["submitted_at"], _now()),
                )
                existing = conn.execute("SELECT account_id,user_message_id,submitted_at,http_status FROM chatgpt_job_reconciliations WHERE job_id=?", (job_id,)).fetchone()
                if not existing or existing["account_id"] != receipt["account"] or existing["user_message_id"] != user_message_id or existing["submitted_at"] != receipt["submitted_at"] or existing["http_status"] != 200:
                    raise SessionOpsError("CONFLICT", "WorkItem reconciliation row conflicts with accepted POST")
                conn.execute("COMMIT")
                return {
                    "attempt_id": attempt_id, "job_id": job_id,
                    "state": "SUBMITTED", "submitted_at": receipt["submitted_at"],
                }
            submitted_at = _now()
            changed = conn.execute(
                "UPDATE chatgpt_work_item_submit_receipts SET submitted_at=?,http_status=? "
                "WHERE job_id=? AND attempt_id=? AND state='POST_STARTED' AND submitted_at IS NULL",
                (submitted_at, http_status, job_id, attempt_id),
            )
            if changed.rowcount != 1:
                raise SessionOpsError("CONFLICT", "WorkItem acceptance checkpoint was concurrently consumed")
            conn.execute(
                "UPDATE chatgpt_jobs SET phase='RECONCILE_PENDING' WHERE job_id=? AND status='running'",
                (job_id,),
            )
            conn.execute(
                "INSERT INTO chatgpt_job_reconciliations "
                "(job_id,account_id,user_message_id,submitted_at,http_status,state,next_probe_at,updated_at) "
                "VALUES(?,?,?, ?,200,'pending',?,?)",
                (job_id, receipt["account"], user_message_id, submitted_at, submitted_at, _now()),
            )
            conn.execute("COMMIT")
            return {
                "attempt_id": attempt_id, "job_id": job_id,
                "state": "SUBMITTED", "submitted_at": submitted_at,
            }

    def persist_work_item_submit_evidence(self, job_id, attempt_id, api, evidence, *, lease_guard=None):
        """Persist verified CLI evidence before any local finalization attempt."""
        if not isinstance(evidence, dict):
            raise SessionOpsError("CONFLICT", "WorkItem evidence must be an object")
        with self._db_lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if lease_guard is not None and not lease_guard():
                raise SessionOpsError("OUTCOME_UNKNOWN", "stale reconciliation fencing token before evidence persistence")
            context = self._work_item_attempt_context(
                conn, job_id, allow_post_started=True
            )
            if context["attempt_id"] != attempt_id:
                raise SessionOpsError("CONFLICT", "WorkItem evidence Attempt binding mismatch")
            receipt = conn.execute(
                "SELECT * FROM chatgpt_work_item_submit_receipts WHERE job_id=? AND attempt_id=?",
                (job_id, attempt_id),
            ).fetchone()
            if not receipt:
                raise SessionOpsError("CONFLICT", "WorkItem evidence receipt is missing")
            if receipt["state"] == "EVIDENCE_DURABLE":
                encoded = json.dumps(evidence, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
                if digest != receipt["evidence_sha256"] or encoded != receipt["evidence_json"]:
                    raise SessionOpsError("CONFLICT", "a different evidence payload is already durable")
                if lease_guard is not None and not lease_guard():
                    raise SessionOpsError("OUTCOME_UNKNOWN", "stale reconciliation fencing token before evidence commit")
                conn.execute("COMMIT")
                return {"attempt_id": attempt_id, "job_id": job_id, "state": "EVIDENCE_DURABLE"}

            receipt_state = receipt["state"]
            if receipt_state not in ("POST_STARTED", "OUTCOME_UNKNOWN"):
                raise SessionOpsError("CONFLICT", "WorkItem evidence requires an accepted POST checkpoint")
            if receipt["user_message_id"] != evidence.get("user_message_id"):
                raise SessionOpsError("CONFLICT", "WorkItem evidence user message id differs from durable POST identity")
            if receipt["submitted_at"] is None or receipt["http_status"] != 200:
                raise SessionOpsError(
                    "CONFLICT",
                    "WorkItem evidence requires a durable HTTP 200 acceptance checkpoint",
                )

            required = {
                "evidence_version": 1,
                "attempt_operation": "work_item.submit.v1",
                "remote_operation": "session.send",
                "attempt_id": attempt_id,
                "work_item_id": context["work_item_id"],
                "target_conversation_id": context["conversation_id"],
                "conversation_id": context["conversation_id"],
                "session_link_id": context["session_link_id"],
                "account": context["account"],
                "http_status": 200,
                "send_certainty": "SUBMITTED",
                "reply_complete": True,
                "reply_state": "captured",
                "prompt_chars": len(context["_prompt_text"]),
                "prompt_sha256": hashlib.sha256(context["_prompt_text"].encode("utf-8")).hexdigest(),
            }
            if any(evidence.get(key) != value for key, value in required.items()):
                raise SessionOpsError("CONFLICT", "WorkItem evidence does not match its immutable Attempt")
            for key in ("user_message_id", "assistant_message_id"):
                if not isinstance(evidence.get(key), str) or not evidence[key]:
                    raise SessionOpsError("CONFLICT", "WorkItem evidence message identity is missing")
            for key in ("reply_sha256", "mapping_sha256", "archive_sha256"):
                if not isinstance(evidence.get(key), str) or not re.fullmatch(r"[0-9a-f]{64}", evidence[key]):
                    raise SessionOpsError("CONFLICT", "WorkItem evidence digest is invalid")
            if type(evidence.get("reply_chars")) is not int or evidence["reply_chars"] <= 0:
                raise SessionOpsError("CONFLICT", "WorkItem evidence reply length is invalid")
            archive_size = evidence.get("archive_size")
            archive_path = evidence.get("archive_path")
            if type(archive_size) is not int or archive_size <= 0 or not isinstance(archive_path, str):
                raise SessionOpsError("CONFLICT", "WorkItem archive reference is invalid")
            base_dir = os.path.abspath(os.fspath(api.base_dir))
            replies_dir = os.path.join(base_dir, "replies")
            archive_path = os.path.abspath(archive_path)
            if (
                os.path.dirname(archive_path) != replies_dir
                or not re.fullmatch(r"reply-[0-9a-f]{8}-[0-9]{6}(?:-[0-9]+)?\.md", os.path.basename(archive_path))
            ):
                raise SessionOpsError("CONFLICT", "WorkItem archive path is outside the trusted replies directory")
            directory_fd = archive_fd = None
            try:
                directory_fd = os.open(
                    replies_dir,
                    os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
                )
                directory_stat = os.fstat(directory_fd)
                if (
                    not stat.S_ISDIR(directory_stat.st_mode)
                    or directory_stat.st_uid != os.geteuid()
                    or stat.S_IMODE(directory_stat.st_mode) != 0o700
                ):
                    raise SessionOpsError("CONFLICT", "WorkItem archive directory is unsafe")
                archive_fd = os.open(
                    os.path.basename(archive_path),
                    os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                    dir_fd=directory_fd,
                )
                archive_stat = os.fstat(archive_fd)
                if (
                    not stat.S_ISREG(archive_stat.st_mode)
                    or archive_stat.st_uid != os.geteuid()
                    or archive_stat.st_nlink != 1
                    or stat.S_IMODE(archive_stat.st_mode) != 0o600
                    or archive_stat.st_size != archive_size
                    or archive_size > 32 * 1024 * 1024
                ):
                    raise SessionOpsError("CONFLICT", "WorkItem archive metadata is unsafe")
                archive_hash = hashlib.sha256()
                total = 0
                while True:
                    chunk = os.read(archive_fd, 1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > 32 * 1024 * 1024:
                        raise SessionOpsError("CONFLICT", "WorkItem archive exceeds the size limit")
                    archive_hash.update(chunk)
                if total != archive_size or archive_hash.hexdigest() != evidence["archive_sha256"]:
                    raise SessionOpsError("CONFLICT", "WorkItem archive digest does not match verified evidence")
            except OSError as exc:
                raise SessionOpsError("CONFLICT", "WorkItem archive could not be securely reopened") from exc
            finally:
                if archive_fd is not None:
                    os.close(archive_fd)
                if directory_fd is not None:
                    os.close(directory_fd)

            encoded = json.dumps(evidence, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            evidence_digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
            changed = conn.execute(
                "UPDATE chatgpt_work_item_submit_receipts SET state='EVIDENCE_DURABLE',"
                "evidence_json=?,evidence_sha256=?,archive_path=?,archive_sha256=?,"
                "archive_size=?,evidence_durable_at=? WHERE job_id=? AND attempt_id=? "
                "AND state=?",
                (
                    encoded,
                    evidence_digest,
                    archive_path,
                    evidence["archive_sha256"],
                    archive_size,
                    _now(),
                    job_id,
                    attempt_id,
                    receipt_state,
                ),
            ).rowcount
            if changed != 1:
                raise SessionOpsError("CONFLICT", "WorkItem evidence receipt changed concurrently")
            if lease_guard is not None and not lease_guard():
                raise SessionOpsError("OUTCOME_UNKNOWN", "stale reconciliation fencing token before evidence commit")
            conn.execute("COMMIT")
            return {"attempt_id": attempt_id, "job_id": job_id, "state": "EVIDENCE_DURABLE"}

    def _read_attempt_prompt(self, prompt_path):
        """Read a bounded regular prompt file from the private prompt directory."""
        directory_fd = None
        prompt_fd = None
        try:
            if not isinstance(prompt_path, str):
                raise ValueError("prompt path is not a string")
            candidate = Path(prompt_path)
            if (
                not candidate.is_absolute()
                or candidate.parent != self.prompt_dir
                or not re.fullmatch(r"[0-9a-f]{32}\.txt", candidate.name)
            ):
                raise ValueError("prompt path is outside the managed directory")
            directory_flags = (
                os.O_RDONLY
                | getattr(os, "O_DIRECTORY", 0)
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_CLOEXEC", 0)
            )
            directory_fd = os.open(self.prompt_dir, directory_flags)
            directory_info = os.fstat(directory_fd)
            if (
                not stat.S_ISDIR(directory_info.st_mode)
                or directory_info.st_uid != os.geteuid()
                or stat.S_IMODE(directory_info.st_mode) != 0o700
            ):
                raise ValueError("prompt directory is not private")
            file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
            prompt_fd = os.open(candidate.name, file_flags, dir_fd=directory_fd)
            os.close(directory_fd)
            directory_fd = None
            info = os.fstat(prompt_fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_size < 1
                or info.st_size > 131072
            ):
                raise ValueError("prompt file is not a bounded private regular file")
            raw = bytearray()
            while len(raw) <= 131072:
                chunk = os.read(prompt_fd, min(16384, 131073 - len(raw)))
                if not chunk:
                    break
                raw.extend(chunk)
            if len(raw) > 131072:
                raise ValueError("prompt file exceeds the byte limit")
            prompt = bytes(raw).decode("utf-8", errors="strict")
            if not prompt or len(prompt) > 32768:
                raise ValueError("prompt file has an invalid character length")
            return prompt
        except (OSError, TypeError, ValueError, UnicodeError) as exc:
            raise SessionOpsError("CONFLICT", "WorkItem Attempt prompt file is missing or invalid") from exc
        finally:
            if prompt_fd is not None:
                os.close(prompt_fd)
            if directory_fd is not None:
                os.close(directory_fd)

    def _claim_job(self, job_id):
        """Claim a job; WorkItem authority validation shares the claim transaction."""
        prompt_to_cleanup = None
        with self._db_lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            queued = conn.execute(
                "SELECT * FROM chatgpt_jobs WHERE job_id=? AND status='queued'",
                (job_id,),
            ).fetchone()
            if queued is None:
                conn.execute("COMMIT")
                return None

            if queued["operation"] == "session.send":
                send_attempt = conn.execute(
                    "SELECT state FROM chatgpt_session_send_attempts WHERE job_id=?",
                    (job_id,),
                ).fetchone()
                if send_attempt and send_attempt["state"] != "PREPARED":
                    # A previous worker crossed the durable dispatch boundary.
                    # Never let queued-job recovery issue another POST.
                    conn.execute(
                        "UPDATE chatgpt_session_send_attempts SET state='OUTCOME_UNKNOWN',updated_at=? "
                        "WHERE job_id=? AND state IN ('DISPATCH_ARMED','SUBMITTED')",
                        (_now(), job_id),
                    )
                    conn.execute(
                        "UPDATE chatgpt_session_send_attempts SET state='RECONCILIATION_BLOCKED',updated_at=? "
                        "WHERE job_id=? AND state='OUTCOME_UNKNOWN'",
                        (_now(), job_id),
                    )
                    conn.execute(
                        "UPDATE chatgpt_jobs SET status='failed',outcome_unknown=1,completed_at=?,error_json=? "
                        "WHERE job_id=? AND status='queued'",
                        (_now(), json.dumps({"code":"RECONCILIATION_BLOCKED","retryable":False}), job_id),
                    )
                    conn.execute("COMMIT")
                    return None
                if send_attempt is None:
                    conn.execute(
                        "INSERT INTO chatgpt_session_send_attempts(job_id,attempt_id,idempotency_key,state,created_at,updated_at) "
                        "VALUES(?,?,?,'PREPARED',?,?)",
                        (job_id, "ssa_" + uuid.uuid4().hex, queued["idempotency_key"], _now(), _now()),
                    )

            attempt_context = None
            if queued["operation"] == "work_item.submit.v1":
                receipt_state = conn.execute(
                    "SELECT state,submitted_at,http_status,user_message_id "
                    "FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
                    (job_id,),
                ).fetchone()
                if receipt_state and receipt_state["state"] == "EVIDENCE_DURABLE":
                    # Evidence is already durable. This is a finalize-only
                    # recovery state; never send the prompt again.
                    conn.execute(
                        "UPDATE chatgpt_jobs SET status='failed',error_json=?,"
                        "outcome_unknown=0,completed_at=? WHERE job_id=? AND status='queued'",
                        (json.dumps({"code": "FINALIZATION_PENDING", "retryable": True}), _now(), job_id),
                    )
                    conn.execute("COMMIT")
                    self._notify_events_dispatcher()
                    self._executor.submit(self._finalize_work_item_job, job_id)
                    return None
                try:
                    # This checks Attempt ↔ Job ↔ WorkItem ↔ owner ↔ session,
                    # plus the exact prompt bytes and digest, while the same
                    # IMMEDIATE transaction excludes finish/pause/admission.
                    allow_accepted_reconcile = bool(
                        receipt_state
                        and receipt_state["state"] in ("POST_STARTED", "OUTCOME_UNKNOWN")
                        and receipt_state["submitted_at"]
                        and receipt_state["http_status"] == 200
                        and receipt_state["user_message_id"]
                    )
                    attempt_context = self._work_item_attempt_context(
                        conn, job_id, allow_post_started=allow_accepted_reconcile
                    )
                except SessionOpsError as exc:
                    # Receipt state distinguishes pre-POST validation failure
                    # from an already-started remote side effect. Preserve the
                    # prompt and block WorkItem finish when the outcome is unknown.
                    unknown = exc.code == "OUTCOME_UNKNOWN"
                    prompt_to_cleanup = None if unknown else queued["prompt_path"]
                    conn.execute(
                        "UPDATE chatgpt_jobs SET status='failed',error_json=?,"
                        "outcome_unknown=?,completed_at=? "
                        "WHERE job_id=? AND status='queued'",
                        (json.dumps({"code": exc.code, "retryable": False}),
                         int(unknown), _now(), job_id),
                    )
                    conn.execute("COMMIT")
                    self._notify_events_dispatcher()
                    row = None
                else:
                    row = None
            else:
                row = None

            if queued["operation"] != "work_item.submit.v1" or attempt_context is not None:
                claimed = conn.execute(
                    "UPDATE chatgpt_jobs SET status='running',phase='submitting',started_at=? WHERE job_id=? AND status='queued'",
                    (_now(), job_id),
                )
                if claimed.rowcount != 1:
                    conn.execute("COMMIT")
                    return None
                row = conn.execute(
                    "SELECT * FROM chatgpt_jobs WHERE job_id=? AND status='running'",
                    (job_id,),
                ).fetchone()
                conn.execute("COMMIT")
                if attempt_context is not None:
                    claimed_row = dict(row)
                    claimed_row["_work_item_attempt"] = attempt_context
                    return claimed_row
                return row
        if prompt_to_cleanup:
            if self._cleanup_prompt_file(prompt_to_cleanup):
                with self._db_lock, self._connect() as conn:
                    conn.execute(
                        "UPDATE chatgpt_jobs SET prompt_path=NULL WHERE job_id=? AND prompt_path=?",
                        (job_id, prompt_to_cleanup),
                    )
        return None

    def _cleanup_prompt_file(self, prompt_path):
        """Remove only canonical prompt files owned by this client's private directory."""
        if not isinstance(prompt_path, str) or not prompt_path:
            return False
        candidate = Path(prompt_path)
        if candidate.parent != self.prompt_dir or not re.fullmatch(r"[0-9a-f]{32}\.txt", candidate.name):
            # A path outside the private namespace is untrusted metadata, not
            # a file this client owns. Clear that stale/tampered reference
            # without ever attempting to unlink its target.
            return True
        directory_fd = None
        try:
            directory_fd = os.open(
                str(self.prompt_dir),
                os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
            )
            directory_stat = os.fstat(directory_fd)
            if (
                not stat.S_ISDIR(directory_stat.st_mode)
                or directory_stat.st_uid != os.geteuid()
                or stat.S_IMODE(directory_stat.st_mode) != 0o700
            ):
                return
            os.unlink(candidate.name, dir_fd=directory_fd)
        except FileNotFoundError:
            return True
        except OSError:
            # Never fall back to path-based unlink when directory validation fails.
            return False
        finally:
            if directory_fd is not None:
                os.close(directory_fd)
        return True
    def _execute_job(self, job_id, claim_retry=0):
        active_lock = getattr(self, "_active_job_workers_lock", None)
        if active_lock is None:
            active_lock = threading.RLock()
            self._active_job_workers_lock = active_lock
        with active_lock:
            active_workers = getattr(self, "_active_job_workers", None)
            if active_workers is None:
                active_workers = set()
                self._active_job_workers = active_workers
            active_workers.add(job_id)
        try:
            try:
                row = self._claim_job(job_id)
            except sqlite3.OperationalError as exc:
                message = str(exc).lower()
                if "locked" not in message and "busy" not in message:
                    raise
                retry_delays = (0.05, 0.1, 0.2)
                if claim_retry < len(retry_delays):
                    with active_lock:
                        active_workers.discard(job_id)
                    time.sleep(retry_delays[claim_retry])
                    self._executor.submit(
                        self._execute_job, job_id, claim_retry + 1
                    )
                else:
                    with active_lock:
                        active_workers.discard(job_id)
                return
            except Exception:
                with active_lock:
                    active_workers.discard(job_id)
                raise

            if row is None:
                with active_lock:
                    active_workers.discard(job_id)
                return
        except BaseException:
            with active_lock:
                active_workers.discard(job_id)
            raise
        t_start = time.monotonic()
        operation = row["operation"]
        requested_account = row["requested_account"] or "auto"
        conv_id = row["conversation_id"]
        logger.info(
            "chatgpt_job_started job_id=%s op=%s requested_account=%s conv_id=%s",
            job_id, operation, requested_account, conv_id or "-",
        )
        try:
            if row["operation"] == "work_item.submit.v1":
                # The authenticated private v1 work_item.submit MCP admission
                # tool is registered in mcp_server and reaches this worker only
                # after durable Attempt admission. Production activation remains gated.
                result = self._run_work_item_submit(row)
            elif row["operation"] == "session.create":
                with self._connect() as conn:
                    create_receipt = conn.execute(
                        "SELECT state,submitted_at,http_status,user_message_id "
                        "FROM chatgpt_session_create_receipts WHERE job_id=? AND attempt_id=?",
                        (job_id, row["active_attempt_id"]),
                    ).fetchone()
                if (
                    create_receipt
                    and create_receipt["state"] in ("SUBMITTED", "OUTCOME_UNKNOWN")
                    and create_receipt["submitted_at"]
                    and create_receipt["http_status"] == 200
                    and create_receipt["user_message_id"]
                ):
                    result = self._reconcile_session_create(row)
                else:
                    result = self._run_operation(row)
            else:
                result = self._run_operation(row)
            if row["operation"] in ("work_item.submit.v1", "session.create") and isinstance(result, dict) and result.get("_reconcile_pending"):
                # The HTTP-200 checkpoint and pending reconciliation row were
                # committed in the response-header callback. Release this
                # submit worker now; a separate GET-only worker owns the rest.
                self._harvest_wakeup.set()
                return
            if row["operation"] == "session.send":
                with self._connect() as conn:
                    attempt = conn.execute(
                        "SELECT state FROM chatgpt_session_send_attempts WHERE job_id=?", (job_id,)
                    ).fetchone()
                if attempt and attempt["state"] == "DISPATCH_ARMED":
                    self._set_session_send_attempt_state(
                        job_id, "SUBMITTED" if isinstance(result, dict) and result.get("_harvest_pending") else "FINALIZED"
                    )
            if row["operation"] == "work_item.submit.v1":
                # The WorkItem finalizer owns the only success commit. The
                # generic worker must never publish a second, non-atomic one.
                with self._connect() as conn:
                    state = conn.execute(
                        "SELECT status FROM chatgpt_jobs WHERE job_id=?",
                        (job_id,),
                    ).fetchone()
                if state is None or state["status"] not in ("succeeded", "failed"):
                    raise SessionOpsError("FINALIZATION_PENDING", "WorkItem finalizer did not commit a terminal Job")
            elif isinstance(result, dict) and result.get("_harvest_pending"):
                ack_conv_id = result["conversation_id"]
                ack_account = result["account"]
                now_ts = _now()
                now_epoch = time.time()
                cooldown_until = self._get_harvest_cooldown_until(ack_account)
                if cooldown_until > now_epoch:
                    harvest_after = self._format_harvest_after(
                        cooldown_until + self._jitter_fn(0.5, 3.0)
                    )
                else:
                    initial_delay = self._get_harvest_initial_delay_seconds()
                    pacing_until = self._get_harvest_pacing_until(ack_account)
                    target_epoch = max(now_epoch + initial_delay, pacing_until)
                    if target_epoch > now_epoch:
                        if pacing_until > now_epoch + initial_delay:
                            target_epoch += self._jitter_fn(0.2, 1.0)
                        harvest_after = self._format_harvest_after(target_epoch)
                    else:
                        harvest_after = now_ts
                if result.get("_transient_retry"):
                    with self._db_lock, self._connect() as conn:
                        cur = conn.execute(
                            """UPDATE chatgpt_jobs
                               SET phase='harvesting',
                                   conversation_id=COALESCE(?, conversation_id),
                                   resolved_account=?,
                                   submitted_at=?,
                                   harvest_after=?,
                                   harvest_attempts=COALESCE(harvest_attempts, 0) + 1
                               WHERE job_id=?
                                 AND status='running'
                                 AND COALESCE(harvest_attempts, 0) < ?""",
                            (
                                ack_conv_id,
                                ack_account,
                                now_ts,
                                harvest_after,
                                job_id,
                                CHATGPT_CREATE_RECONCILE_TRANSIENT_MAX_ATTEMPTS,
                            ),
                        )
                    if cur.rowcount == 0:
                        self._record_job_failure_with_busy_retry(
                            job_id,
                            "OUTCOME_UNKNOWN",
                            unknown=True,
                            retryable=False,
                            attempt_id=(
                                row["active_attempt_id"]
                                if row["operation"] == "session.create"
                                else None
                            ),
                        )
                        for notify in (
                            self._notify_events_dispatcher,
                            self._notify_job_waiters,
                        ):
                            try:
                                notify()
                            except Exception:
                                logger.exception(
                                    "chatgpt_harvest_notify_error job_id=%s",
                                    job_id,
                                )
                        return
                else:
                    with self._db_lock, self._connect() as conn:
                        conn.execute(
                            """UPDATE chatgpt_jobs
                               SET phase='harvesting',
                                   conversation_id=COALESCE(?, conversation_id),
                                   resolved_account=?,
                                   submitted_at=?,
                                   harvest_after=?
                               WHERE job_id=? AND status='running'""",
                            (ack_conv_id, ack_account, now_ts, harvest_after, job_id),
                        )
                self._harvest_wakeup.set()
                logger.info(
                    "chatgpt_job_submitted_for_harvest job_id=%s op=%s account=%s conv_id=%s",
                    job_id, row["operation"], ack_account, ack_conv_id,
                )
            else:
                harvest_reply = result.pop("_harvest_reply", None) if isinstance(result, dict) else None
                with self._db_lock, self._connect() as conn:
                    term_at = _now()
                    cur = conn.execute("UPDATE chatgpt_jobs SET status='succeeded',phase='completed',conversation_id=COALESCE(?,conversation_id),resolved_account=?,result_json=?,completed_at=? WHERE job_id=? AND status='running' AND (operation!='session.create' OR active_attempt_id=?)", (result.get("conversation_id"), result.get("account"), json.dumps(result), term_at, job_id, row["active_attempt_id"]))
                if cur.rowcount == 1 and isinstance(harvest_reply, str):
                    try:
                        self._persist_harvest_memory(row, harvest_reply, captured_at=term_at)
                    except Exception:
                        logger.exception("chatgpt_sync_harvest_memory_persist_error job_id=%s", job_id)
                logger.info(
                    "chatgpt_job_succeeded job_id=%s op=%s account=%s conv_id=%s",
                    job_id, row["operation"], result.get("account") or "-", result.get("conversation_id") or row["conversation_id"] or "-",
                )
        except SessionOpsError as exc:
            if row["operation"] == "session.send":
                with self._connect() as conn:
                    attempt = conn.execute(
                        "SELECT state FROM chatgpt_session_send_attempts WHERE job_id=?", (job_id,)
                    ).fetchone()
                if attempt and attempt["state"] in ("PREPARED", "DISPATCH_ARMED"):
                    next_state = "NOT_SUBMITTED" if attempt["state"] == "PREPARED" else "OUTCOME_UNKNOWN"
                    try:
                        self._set_session_send_attempt_state(job_id, next_state)
                    except Exception:
                        logger.error("session_send_attempt_checkpoint_failure job_id=%s", job_id)
            logger.warning("chatgpt_job_failed job_id=%s op=%s code=%s retryable=%s", job_id, row["operation"], exc.code, exc.retryable)
            self._record_job_failure_with_busy_retry(
                job_id,
                exc.code,
                unknown=(exc.code == "OUTCOME_UNKNOWN"),
                retryable=exc.retryable,
                attempt_id=row["active_attempt_id"] if row["operation"] == "session.create" else None,
            )
        except Exception as exc:
            if row["operation"] == "session.send":
                try:
                    with self._connect() as conn:
                        attempt = conn.execute(
                            "SELECT state FROM chatgpt_session_send_attempts WHERE job_id=?", (job_id,)
                        ).fetchone()
                    if attempt and attempt["state"] in ("PREPARED", "DISPATCH_ARMED"):
                        self._set_session_send_attempt_state(job_id, "NOT_SUBMITTED" if attempt["state"] == "PREPARED" else "OUTCOME_UNKNOWN")
                except Exception:
                    logger.error("session_send_attempt_checkpoint_failure job_id=%s", job_id)
            logger.exception("chatgpt_job_crashed job_id=%s op=%s exc_type=%s", job_id, row["operation"], type(exc).__name__)
            self._record_job_failure_with_busy_retry(job_id, "OUTCOME_UNKNOWN", unknown=True, attempt_id=row["active_attempt_id"] if row["operation"] == "session.create" else None)
        finally:
            # Job terminal triggers insert into event_outbox inside the Job
            # transaction. This hint is emitted only after the terminal
            # operation/failure helper has returned and committed; the
            # periodic scan remains the durable recovery mechanism.
            self._notify_events_dispatcher()
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT j.prompt_path,j.operation,r.state AS receipt_state,"
                    "r.submitted_at,r.http_status,r.user_message_id,"
                    "c.state AS create_receipt_state,c.submitted_at AS create_submitted_at,"
                    "c.http_status AS create_http_status,c.user_message_id AS create_user_message_id "
                    "FROM chatgpt_jobs j LEFT JOIN chatgpt_work_item_submit_receipts r "
                    "ON r.job_id=j.job_id LEFT JOIN chatgpt_session_create_receipts c "
                    "ON c.job_id=j.job_id AND c.attempt_id=j.active_attempt_id WHERE j.job_id=?",
                    (job_id,),
                ).fetchone()
            accepted_recovery_pending = bool(
                row and (
                    (
                        row["operation"] == "work_item.submit.v1"
                        and row["receipt_state"] in ("POST_STARTED", "OUTCOME_UNKNOWN")
                        and row["submitted_at"] and row["http_status"] == 200
                        and row["user_message_id"]
                    ) or (
                        row["operation"] == "session.create"
                        and row["create_receipt_state"] in ("SUBMITTED", "OUTCOME_UNKNOWN")
                        and row["create_submitted_at"] and row["create_http_status"] == 200
                        and row["create_user_message_id"]
                    )
                )
            )
            # The exact prompt is part of the recovery proof. Keep its private
            # file while an accepted remote POST is awaiting GET-only recovery;
            # deleting it here would make the next startup unable to verify the
            # original Attempt and would strand the receipt as OUTCOME_UNKNOWN.
            if (
                row
                and row["prompt_path"]
                and not accepted_recovery_pending
                and self._cleanup_prompt_file(row["prompt_path"])
            ):
                with self._connect() as conn:
                    conn.execute(
                        "UPDATE chatgpt_jobs SET prompt_path=NULL WHERE job_id=? AND prompt_path=?",
                        (job_id, row["prompt_path"]),
                    )
            active_lock = getattr(self, "_active_job_workers_lock", None)
            if active_lock is not None:
                with active_lock:
                    getattr(self, "_active_job_workers", set()).discard(job_id)
            self._notify_job_waiters()

    def _record_job_failure(self, job_id, code, *, unknown, retryable=False, attempt_id=None, pre_commit_guard=None, reconciliation_lease=None, reconciliation_attempts=None, reconciliation_error=None):
        """Commit Job failure and WorkItem receipt outcome in one transaction."""
        with self._db_lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if reconciliation_lease is not None:
                lease = reconciliation_lease
                lease_row = conn.execute("SELECT 1 FROM chatgpt_reconcile_leases WHERE account_id=? AND lease_holder=? AND fencing_token=? AND expires_at>?",
                                         (lease.account_id, lease.holder, lease.fencing_token, _now())).fetchone()
                claim_row = conn.execute("SELECT 1 FROM chatgpt_job_reconciliations WHERE job_id=? AND account_id=? AND state='leased' AND lease_holder=? AND lease_fencing_token=?",
                                         (job_id, lease.account_id, lease.holder, lease.fencing_token)).fetchone()
                if not lease_row or not claim_row:
                    raise SessionOpsError("OUTCOME_UNKNOWN", "stale reconciliation fencing token before failure finalization")
            if pre_commit_guard is not None and not pre_commit_guard():
                raise SessionOpsError("OUTCOME_UNKNOWN", "stale reconciliation fencing token before failure finalization")
            job = conn.execute(
                "SELECT tenant_id,principal_id,operation,status,outcome_unknown,active_attempt_id,conversation_id,resolved_account FROM chatgpt_jobs WHERE job_id=?",
                (job_id,),
            ).fetchone()
            if job is None or job["status"] != "running" or (job["operation"] == "session.create" and attempt_id is not None and job["active_attempt_id"] != attempt_id):
                # Idempotent crash repair for a legacy split commit: if the Job
                # was already failed/unknown, finish its matching reconciliation
                # row under the same current fence instead of leaving it leased.
                if reconciliation_lease is not None and job is not None and job["status"] == "failed" and bool(job["outcome_unknown"]) and job["operation"] in ("session.create", "work_item.submit.v1"):
                    changed_reconcile = conn.execute(
                        "UPDATE chatgpt_job_reconciliations SET state='outcome_unknown',probe_attempts=COALESCE(?,probe_attempts),last_error=?,lease_holder=NULL,lease_fencing_token=NULL,updated_at=? "
                        "WHERE job_id=? AND account_id=? AND state='leased' AND lease_holder=? AND lease_fencing_token=?",
                        (reconciliation_attempts, (reconciliation_error or code)[:240], _now(), job_id, reconciliation_lease.account_id, reconciliation_lease.holder, reconciliation_lease.fencing_token),
                    )
                    if changed_reconcile.rowcount == 1:
                        conn.execute("COMMIT")
                        return
                conn.execute("COMMIT")
                return
            expected_attempt = attempt_id or job["active_attempt_id"]
            outcome_unknown = bool(unknown)
            final_code = code
            final_retryable = bool(retryable)
            if job["operation"] == "session.create":
                receipt = conn.execute(
                    "SELECT state FROM chatgpt_session_create_receipts WHERE job_id=? AND attempt_id=?",
                    (job_id, expected_attempt),
                ).fetchone()
                state = receipt["state"] if receipt else None
                if state == "PREPARED":
                    conn.execute(
                        "UPDATE chatgpt_session_create_receipts SET state='NOT_SUBMITTED' WHERE job_id=? AND attempt_id=? AND state='PREPARED'",
                        (job_id, expected_attempt),
                    )
                    final_code = "NOT_SUBMITTED" if final_code == "OUTCOME_UNKNOWN" else final_code
                    outcome_unknown = False
                    # PREPARED proves that the durable before_post boundary was
                    # never crossed. Preserve the caller's authoritative
                    # pre-submit retry classification (e.g. requirements 5xx/429).
                elif state in ("POST_STARTED", "SUBMITTED", "OUTCOME_UNKNOWN"):
                    conn.execute(
                        "UPDATE chatgpt_session_create_receipts SET state='OUTCOME_UNKNOWN' "
                        "WHERE job_id=? AND attempt_id=? AND state IN ('POST_STARTED','SUBMITTED')",
                        (job_id, expected_attempt),
                    )
                    final_code = "OUTCOME_UNKNOWN"
                    outcome_unknown = True
                    final_retryable = False
            if job["operation"] == "work_item.submit.v1":
                receipt = conn.execute(
                    "SELECT state FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
                    (job_id,),
                ).fetchone()
                state = receipt["state"] if receipt else None
                if state == "EVIDENCE_DURABLE":
                    final_code = "FINALIZATION_PENDING"
                    outcome_unknown = False
                    # The remote side effect and its evidence are durable; only
                    # local finalization remains and is safe to retry.
                    final_retryable = True
                elif state in ("PREPARED", "POST_STARTED"):
                    # The durable checkpoint is the side-effect boundary.
                    # Never trust a caller-provided `unknown=False` to downgrade
                    # a post-started Attempt; only PREPARED is intrinsically safe
                    # to classify as NOT_SUBMITTED here.
                    next_state = "OUTCOME_UNKNOWN" if state == "POST_STARTED" else "NOT_SUBMITTED"
                    conn.execute(
                        "UPDATE chatgpt_work_item_submit_receipts SET state=? "
                        "WHERE job_id=? AND state=?",
                        (next_state, job_id, state),
                    )
                    if next_state == "OUTCOME_UNKNOWN":
                        if code != "COOLDOWN_PERSISTENCE_FAILED":
                            final_code = "OUTCOME_UNKNOWN"
                        outcome_unknown = True
                        final_retryable = False
                    else:
                        if final_code == "OUTCOME_UNKNOWN":
                            final_code = "NOT_SUBMITTED"
                        outcome_unknown = False
                elif state == "OUTCOME_UNKNOWN":
                    if code != "COOLDOWN_PERSISTENCE_FAILED":
                        final_code = "OUTCOME_UNKNOWN"
                    outcome_unknown = True
                    final_retryable = False
                elif state == "NOT_SUBMITTED":
                    if final_code == "OUTCOME_UNKNOWN":
                        final_code = "NOT_SUBMITTED"
                    outcome_unknown = False
                elif state in ("FINALIZED", "REJECTED"):
                    conn.execute("COMMIT")
                    return
                else:
                    final_code = "OUTCOME_UNKNOWN"
                    outcome_unknown = True
                    final_retryable = False
            final_retryable = bool(final_retryable and not outcome_unknown)
            fail_at = _now()
            cur = conn.execute(
                "UPDATE chatgpt_jobs SET status='failed',phase='completed',error_json=?,outcome_unknown=?,completed_at=? "
                "WHERE job_id=? AND status='running'",
                (json.dumps({"code": final_code, "retryable": final_retryable}), int(outcome_unknown), fail_at, job_id),
            )
            if reconciliation_lease is not None and outcome_unknown:
                lease = reconciliation_lease
                changed_reconcile = conn.execute(
                    "UPDATE chatgpt_job_reconciliations SET state='outcome_unknown',probe_attempts=COALESCE(?,probe_attempts),last_error=?,lease_holder=NULL,lease_fencing_token=NULL,updated_at=? "
                    "WHERE job_id=? AND account_id=? AND state='leased' AND lease_holder=? AND lease_fencing_token=?",
                    (reconciliation_attempts, (reconciliation_error or code)[:240], fail_at, job_id, lease.account_id, lease.holder, lease.fencing_token),
                )
                if changed_reconcile.rowcount != 1:
                    raise SessionOpsError("OUTCOME_UNKNOWN", "reconciliation claim changed during failure finalization")
            if pre_commit_guard is not None and not pre_commit_guard():
                raise SessionOpsError("OUTCOME_UNKNOWN", "stale reconciliation fencing token before failure commit")
            conn.execute("COMMIT")
            if cur.rowcount == 1:
                self._notify_job_waiters()

    def _record_job_failure_with_busy_retry(
        self, job_id, code, *, unknown, retryable=False, attempt_id=None, pre_commit_guard=None,
        reconciliation_lease=None, reconciliation_attempts=None, reconciliation_error=None
    ):
        """Retry a terminal failure transaction on transient SQLite contention."""
        delays = (0.025, 0.05, 0.1, 0.2, 0.4)
        for attempt in range(len(delays) + 1):
            try:
                return self._record_job_failure(
                    job_id,
                    code,
                    unknown=unknown,
                    retryable=retryable,
                    attempt_id=attempt_id,
                    pre_commit_guard=pre_commit_guard,
                    reconciliation_lease=reconciliation_lease,
                    reconciliation_attempts=reconciliation_attempts,
                    reconciliation_error=reconciliation_error,
                )
            except sqlite3.OperationalError as exc:
                message = str(exc).lower()
                if "locked" not in message and "busy" not in message:
                    raise
                if attempt == len(delays):
                    raise
                time.sleep(delays[attempt])

    def _sweep_stuck_submitting_jobs(self, now_epoch=None):
        """Recover stale submitting jobs, preserving receipt uncertainty."""
        active_lock = getattr(self, "_active_job_workers_lock", None)
        if active_lock is None:
            active_lock = threading.RLock()
            self._active_job_workers_lock = active_lock

        if not hasattr(self, "_active_job_workers"):
            self._active_job_workers = set()

        timeout = max(
            1.0,
            float(getattr(self, "submitting_timeout_seconds", 180.0)),
        )
        cutoff_epoch = (
            float(now_epoch) if now_epoch is not None else time.time()
        ) - timeout
        cutoff = datetime.fromtimestamp(
            cutoff_epoch, tz=timezone.utc
        ).strftime("%Y-%m-%dT%H:%M:%SZ")

        delays = (0.025, 0.05, 0.1, 0.2, 0.4)
        rows = None

        for attempt in range(len(delays) + 1):
            try:
                with self._db_lock, self._connect() as conn:
                    rows = conn.execute(
                        """SELECT job_id, operation, active_attempt_id
                           FROM chatgpt_jobs
                           WHERE status='running' AND phase='submitting'
                             AND started_at IS NOT NULL AND started_at <= ?
                           ORDER BY started_at ASC""",
                        (cutoff,),
                    ).fetchall()
                break
            except sqlite3.OperationalError as exc:
                message = str(exc).lower()
                if "locked" not in message and "busy" not in message:
                    raise
                if attempt >= len(delays):
                    logger.warning("chatgpt_stuck_job_sweep_busy")
                    return 0
                time.sleep(delays[attempt])

        recovered = 0
        for row in rows or []:
            job_id = row["job_id"]
            with active_lock:
                if job_id in getattr(self, "_active_job_workers", set()):
                    continue
                is_session_create = row["operation"] == "session.create"
                try:
                    self._record_job_failure_with_busy_retry(
                        job_id,
                        (
                            "DEPENDENCY_UNAVAILABLE"
                            if is_session_create
                            else "OUTCOME_UNKNOWN"
                        ),
                        unknown=not is_session_create,
                        retryable=is_session_create,
                        attempt_id=(
                            row["active_attempt_id"]
                            if is_session_create
                            else None
                        ),
                    )
                    recovered += 1
                except sqlite3.OperationalError:
                    logger.warning(
                        "chatgpt_stuck_job_recovery_busy job_id=%s",
                        job_id,
                    )
        return recovered

    def _run_work_item_submit(self, row):
        """Private Attempt-aware worker: CLI → durable receipt → atomic finalization.

        It is reachable only through internal WorkItem worker dispatch after
        the public MCP tool has authenticated and persisted the Attempt/Job.
        """
        context = row.get("_work_item_attempt") if isinstance(row, dict) else None
        if not isinstance(context, dict):
            raise SessionOpsError("CONFLICT", "claimed WorkItem Attempt context is missing")
        api = self._cli.ChatGPTAPI(account=context["account"])
        try:
            try:
                if context["submitted_at"] is not None:
                    if context["http_status"] != 200 or not context["user_message_id"]:
                        raise SessionOpsError(
                            "OUTCOME_UNKNOWN",
                            "accepted WorkItem checkpoint is incomplete; refusing another POST",
                        )
                    evidence = self._reconcile_work_item_submit_get(
                        api, context, row
                    )
                else:
                    # Allocate the stable message identity before invoking the
                    # callback. Modern CLI passes it to before_post(user_id);
                    # legacy/test adapters may invoke before_post() without an
                    # argument, but must still commit the same POST_STARTED id.
                    if not context.get("user_message_id"):
                        context["user_message_id"] = str(uuid.uuid4())
                    api.last_user_message_id = context["user_message_id"]
                    try:
                        evidence = self._cli.execute_work_item_submit(
                            api,
                            context["attempt_id"],
                            context["work_item_id"],
                            context["conversation_id"],
                            context["session_link_id"],
                            row["prompt_path"],
                            context["_prompt_text"],
                            before_post=lambda user_message_id=None: self.mark_work_item_submit_post_started(
                                row["job_id"],
                                context["attempt_id"],
                                user_message_id or context["user_message_id"],
                            ),
                            on_submitted=lambda user_message_id, status, _headers: self.mark_work_item_submit_submitted(
                                row["job_id"],
                                context["attempt_id"],
                                user_message_id,
                                status,
                            ),
                            return_after_submitted=True,
                        )
                    except Exception:
                        # A transport/SSE failure after the HTTP 200 callback is
                        # not a reason to abandon collection or ever POST again.
                        # Re-read the durable checkpoint and switch to GET-only
                        # reconciliation in this same collector if acceptance
                        # was committed before the failure.
                        with self._connect() as conn:
                            accepted = conn.execute(
                                "SELECT user_message_id,submitted_at,http_status "
                                "FROM chatgpt_work_item_submit_receipts "
                                "WHERE job_id=? AND attempt_id=? "
                                "AND state IN ('POST_STARTED','OUTCOME_UNKNOWN')",
                                (row["job_id"], context["attempt_id"]),
                            ).fetchone()
                        if not accepted or not accepted["submitted_at"]:
                            raise
                        context["user_message_id"] = accepted["user_message_id"]
                        context["submitted_at"] = accepted["submitted_at"]
                        context["http_status"] = accepted["http_status"]
                        # Collector-error recovery is another GET-only entrypoint.
                        evidence = self._reconcile_work_item_submit_get(
                            api, context, row
                        )
                if isinstance(evidence, dict) and evidence.get("_reconcile_pending"):
                    return evidence
            except Exception as exc:
                if getattr(exc, "status", None) == 401:
                    self._mark_account_auth_unavailable(
                        context["account"],
                        "WorkItem upstream HTTP 401; credentials rejected",
                    )
                if context["submitted_at"] is not None:
                    if getattr(exc, "status", None) == 429:
                        retry_after = getattr(api, "_retry_after", None)
                        try:
                            cooldown_seconds = (
                                retry_after(60, getattr(api, "last_body", None))
                                if callable(retry_after)
                                else self._cli.COOLDOWN_429
                            )
                        except Exception:
                            cooldown_seconds = self._cli.COOLDOWN_429
                        try:
                            cooldown_seconds = float(cooldown_seconds)
                        except (TypeError, ValueError, OverflowError):
                            cooldown_seconds = float(self._cli.COOLDOWN_429)
                        cooldown_seconds = max(5.0, min(cooldown_seconds, 3600.0))
                        # This only cools the pinned account; accepted recovery
                        # remains GET-only and never falls back to a new POST.
                        cooldown_persisted = self._cooldown_bound_account_after_429(
                            context["account"],
                            cooldown_seconds=cooldown_seconds,
                        )
                        if not cooldown_persisted:
                            raise SessionOpsError(
                                "COOLDOWN_PERSISTENCE_FAILED",
                                "Reconciliation GET returned HTTP 429; pinned-account cooldown persistence failed and the account was quarantined; accepted POST remains unreconciled and must not be resent",
                                retryable=False,
                            ) from exc
                        raise SessionOpsError(
                            "OUTCOME_UNKNOWN",
                            "Reconciliation GET returned HTTP 429; pinned-account cooldown was recorded; accepted POST remains unreconciled and must not be resent",
                            retryable=False,
                        ) from exc
                    raise SessionOpsError(
                        "OUTCOME_UNKNOWN",
                        "ChatGPT accepted this WorkItem POST, but read-only reconciliation did not complete; no resend was attempted",
                    ) from exc
                code = getattr(exc, "code", None)
                if getattr(exc, "status", None) == 429:
                    retry_after = getattr(api, "_retry_after", None)
                    try:
                        cooldown_seconds = (
                            retry_after(60, getattr(api, "last_body", None))
                            if callable(retry_after)
                            else self._cli.COOLDOWN_429
                        )
                    except Exception:
                        # A malformed/missing Retry-After must never prevent
                        # the authoritative 429 from cooling the pinned account.
                        cooldown_seconds = self._cli.COOLDOWN_429
                    try:
                        cooldown_seconds = float(cooldown_seconds)
                    except (TypeError, ValueError, OverflowError):
                        cooldown_seconds = float(self._cli.COOLDOWN_429)
                    cooldown_seconds = max(5.0, min(cooldown_seconds, 3600.0))
                    cooldown_persisted = self._cooldown_bound_account_after_429(
                        context["account"],
                        cooldown_seconds=cooldown_seconds,
                    )
                    detail = (
                        "WorkItem HTTP 429; pinned account cooldown recorded"
                        if cooldown_persisted
                        else "WorkItem HTTP 429; pinned account quarantined because cooldown persistence failed"
                    )
                    if code == "NOT_SUBMITTED":
                        raise SessionOpsError(
                            "RESOURCE_EXHAUSTED",
                            detail,
                            retryable=cooldown_persisted,
                        ) from exc
                    raise SessionOpsError(
                        "OUTCOME_UNKNOWN",
                        detail + "; conversation POST may have been accepted",
                    ) from exc
                if code == "NOT_SUBMITTED":
                    status = getattr(exc, "status", None)
                    if status in (0, 502, 503, 504):
                        raise SessionOpsError(
                            "DEPENDENCY_UNAVAILABLE",
                            "WorkItem requirements/proxy preflight failed before conversation POST",
                            retryable=True,
                        ) from exc
                if code not in ("NOT_SUBMITTED", "OUTCOME_UNKNOWN"):
                    code = "OUTCOME_UNKNOWN"
                raise SessionOpsError(
                    code,
                    "WorkItem CLI submission did not produce verified evidence",
                ) from exc

            # The CLI has returned verified SUBMITTED evidence. From this
            # point onward, *any* local validation/archive/SQLite failure is
            # ambiguous with respect to the remote side effect. Never let a
            # local CONFLICT downgrade POST_STARTED to NOT_SUBMITTED.
            try:
                self.persist_work_item_submit_evidence(
                    row["job_id"], context["attempt_id"], api, evidence
                )
            except Exception as exc:
                raise SessionOpsError(
                    "OUTCOME_UNKNOWN",
                    "remote WorkItem send returned evidence but local evidence persistence failed",
                ) from exc
            finalized = self._finalize_work_item_job(row["job_id"])
            if finalized is None:
                raise SessionOpsError(
                    "FINALIZATION_PENDING",
                    "verified WorkItem evidence is durable; only local finalization may be retried",
                    retryable=True,
                )
            return finalized
        finally:
            session = getattr(api, "session", None)
            close = getattr(session, "close", None)
            if callable(close):
                try:
                    close()
                except Exception as cleanup_exc:
                    # Cleanup must not replace a primary failure.
                    print(
                        "WARNING: WorkItem API session cleanup failed: %s: %s"
                        % (type(cleanup_exc).__name__, cleanup_exc),
                        file=sys.stderr,
                        flush=True,
                    )

    @staticmethod
    def _is_known_not_submitted(api, status):
        certainty = getattr(api, "last_send_certainty", None)
        if certainty == "NOT_SUBMITTED":
            return True
        # Compatibility with adapters predating certainty tracking.
        return certainty is None and status in (400, 401, 403, 404, 413, 422, 429)

    @staticmethod
    def _known_send_failure(api, status):
        stage = getattr(api, "last_send_stage", None)
        if stage == "requirements":
            return ChatGPTDirectClient._requirements_failure(api)
        if status == 413:
            return SessionOpsError("RESOURCE_EXHAUSTED", "ChatGPT rejected the conversation POST with HTTP 413; no conversation was created")
        if status == 429:
            return SessionOpsError("RESOURCE_EXHAUSTED", "ChatGPT rate-limited the conversation POST before accepting it", retryable=True)
        if status == 401:
            return SessionOpsError("UNAUTHENTICATED", "ChatGPT rejected the conversation POST authentication")
        if status == 403:
            return SessionOpsError("PERMISSION_DENIED", "ChatGPT rejected the conversation POST")
        if status in (400, 422):
            return SessionOpsError("INVALID_ARGUMENT", "ChatGPT rejected the conversation payload with HTTP %s" % status)
        if status == 404:
            return SessionOpsError("NOT_FOUND", "ChatGPT conversation endpoint returned HTTP 404")
        return SessionOpsError("DEPENDENCY_UNAVAILABLE", "ChatGPT request failed before submission at stage %s" % (stage or "unknown"), retryable=True)

    @staticmethod
    def _requirements_failure(api):
        # The WorkItem preflight adapter normalizes malformed 200-without-token
        # responses to last_failure_status=502 while retaining last_status for
        # the raw upstream response. Prefer the durable classified status.
        status = getattr(api, "last_failure_status", None)
        if not isinstance(status, int) or isinstance(status, bool):
            status = getattr(api, "last_status", 0)
        if status == 429:
            return SessionOpsError(
                "RESOURCE_EXHAUSTED",
                "ChatGPT requirements endpoint rate-limited before conversation POST; request was not submitted",
                retryable=True,
            )
        if status == 401:
            return SessionOpsError(
                "UNAUTHENTICATED",
                "ChatGPT authentication failed before conversation POST; request was not submitted",
            )
        if status == 403:
            return SessionOpsError(
                "PERMISSION_DENIED",
                "ChatGPT requirements endpoint denied permission before conversation POST; request was not submitted",
                retryable=False,
            )
        return SessionOpsError(
            "DEPENDENCY_UNAVAILABLE",
            "ChatGPT requirements token unavailable before conversation POST; request was not submitted",
            retryable=True,
        )

    def _auto_link_work_item_locked(
        self,
        conn: sqlite3.Connection,
        *,
        current_job: Any,
        conversation_id: str,
        linked_at: str,
    ) -> dict[str, Any] | None:
        try:
            arguments = json.loads(current_job["arguments_json"])
        except (TypeError, ValueError):
            return {"linked": False, "reason": "invalid_work_item_arguments"}
        if not isinstance(arguments, dict):
            return {"linked": False, "reason": "invalid_work_item_arguments"}

        work_item_id = arguments.get("work_item_id")
        if work_item_id is None:
            return None
        if not isinstance(work_item_id, str) or re.fullmatch(
            r"wi_[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}",
            work_item_id,
        ) is None:
            return {
                "linked": False,
                "work_item_id": work_item_id,
                "reason": "invalid_work_item_arguments",
            }

        required_tables = {
            row["name"]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if not {
            "work_items",
            "work_item_owners",
            "work_item_grants",
            "session_links",
            "session_retirements",
        }.issubset(required_tables):
            return {
                "linked": False,
                "work_item_id": work_item_id,
                "reason": "authority_schema_unavailable",
            }

        work_item = conn.execute(
            "SELECT o.tenant_id, o.owner_principal_id, w.status "
            "FROM work_item_owners AS o "
            "JOIN work_items AS w ON w.work_item_id = o.work_item_id "
            "WHERE o.work_item_id = ?",
            (work_item_id,),
        ).fetchone()
        if (
            work_item is None
            or work_item["tenant_id"] != current_job["tenant_id"]
        ):
            return {
                "linked": False,
                "work_item_id": work_item_id,
                "reason": "not_authorized",
            }
        is_owner = (
            work_item["owner_principal_id"] == current_job["principal_id"]
        )
        has_write_grant = conn.execute(
            "SELECT 1 FROM work_item_grants "
            "WHERE work_item_id=? AND principal_id=? AND scope='write' LIMIT 1",
            (work_item_id, current_job["principal_id"]),
        ).fetchone() is not None
        if not is_owner and not has_write_grant:
            return {
                "linked": False,
                "work_item_id": work_item_id,
                "reason": "not_authorized",
            }
        if work_item["status"] in ("completed", "cancelled"):
            return {
                "linked": False,
                "work_item_id": work_item_id,
                "reason": "work_item_terminal",
            }

        retired = conn.execute(
            "SELECT 1 FROM session_retirements "
            "WHERE session_id=? LIMIT 1",
            (conversation_id,),
        ).fetchone()
        if retired is not None:
            return {
                "linked": False,
                "work_item_id": work_item_id,
                "reason": "session_retired",
            }

        session_rows = conn.execute(
            "SELECT link_id, work_item_id FROM session_links "
            "WHERE session_id=? AND unlinked_at IS NULL",
            (conversation_id,),
        ).fetchall()
        work_item_rows = conn.execute(
            "SELECT link_id, session_id FROM session_links "
            "WHERE work_item_id=? AND unlinked_at IS NULL",
            (work_item_id,),
        ).fetchall()
        if len(session_rows) == 1 and len(work_item_rows) == 1:
            if (
                session_rows[0]["work_item_id"] == work_item_id
                and work_item_rows[0]["session_id"] == conversation_id
                and session_rows[0]["link_id"] == work_item_rows[0]["link_id"]
            ):
                return {
                    "linked": True,
                    "reused": True,
                    "work_item_id": work_item_id,
                    "link_id": session_rows[0]["link_id"],
                }
        if session_rows:
            return {
                "linked": False,
                "work_item_id": work_item_id,
                "reason": "session_already_linked",
            }
        if work_item_rows:
            return {
                "linked": False,
                "work_item_id": work_item_id,
                "reason": "work_item_already_linked",
            }

        link_id = "sl_" + str(uuid.uuid4())
        conn.execute(
            "INSERT INTO session_links "
            "(link_id, session_id, work_item_id, linked_at, unlinked_at) "
            "VALUES (?, ?, ?, ?, NULL)",
            (link_id, conversation_id, work_item_id, linked_at),
        )
        return {
            "linked": True,
            "reused": False,
            "work_item_id": work_item_id,
            "link_id": link_id,
        }

    def _defer_session_create_reconciliation(
        self, row, receipt, *, next_probe_at, conversation_id=None
    ):
        """Keep non-lease create recovery inside the bounded reconciliation queue."""
        job_id = row["job_id"]
        now_ts = _now()
        next_probe_at = self._format_harvest_after(
            max(float(next_probe_at), time.time() + 5.0)
        )
        with self._db_lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            job = conn.execute(
                "SELECT status FROM chatgpt_jobs WHERE job_id=?", (job_id,)
            ).fetchone()
            existing = conn.execute(
                "SELECT state FROM chatgpt_job_reconciliations WHERE job_id=?",
                (job_id,),
            ).fetchone()
            invalid_state = (
                job is None
                or job["status"] != "running"
                or (
                    existing
                    and existing["state"] in ("completed", "outcome_unknown")
                )
            )
            if invalid_state:
                conn.execute("ROLLBACK")
            else:
                conn.execute(
                    "UPDATE chatgpt_jobs SET phase='RECONCILE_PENDING',"
                    "conversation_id=COALESCE(?,conversation_id),resolved_account=? "
                    "WHERE job_id=? AND status='running'",
                    (conversation_id, receipt["account"], job_id),
                )
                conn.execute(
                    "INSERT OR IGNORE INTO chatgpt_job_reconciliations "
                    "(job_id,account_id,user_message_id,submitted_at,http_status,"
                    "state,next_probe_at,updated_at) "
                    "VALUES(?,?,?,?,200,'pending',?,?)",
                    (job_id, receipt["account"], receipt["user_message_id"],
                     receipt["submitted_at"], next_probe_at, now_ts),
                )
                conn.execute(
                    "UPDATE chatgpt_job_reconciliations SET next_probe_at=?,updated_at=? "
                    "WHERE job_id=? AND state='pending'",
                    (next_probe_at, now_ts, job_id),
                )
                conn.execute("COMMIT")
        if invalid_state:
            raise SessionOpsError(
                "OUTCOME_UNKNOWN",
                "Terminal or non-running session-create job cannot return to RECONCILE_PENDING",
            )
        self._harvest_wakeup.set()
        return {
            "_reconcile_pending": True,
            "conversation_id": conversation_id,
            "account": receipt["account"],
        }

    def _reconcile_session_create(self, row, conversation_id=None, lease_guard=None, reconcile_lease=None, account_lock_held=False):
        """Recover an accepted create through GET under the account submit lock."""
        job_id = row["job_id"]
        attempt_id = row["active_attempt_id"]

        # Read only enough to select the account lock. Do not hold a DB lock
        # while acquiring the account lock.
        with self._connect() as conn:
            initial_receipt = conn.execute(
                "SELECT account,state,user_message_id,submitted_at,http_status,conversation_id,archive_path,archive_sha256,archive_size "
                "FROM chatgpt_session_create_receipts WHERE job_id=? AND attempt_id=?",
                (job_id, attempt_id),
            ).fetchone()

        receipt = None
        if (
            not initial_receipt
            or initial_receipt["state"] not in ("SUBMITTED", "OUTCOME_UNKNOWN", "FINALIZED")
            or not initial_receipt["submitted_at"]
            or initial_receipt["http_status"] != 200
            or not initial_receipt["user_message_id"]
            or not initial_receipt["account"]
        ):
            raise SessionOpsError(
                "OUTCOME_UNKNOWN",
                "session.create has no durable HTTP-200 recovery checkpoint",
            )

        account = initial_receipt["account"]
        api = None
        initial_conv_id = conversation_id or initial_receipt["conversation_id"]

        if self.enable_async_harvest and initial_receipt["state"] != "FINALIZED":
            cooldown_until = self._get_harvest_cooldown_until(account)
            if cooldown_until > time.time():
                logger.info(
                    "chatgpt_create_reconcile_deferred job_id=%s account=%s conv_id=%s cooldown_remaining=%.1fs",
                    job_id,
                    account,
                    initial_conv_id or "-",
                    max(0.0, cooldown_until - time.time()),
                )
                if reconcile_lease is None:
                    return self._defer_session_create_reconciliation(
                        row, initial_receipt, next_probe_at=cooldown_until,
                        conversation_id=initial_conv_id,
                    )
                return {
                    "_harvest_pending": True,
                    "_cooldown_deferred": True,
                    "conversation_id": initial_conv_id,
                    "account": account,
                }

        try:
            with (nullcontext() if account_lock_held else self._get_account_submit_lock(account)):
                # Re-read both durable records after acquiring the same lock
                # used by session.create POST. The initial receipt is only a
                # lock-selection hint and is never used as recovery authority.
                with self._connect() as conn:
                    current_job = conn.execute(
                        "SELECT * FROM chatgpt_jobs WHERE job_id=?",
                        (job_id,),
                    ).fetchone()
                    receipt = conn.execute(
                        "SELECT account,state,user_message_id,submitted_at,http_status,conversation_id,archive_path,archive_sha256,archive_size "
                        "FROM chatgpt_session_create_receipts "
                        "WHERE job_id=? AND attempt_id=?",
                        (job_id, attempt_id),
                    ).fetchone()

                if (
                    current_job is None
                    or current_job["active_attempt_id"] != attempt_id
                    or current_job["status"] != "running"
                    or receipt is None
                    or receipt["account"] != account
                    or receipt["state"] not in ("SUBMITTED", "OUTCOME_UNKNOWN", "FINALIZED")
                    or not receipt["submitted_at"]
                    or receipt["http_status"] != 200
                    or not receipt["user_message_id"]
                ):
                    raise SessionOpsError(
                        "OUTCOME_UNKNOWN",
                        "session.create recovery checkpoint changed before reconciliation",
                    )

                if receipt["state"] == "FINALIZED":
                    # Recover a crash after archive receipt persistence without a
                    # second GET. Verify the immutable archive before local finalize.
                    archive_path = Path(receipt["archive_path"] or "")
                    try:
                        fd = os.open(archive_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
                        try:
                            info = os.fstat(fd)
                            if not stat.S_ISREG(info.st_mode):
                                raise ValueError("archive is not a regular file")
                            digest = hashlib.sha256()
                            size = 0
                            while True:
                                chunk = os.read(fd, 1024 * 1024)
                                if not chunk:
                                    break
                                size += len(chunk)
                                digest.update(chunk)
                        finally:
                            os.close(fd)
                    except (OSError, ValueError) as exc:
                        raise SessionOpsError("OUTCOME_UNKNOWN", "FINALIZED archive evidence is unavailable") from exc
                    if size != receipt["archive_size"] or digest.hexdigest() != receipt["archive_sha256"]:
                        raise SessionOpsError("OUTCOME_UNKNOWN", "FINALIZED archive evidence digest mismatch")
                    result = {"account": account, "conversation_id": receipt["conversation_id"],
                              "archive_path": receipt["archive_path"], "archive_sha256": receipt["archive_sha256"],
                              "archive_size": receipt["archive_size"], "response_chars": 0,
                              "reply_state": "archive_verified_recovery"}
                else:
                    prompt_path = current_job["prompt_path"]
                    if not prompt_path:
                        raise SessionOpsError("OUTCOME_UNKNOWN", "session.create recovery prompt was not retained")
                    api = self._cli.ChatGPTAPI(account=account)
                    prompt_text = self._cli.load_prompt_text(prompt_path)
                    rate_limit_gen = self._get_harvest_rate_limit_generation(account)
                    effective_conv_id = conversation_id or receipt["conversation_id"]
                    if self.enable_async_harvest and self._get_harvest_cooldown_until(account) > time.time():
                        if reconcile_lease is None:
                            return self._defer_session_create_reconciliation(
                                row, receipt,
                                next_probe_at=self._get_harvest_cooldown_until(account),
                                conversation_id=effective_conv_id,
                            )
                        return {
                            "_harvest_pending": True,
                            "_cooldown_deferred": True,
                            "conversation_id": effective_conv_id,
                            "account": account,
                        }
                    if lease_guard is not None and not lease_guard():
                        raise SessionOpsError("OUTCOME_UNKNOWN", "stale reconciliation fencing token before GET")
                    import inspect

                    reconcile_fn = self._cli.reconcile_session_create
                    try:
                        params = inspect.signature(reconcile_fn).parameters
                    except (TypeError, ValueError):
                        params = {}
                    accepts_kwargs = any(
                        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
                    )
                    options = {
                        name: value for name, value in (
                            ("retry_429", False),
                            ("candidate_pacing_seconds", 0.25),
                        )
                        if name in params or accepts_kwargs
                    }
                    result = reconcile_fn(
                        api, prompt_path, prompt_text, receipt["user_message_id"],
                        receipt["submitted_at"], conversation_id=effective_conv_id,
                        archive_key=hashlib.sha256(job_id.encode("utf-8")).hexdigest()[:32],
                        **options,
                    )
                    self._clear_harvest_rate_limit_strikes(account, rate_limit_gen)

                if (
                    result.get("account") != account
                    or not result.get("conversation_id")
                ):
                    raise SessionOpsError(
                        "OUTCOME_UNKNOWN",
                        "session.create GET reconciliation identity mismatch",
                    )
                if lease_guard is not None and not lease_guard():
                    raise SessionOpsError("OUTCOME_UNKNOWN", "stale reconciliation fencing token after GET")

                # Account lock is already held. The only nested lock order
                # permitted here is acct_lock -> _db_lock.
                with self._db_lock, self._connect() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    if lease_guard is not None and not lease_guard():
                        raise SessionOpsError("OUTCOME_UNKNOWN", "stale reconciliation fencing token before finalization")
                    current_receipt = conn.execute(
                        "SELECT state,account,user_message_id,submitted_at,http_status,conversation_id,archive_path,archive_sha256,archive_size "
                        "FROM chatgpt_session_create_receipts "
                        "WHERE job_id=? AND attempt_id=?",
                        (job_id, attempt_id),
                    ).fetchone()
                    if (
                        current_receipt is None
                        or current_receipt["state"] not in ("SUBMITTED", "OUTCOME_UNKNOWN", "FINALIZED")
                        or current_receipt["account"] != account
                        or current_receipt["user_message_id"] != receipt["user_message_id"]
                        or current_receipt["submitted_at"] != receipt["submitted_at"]
                        or current_receipt["http_status"] != 200
                    ):
                        raise SessionOpsError(
                            "OUTCOME_UNKNOWN",
                            "session.create receipt changed before finalization",
                        )
                    if current_receipt["state"] == "FINALIZED":
                        if any(current_receipt[key] != result[key] for key in ("conversation_id", "archive_path", "archive_sha256", "archive_size")):
                            raise SessionOpsError("OUTCOME_UNKNOWN", "FINALIZED receipt evidence changed")
                    else:
                        updated = conn.execute(
                            "UPDATE chatgpt_session_create_receipts SET state='FINALIZED',conversation_id=?,archive_path=?,archive_sha256=?,archive_size=? "
                            "WHERE job_id=? AND attempt_id=? AND state=? AND account=? AND user_message_id=? AND submitted_at=? AND http_status=200",
                            (result["conversation_id"], result["archive_path"], result["archive_sha256"], result["archive_size"],
                             job_id, attempt_id, current_receipt["state"], account, current_receipt["user_message_id"], current_receipt["submitted_at"]),
                        )
                        if updated.rowcount != 1:
                            raise SessionOpsError("OUTCOME_UNKNOWN", "session.create receipt changed during finalization")
                    owner = conn.execute("SELECT tenant_id,principal_id,account FROM chatgpt_session_owners WHERE conversation_id=?", (result["conversation_id"],)).fetchone()
                    if owner and (owner["tenant_id"] != current_job["tenant_id"] or owner["principal_id"] != current_job["principal_id"] or owner["account"] != account):
                        raise SessionOpsError("OUTCOME_UNKNOWN", "session.create conversation ownership conflicts")
                    conn.execute("INSERT OR IGNORE INTO chatgpt_session_owners VALUES(?,?,?,?,?)",
                                 (result["conversation_id"], current_job["tenant_id"], current_job["principal_id"], account, _now()))
                    term_at = _now()
                    link_outcome = self._auto_link_work_item_locked(conn, current_job=current_job, conversation_id=result["conversation_id"], linked_at=term_at)
                    if link_outcome is not None:
                        result["work_item_link"] = link_outcome
                    job_update = conn.execute(
                        "UPDATE chatgpt_jobs SET status='succeeded',phase='completed',conversation_id=?,resolved_account=?,result_json=?,completed_at=?,outcome_unknown=0,error_json=NULL,prompt_path=NULL "
                        "WHERE job_id=? AND status='running' AND active_attempt_id=?",
                        (result["conversation_id"], account, json.dumps(result), term_at, job_id, attempt_id),
                    )
                    if job_update.rowcount != 1:
                        already = conn.execute("SELECT status,conversation_id FROM chatgpt_jobs WHERE job_id=?", (job_id,)).fetchone()
                        if not already or already["status"] != "succeeded" or already["conversation_id"] != result["conversation_id"]:
                            raise SessionOpsError("CONFLICT", "session.create Job cannot be finalized from receipt")
                    if reconcile_lease is not None:
                        valid = conn.execute("SELECT 1 FROM chatgpt_reconcile_leases WHERE account_id=? AND lease_holder=? AND fencing_token=? AND expires_at>?",
                                             (reconcile_lease.account_id, reconcile_lease.holder, reconcile_lease.fencing_token, _now())).fetchone()
                        claim = conn.execute("SELECT 1 FROM chatgpt_job_reconciliations WHERE job_id=? AND account_id=? AND state='leased' AND lease_holder=? AND lease_fencing_token=?",
                                             (job_id, reconcile_lease.account_id, reconcile_lease.holder, reconcile_lease.fencing_token)).fetchone()
                        if not valid or not claim or reconcile_lease.account_id != account:
                            raise SessionOpsError("OUTCOME_UNKNOWN", "stale reconciliation fencing token before commit")
                        done = conn.execute("UPDATE chatgpt_job_reconciliations SET state='completed',lease_holder=NULL,lease_fencing_token=NULL,updated_at=? WHERE job_id=? AND state='leased' AND lease_holder=? AND lease_fencing_token=?",
                                            (term_at, job_id, reconcile_lease.holder, reconcile_lease.fencing_token))
                        if done.rowcount != 1:
                            raise SessionOpsError("OUTCOME_UNKNOWN", "reconciliation claim changed before completion")
                    else:
                        conn.execute("UPDATE chatgpt_job_reconciliations SET state='completed',lease_holder=NULL,lease_fencing_token=NULL,updated_at=? WHERE job_id=? AND state IN ('pending','leased')", (term_at, job_id))
                    if lease_guard is not None and not lease_guard():
                        raise SessionOpsError("OUTCOME_UNKNOWN", "stale reconciliation fencing token before commit")
                    conn.execute("COMMIT")

                result["_terminalized"] = True
                if current_job["prompt_path"]:
                    self._cleanup_prompt_file(current_job["prompt_path"])
                self._notify_events_dispatcher()
                self._notify_job_waiters()
                return result

        except SessionOpsError:
            raise
        except Exception as exc:
            status = getattr(exc, "status", None)
            if status == 401:
                self._mark_account_auth_unavailable(
                    account,
                    "session.create GET reconciliation upstream HTTP 401; credentials rejected",
                )
            if status == 0 and self.enable_async_harvest and reconcile_lease is None:
                with self._connect() as conn:
                    db_row = conn.execute(
                        "SELECT harvest_attempts FROM chatgpt_jobs WHERE job_id=?",
                        (job_id,),
                    ).fetchone()
                harvest_attempts = (
                    int(db_row["harvest_attempts"] or 0)
                    if db_row is not None
                    else 0
                )
                if harvest_attempts < CHATGPT_CREATE_RECONCILE_TRANSIENT_MAX_ATTEMPTS:
                    logger.warning(
                        "chatgpt_create_reconcile_transient_retry job_id=%s account=%s conv_id=%s status=0 attempt=%d/%d exc_type=%s detail=%s",
                        job_id,
                        account,
                        conversation_id or "-",
                        harvest_attempts + 1,
                        CHATGPT_CREATE_RECONCILE_TRANSIENT_MAX_ATTEMPTS,
                        type(exc).__name__,
                        exc,
                    )
                    return {
                        "_harvest_pending": True,
                        "_transient_retry": True,
                        "conversation_id": conversation_id,
                        "account": account,
                    }
            if status == 429:
                rate_limit_account = (receipt or initial_receipt)["account"]
                _cooldown_until, cooldown_seconds = self._record_harvest_rate_limit(
                    rate_limit_account, getattr(exc, "retry_after", None)
                )
                logger.warning(
                    "chatgpt_create_reconcile_rate_limited job_id=%s account=%s conv_id=%s cooldown=%.1fs defer_to_harvest=%s",
                    job_id,
                    rate_limit_account,
                    conversation_id or "-",
                    cooldown_seconds,
                    bool(self.enable_async_harvest),
                )
                if self.enable_async_harvest:
                    if reconcile_lease is None:
                        return self._defer_session_create_reconciliation(
                            row, receipt or initial_receipt,
                            next_probe_at=_cooldown_until,
                            conversation_id=conversation_id,
                        )
                    return {
                        "_harvest_pending": True,
                        "conversation_id": conversation_id,
                        "account": rate_limit_account,
                    }
            logger.warning(
                "chatgpt_create_reconcile_failed job_id=%s account=%s conv_id=%s status=%s exc_type=%s detail=%s",
                job_id,
                account,
                conversation_id or "-",
                status,
                type(exc).__name__,
                exc,
            )
            raise SessionOpsError(
                "OUTCOME_UNKNOWN",
                "session.create GET-only reconciliation failed",
                retryable=False,
                status=status,
            ) from exc
        finally:
            session = getattr(api, "session", None) if api is not None else None
            close = getattr(session, "close", None)
            if callable(close):
                close()

    def mark_session_create_post_started(self, job_id, account, user_message_id, *, allowed_accounts=None, attempt_id=None):
        """Persist the no-replay boundary and exact message identity before POST."""
        self._canonical_uuid4(user_message_id, "user_message_id")
        if not isinstance(account, str) or not re.fullmatch(r"acct[1-9][0-9]*", account):
            raise SessionOpsError("NOT_SUBMITTED", "session.create requires a pinned authenticated account")
        if allowed_accounts is None:
            allowed_accounts = self._active_accounts()
        if account not in allowed_accounts:
            raise SessionOpsError("NOT_SUBMITTED", "session.create account is no longer active before POST")
        with self._db_lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            job = conn.execute(
                "SELECT status,operation,active_attempt_id FROM chatgpt_jobs WHERE job_id=?", (job_id,)
            ).fetchone()
            expected_attempt = attempt_id or (job["active_attempt_id"] if job else None)
            if not job or job["active_attempt_id"] != expected_attempt:
                raise SessionOpsError("CONFLICT", "session.create Attempt is no longer active")
            receipt = conn.execute(
                "SELECT state,requested_account FROM chatgpt_session_create_receipts WHERE job_id=? AND attempt_id=?",
                (job_id, expected_attempt),
            ).fetchone()
            if not job or job["operation"] != "session.create" or job["status"] != "running" or not receipt:
                raise SessionOpsError("CONFLICT", "session.create receipt is not running")
            if receipt["state"] != "PREPARED":
                raise SessionOpsError("OUTCOME_UNKNOWN", "session.create POST authorization was already consumed")
            if receipt["requested_account"] not in ("auto", account):
                raise SessionOpsError("CONFLICT", "session.create account differs from admitted request")
            conn.execute(
                "UPDATE chatgpt_session_create_receipts SET state='POST_STARTED',account=?,user_message_id=? "
                "WHERE job_id=? AND attempt_id=? AND state='PREPARED'",
                (account, user_message_id, job_id, expected_attempt),
            )
            conn.execute("COMMIT")

    def mark_session_create_submitted(self, job_id, account, user_message_id, http_status, *, attempt_id=None):
        """Persist accepted HTTP response headers; recovery after this is GET-only."""
        if http_status != 200:
            raise SessionOpsError("CONFLICT", "only HTTP 200 is an accepted create checkpoint")
        with self._db_lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            receipt = conn.execute(
                "SELECT r.state,r.account,r.user_message_id,r.submitted_at,r.http_status,j.status AS job_status "
                "FROM chatgpt_session_create_receipts r JOIN chatgpt_jobs j ON j.job_id=r.job_id AND r.attempt_id=j.active_attempt_id "
                "WHERE r.job_id=? AND j.operation='session.create' AND r.attempt_id=COALESCE(?,j.active_attempt_id)",
                (job_id, attempt_id),
            ).fetchone()
            if not receipt or receipt["job_status"] != "running" or receipt["state"] != "POST_STARTED":
                raise SessionOpsError("CONFLICT", "session.create is not awaiting acceptance")
            if receipt["account"] != account or receipt["user_message_id"] != user_message_id:
                raise SessionOpsError("CONFLICT", "session.create acceptance identity mismatch")
            if receipt["submitted_at"]:
                if receipt["http_status"] != http_status:
                    raise SessionOpsError("CONFLICT", "session.create acceptance checkpoint changed")
                submitted_at = receipt["submitted_at"]
            else:
                submitted_at = _now()
                conn.execute(
                    "UPDATE chatgpt_session_create_receipts SET state='SUBMITTED',submitted_at=?,http_status=? "
                    "WHERE job_id=? AND attempt_id=COALESCE(?,(SELECT active_attempt_id FROM chatgpt_jobs WHERE job_id=?)) AND state='POST_STARTED' AND submitted_at IS NULL",
                    (submitted_at, http_status, job_id, attempt_id, job_id),
                )
            conn.execute(
                "UPDATE chatgpt_jobs SET phase='RECONCILE_PENDING' WHERE job_id=? AND status='running'",
                (job_id,),
            )
            conn.execute(
                "INSERT OR IGNORE INTO chatgpt_job_reconciliations "
                "(job_id,account_id,user_message_id,submitted_at,http_status,state,next_probe_at,updated_at) "
                "VALUES(?,?,?, ?,200,'pending',?,?)",
                (job_id, account, user_message_id, submitted_at, submitted_at, _now()),
            )
            reconciliation = conn.execute(
                "SELECT account_id,user_message_id,submitted_at,http_status "
                "FROM chatgpt_job_reconciliations WHERE job_id=?", (job_id,)
            ).fetchone()
            if (
                reconciliation is None
                or reconciliation["account_id"] != account
                or reconciliation["user_message_id"] != user_message_id
                or reconciliation["submitted_at"] != submitted_at
                or reconciliation["http_status"] != 200
            ):
                raise SessionOpsError("CONFLICT", "session.create reconciliation row conflicts with accepted POST")
            conn.execute("COMMIT")

    def _get_account_submit_lock(self, account: str):
        """返回线程互斥 + 跨进程账号文件锁；文件锁失败必须向上抛出。"""
        with self._locks_guard:
            lock = self._account_submit_locks.get(account)
            if lock is None:
                thread_lock = threading.Lock()
                lock = _AccountSubmitLock(thread_lock, self._cli, account)
                self._account_submit_locks[account] = lock
            return lock

    def _get_conv_lock(self, conversation_id: str) -> threading.Lock:
        with self._locks_guard:
            lock = self._conv_locks.get(conversation_id)
            if lock is None:
                lock = threading.Lock()
                self._conv_locks[conversation_id] = lock
            return lock

    @staticmethod
    def _harvest_elapsed_seconds(
        row: Any, now: datetime | None = None
    ) -> float:
        """Return elapsed wall-clock seconds since submission."""
        keys = row.keys() if hasattr(row, "keys") else ()
        value = (
            (row["submitted_at"] if "submitted_at" in keys else None)
            or (row["created_at"] if "created_at" in keys else None)
        )
        if not value:
            return 0.0
        try:
            submitted = datetime.fromisoformat(
                str(value).replace("Z", "+00:00")
            )
            if submitted.tzinfo is None:
                submitted = submitted.replace(tzinfo=timezone.utc)
            current = now or datetime.now(timezone.utc)
            if current.tzinfo is None:
                current = current.replace(tzinfo=timezone.utc)
            return max(
                0.0,
                (current - submitted).total_seconds(),
            )
        except (TypeError, ValueError, OverflowError):
            return 0.0

    @staticmethod
    def _compute_harvest_backoff_seconds(
        attempts: int,
        elapsed_seconds: float,
        *,
        is_error: bool = False,
    ) -> float:
        """Adaptive polling: dense early probes, bounded later retries."""
        attempts = max(1, int(attempts))
        elapsed = max(0.0, float(elapsed_seconds))

        if elapsed < 60.0:
            early = (4.0, 5.0, 6.0, 7.0, 8.0, 10.0)
            delay = early[min(attempts - 1, len(early) - 1)]
        elif elapsed < 120.0:
            delay = min(14.0, 8.0 + (attempts - 6) * 0.5)
        elif elapsed < 180.0:
            delay = min(15.0, 10.0 + (attempts - 12) * 0.5)
        else:
            delay = min(20.0, 10.0 + (attempts - 18) * 0.5)

        if is_error:
            delay = min(25.0, delay + 5.0)

        return max(2.0, min(25.0 if is_error else 20.0, delay))

    def _record_harvest_rate_limit(
        self, account: str, retry_after: float | None = None
    ) -> tuple[float, float]:
        with self._harvest_rate_limit_lock:
            strikes = self._harvest_account_429_strikes.get(account, 0) + 1
            self._harvest_account_429_strikes[account] = strikes
            self._harvest_account_429_generations[account] = (
                self._harvest_account_429_generations.get(account, 0) + 1
            )
            cooldown_seconds = (60.0, 90.0, 120.0)[min(strikes - 1, 2)]
            try:
                retry_after_seconds = float(retry_after)
                if math.isfinite(retry_after_seconds):
                    cooldown_seconds = max(
                        cooldown_seconds,
                        min(180.0, max(0.0, retry_after_seconds)),
                    )
            except (TypeError, ValueError, OverflowError):
                pass
            cooldown_seconds += self._jitter_fn(0.0, 5.0)
            cooldown_until = time.time() + cooldown_seconds
            self._harvest_account_cooldowns[account] = cooldown_until
        # A concurrent harvest worker may have already written a shorter
        # exponential retry before this 429 was observed. Clamp durable due
        # times here as well, so a later observer cannot see a probe scheduled
        # inside the newly extended account cooldown.
        try:
            target = self._format_harvest_after(cooldown_until + self._jitter_fn(0.5, 3.0))
            with self._db_lock, self._connect() as conn:
                rows = conn.execute(
                    "SELECT job_id,harvest_after FROM chatgpt_jobs WHERE status='running' "
                    "AND operation='session.create' AND resolved_account=? AND phase='harvesting'",
                    (account,),
                ).fetchall()
                target_epoch = datetime.fromisoformat(target.replace("Z", "+00:00")).timestamp()
                for row in rows:
                    current = row["harvest_after"]
                    try:
                        current_epoch = datetime.fromisoformat(current.replace("Z", "+00:00")).timestamp() if current else 0.0
                    except (TypeError, ValueError, AttributeError):
                        current_epoch = 0.0
                    if current_epoch < target_epoch:
                        conn.execute("UPDATE chatgpt_jobs SET harvest_after=? WHERE job_id=? AND status='running'",
                                     (target, row["job_id"]))
                rows = conn.execute(
                    "SELECT job_id,next_probe_at "
                    "FROM chatgpt_job_reconciliations "
                    "WHERE account_id=? AND state IN ('pending','leased')",
                    (account,),
                ).fetchall()
                for row in rows:
                    current = row["next_probe_at"]
                    try:
                        current_epoch = (
                            datetime.fromisoformat(
                                current.replace("Z", "+00:00")
                            ).timestamp() if current else 0.0
                        )
                    except (TypeError, ValueError, AttributeError):
                        current_epoch = 0.0
                    if current_epoch < target_epoch:
                        conn.execute(
                            "UPDATE chatgpt_job_reconciliations "
                            "SET next_probe_at=?,updated_at=? "
                            "WHERE job_id=? AND state IN ('pending','leased')",
                            (target, _now(), row["job_id"]),
                        )
        except Exception:
            logger.exception("chatgpt_harvest_429_schedule_clamp_failed account=%s", account)
        self._persist_account_cooldown(account, cooldown_until)
        return cooldown_until, cooldown_seconds

    def _get_harvest_cooldown_until(self, account: str) -> float:
        lock = getattr(self, "_harvest_rate_limit_lock", None)
        cooldowns = getattr(self, "_harvest_account_cooldowns", None)
        mem_until = 0.0
        if lock is not None and cooldowns is not None:
            with lock:
                mem_until = float(cooldowns.get(account, 0.0) or 0.0)
        db_until = 0.0
        if account and hasattr(self, "_connect"):
            try:
                with self._connect() as conn:
                    row = conn.execute(
                        "SELECT cooldown_until FROM chatgpt_account_cooldowns WHERE account=?",
                        (account,),
                    ).fetchone()
                if row is not None and row["cooldown_until"]:
                    dt = self._parse_iso_utc(row["cooldown_until"])
                    if dt is not None:
                        db_until = dt.timestamp()
            except Exception as exc:
                if "no such table" in str(exc).lower():
                    db_until = 0.0
                else:
                    logger.warning(
                        "chatgpt_account_cooldown_read_failed account=%s exc=%s",
                        account,
                        type(exc).__name__,
                    )
                    db_until = time.time() + 5.0
        return max(mem_until, db_until)

    def _get_harvest_account_min_interval_seconds(self) -> float:
        raw = getattr(
            self,
            "_harvest_account_min_interval_seconds",
            os.getenv("SO_MCP_HARVEST_ACCOUNT_MIN_INTERVAL_SEC", "4.5"),
        )
        try:
            value = float(raw)
            if not math.isfinite(value):
                return 4.5
        except (TypeError, ValueError, OverflowError):
            return 4.5
        return max(0.0, min(value, 60.0))

    def _get_harvest_initial_delay_seconds(self) -> float:
        raw = getattr(
            self,
            "_harvest_initial_delay_seconds",
            os.getenv("SO_MCP_HARVEST_INITIAL_DELAY_SEC", "4.0"),
        )
        try:
            value = float(raw)
            if not math.isfinite(value):
                return 4.0
        except (TypeError, ValueError, OverflowError):
            return 4.0
        return max(0.0, min(value, 60.0))

    def _record_harvest_account_get(
        self, account: str, at_epoch: float | None = None
    ) -> float:
        ts = time.time() if at_epoch is None else float(at_epoch)
        with self._harvest_rate_limit_lock:
            prev = self._harvest_account_last_get.get(account, 0.0)
            if ts > prev:
                self._harvest_account_last_get[account] = ts
            return self._harvest_account_last_get[account]

    def _get_harvest_pacing_until(self, account: str) -> float:
        min_interval = self._get_harvest_account_min_interval_seconds()
        if min_interval <= 0.0:
            return 0.0
        with self._harvest_rate_limit_lock:
            last_get = self._harvest_account_last_get.get(account, 0.0)
        if last_get <= 0.0:
            return 0.0
        return last_get + min_interval

    def _get_harvest_get_lock(self, account: str) -> threading.Lock:
        with self._locks_guard:
            lock = self._harvest_get_locks.get(account)
            if lock is None:
                lock = threading.Lock()
                self._harvest_get_locks[account] = lock
            return lock

    def _get_harvest_rate_limit_generation(self, account: str) -> int:
        with self._harvest_rate_limit_lock:
            return self._harvest_account_429_generations.get(account, 0)

    def _clear_harvest_rate_limit_strikes(
        self, account: str, expected_generation: int
    ) -> bool:
        with self._harvest_rate_limit_lock:
            if self._harvest_account_429_generations.get(account, 0) != expected_generation:
                return False
            self._harvest_account_429_strikes.pop(account, None)
            self._harvest_account_cooldowns.pop(account, None)
        self._persist_account_cooldown(account, None)
        return True

    @staticmethod
    def _format_harvest_after(target_epoch: float) -> str:
        return datetime.fromtimestamp(
            math.ceil(target_epoch), tz=timezone.utc
        ).isoformat(timespec="seconds").replace("+00:00", "Z")

    def _get_harvest_executor(self) -> ThreadPoolExecutor | None:
        with self._lifecycle_lock:
            if self._closed:
                return None
            if self._harvest_executor is None:
                self._harvest_executor = ThreadPoolExecutor(
                    max_workers=min(8, max(2, int(self.max_workers))),
                    thread_name_prefix="chatgpt-harvest-worker",
                )
            return self._harvest_executor

    def _reconciliation_metrics_snapshot(self) -> dict:
        """Durable scheduler metrics; pending-only counts are not outstanding totals."""
        now_ts = _now()
        with self._connect() as conn:
            counts = conn.execute(
                "SELECT "
                "SUM(CASE WHEN r.state='pending' AND r.next_probe_at<=? "
                "AND j.status='running' AND j.phase='RECONCILE_PENDING' THEN 1 ELSE 0 END) AS pending_due, "
                "SUM(CASE WHEN r.state='pending' AND r.next_probe_at>? "
                "AND j.status='running' AND j.phase='RECONCILE_PENDING' THEN 1 ELSE 0 END) AS pending_not_due, "
                "SUM(CASE WHEN r.state='leased' "
                "AND j.status='running' AND j.phase='RECONCILE_PENDING' THEN 1 ELSE 0 END) AS leased, "
                "SUM(CASE WHEN r.state='outcome_unknown' THEN 1 ELSE 0 END) AS outcome_unknown, "
                "SUM(CASE WHEN r.state IN ('pending','leased') AND "
                "(j.job_id IS NULL OR j.status!='running' OR j.phase!='RECONCILE_PENDING') "
                "THEN 1 ELSE 0 END) AS orphaned, "
                "SUM(CASE WHEN r.state IN ('pending','leased') "
                "AND j.status='running' AND j.phase='RECONCILE_PENDING' THEN 1 ELSE 0 END) AS outstanding, "
                "SUM(CASE WHEN r.state IN ('pending','leased') "
                "AND j.status='running' AND j.phase='RECONCILE_PENDING' "
                "THEN r.probe_attempts ELSE 0 END) AS probe_attempts_total, "
                "MIN(CASE WHEN r.state IN ('pending','leased') "
                "AND j.status='running' AND j.phase='RECONCILE_PENDING' "
                "THEN r.submitted_at END) AS oldest_active_submitted_at "
                "FROM chatgpt_job_reconciliations r "
                "LEFT JOIN chatgpt_jobs j ON j.job_id=r.job_id",
                (now_ts, now_ts),
            ).fetchone()
            expired = conn.execute(
                "SELECT COUNT(*) AS n FROM chatgpt_reconcile_leases WHERE expires_at<=?",
                (now_ts,),
            ).fetchone()["n"]
        oldest_age = 0.0
        if counts["oldest_active_submitted_at"]:
            try:
                oldest = datetime.fromisoformat(counts["oldest_active_submitted_at"].replace("Z", "+00:00"))
                oldest_age = max(0.0, (datetime.now(timezone.utc) - oldest).total_seconds())
            except (TypeError, ValueError, OverflowError):
                oldest_age = 0.0
        return {
            "pending_due": int(counts["pending_due"] or 0),
            "pending_not_due": int(counts["pending_not_due"] or 0),
            "leased": int(counts["leased"] or 0),
            "outcome_unknown": int(counts["outcome_unknown"] or 0),
            "orphaned": int(counts["orphaned"] or 0),
            "outstanding": int(counts["outstanding"] or 0),
            "probe_attempts_total": int(counts["probe_attempts_total"] or 0),
            "oldest_active_age_seconds": round(oldest_age, 3),
            "expired_account_leases": int(expired or 0),
        }

    def _cleanup_orphaned_reconciliations(self) -> int:
        now_ts = _now()
        updated_count = 0

        with self._db_lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                """
                SELECT
                    r.job_id,
                    r.state,
                    r.lease_holder,
                    r.lease_fencing_token,
                    j.status AS job_status
                FROM chatgpt_job_reconciliations r
                JOIN chatgpt_jobs j ON j.job_id = r.job_id
                LEFT JOIN chatgpt_reconcile_leases l
                    ON l.account_id = r.account_id
                WHERE j.status IN ('succeeded', 'failed')
                  AND (
                      r.state = 'pending'
                      OR (
                          r.state = 'leased'
                          AND (
                              l.expires_at IS NULL
                              OR l.expires_at <= ?
                          )
                      )
                  )
                LIMIT 100
                """,
                (now_ts,),
            ).fetchall()

            for row in rows:
                target_state = (
                    "completed"
                    if row["job_status"] == "succeeded"
                    else "outcome_unknown"
                )
                if row["state"] == "pending":
                    cur = conn.execute(
                        """
                        UPDATE chatgpt_job_reconciliations
                        SET state = ?,
                            lease_holder = NULL,
                            lease_fencing_token = NULL,
                            updated_at = ?
                        WHERE job_id = ?
                          AND state = 'pending'
                          AND EXISTS (
                              SELECT 1
                              FROM chatgpt_jobs j
                              WHERE j.job_id =
                                  chatgpt_job_reconciliations.job_id
                                AND j.status = ?
                          )
                        """,
                        (target_state, now_ts, row["job_id"], row["job_status"]),
                    )
                elif row["state"] == "leased":
                    cur = conn.execute(
                        """
                        UPDATE chatgpt_job_reconciliations
                        SET state = ?,
                            lease_holder = NULL,
                            lease_fencing_token = NULL,
                            updated_at = ?
                        WHERE job_id = ?
                          AND state = 'leased'
                          AND lease_holder IS ?
                          AND lease_fencing_token IS ?
                          AND EXISTS (
                              SELECT 1
                              FROM chatgpt_jobs j
                              WHERE j.job_id =
                                  chatgpt_job_reconciliations.job_id
                                AND j.status = ?
                          )
                          AND NOT EXISTS (
                              SELECT 1
                              FROM chatgpt_reconcile_leases l
                              WHERE l.account_id =
                                  chatgpt_job_reconciliations.account_id
                                AND l.expires_at > ?
                          )
                        """,
                        (
                            target_state,
                            now_ts,
                            row["job_id"],
                            row["lease_holder"],
                            row["lease_fencing_token"],
                            row["job_status"],
                            now_ts,
                        ),
                    )
                else:
                    continue

                if cur.rowcount == 1:
                    updated_count += 1

            conn.commit()

        return updated_count

    def _maybe_log_reconciliation_metrics(self, metrics: dict) -> bool:
        lock = getattr(self, "_reconcile_metrics_log_lock", None)
        if lock is None:
            lock = threading.Lock()
            try:
                self._reconcile_metrics_log_lock = lock
            except Exception:
                pass

        key = (
            metrics["pending_due"],
            metrics["pending_not_due"],
            metrics["leased"],
            metrics["outstanding"],
            metrics["outcome_unknown"],
            metrics["orphaned"],
        )
        now_mono = time.monotonic()
        with lock:
            last_at = getattr(self, "_reconcile_metrics_last_at", None)
            last_key = getattr(self, "_reconcile_metrics_last_key", None)
            if (
                last_at is not None
                and key == last_key
                and now_mono - last_at < 60.0
            ):
                return False

            logger.info(
                "chatgpt_reconciliation_metrics pending_due=%d pending_not_due=%d leased=%d "
                "outstanding=%d outcome_unknown=%d orphaned=%d probe_attempts_total=%d "
                "oldest_active_age_seconds=%.3f expired_account_leases=%d",
                metrics["pending_due"],
                metrics["pending_not_due"],
                metrics["leased"],
                metrics["outstanding"],
                metrics["outcome_unknown"],
                metrics["orphaned"],
                metrics["probe_attempts_total"],
                metrics["oldest_active_age_seconds"],
                metrics["expired_account_leases"],
            )
            self._reconcile_metrics_last_at = now_mono
            self._reconcile_metrics_last_key = key
            return True

    def _release_cooldown_deferred_reconciliation(
        self, lease, row: dict, job: dict | None = None
    ) -> None:
        job_id = row["job_id"]
        try:
            submitted = datetime.fromisoformat(
                str(row["submitted_at"]).replace("Z", "+00:00")
            )
            age = max(
                0.0,
                (datetime.now(timezone.utc) - submitted).total_seconds(),
            )
        except (TypeError, ValueError, OverflowError, AttributeError):
            age = reconcile_max_age_seconds()

        if age >= reconcile_max_age_seconds():
            if job is None:
                with self._db_lock, self._connect() as conn:
                    fetched = conn.execute(
                        "SELECT * FROM chatgpt_jobs WHERE job_id = ?",
                        (job_id,),
                    ).fetchone()
                    job = dict(fetched) if fetched is not None else None

            if job is None or job["status"] != "running":
                return
            if not self._reconciliation_claim_valid(lease, job_id):
                return

            self._record_job_failure_with_busy_retry(
                job_id,
                "OUTCOME_UNKNOWN",
                unknown=True,
                attempt_id=(
                    job.get("active_attempt_id")
                    if row["operation"] == "session.create"
                    else None
                ),
                pre_commit_guard=lambda: self._reconciliation_claim_valid(
                    lease, job_id
                ),
                reconciliation_lease=lease,
                reconciliation_attempts=int(row["probe_attempts"] or 0),
                reconciliation_error=(
                    "reconciliation age exhausted during upstream cooldown"
                ),
            )
            self._notify_events_dispatcher()
            self._notify_job_waiters()
            return

        cooldown_until = self._get_harvest_cooldown_until(row["account_id"])
        target_epoch = max(time.time(), cooldown_until) + max(
            0.0, float(self._jitter_fn(0.5, 3.0))
        )
        candidate_next_probe = self._format_harvest_after(target_epoch)
        next_probe_at = candidate_next_probe

        existing_next_probe_at = row.get("next_probe_at")
        if existing_next_probe_at:
            try:
                existing = datetime.fromisoformat(
                    str(existing_next_probe_at).replace("Z", "+00:00")
                )
                existing_epoch = existing.timestamp()
                if existing_epoch > target_epoch:
                    next_probe_at = existing_next_probe_at
            except (TypeError, ValueError, OverflowError):
                pass

        now_ts = _now()
        with self._db_lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not self._reconciliation_claim_valid(lease, job_id):
                conn.rollback()
                return

            cur = conn.execute(
                """
                UPDATE chatgpt_job_reconciliations
                SET state = 'pending',
                    next_probe_at = ?,
                    lease_holder = NULL,
                    lease_fencing_token = NULL,
                    updated_at = ?
                WHERE job_id = ?
                  AND state = 'leased'
                  AND lease_holder = ?
                  AND lease_fencing_token = ?
                  AND EXISTS (
                      SELECT 1
                      FROM chatgpt_reconcile_leases l
                      WHERE l.account_id =
                            chatgpt_job_reconciliations.account_id
                        AND l.lease_holder = ?
                        AND l.fencing_token = ?
                        AND l.expires_at > ?
                  )
                """,
                (
                    next_probe_at,
                    now_ts,
                    job_id,
                    lease.holder,
                    lease.fencing_token,
                    lease.holder,
                    lease.fencing_token,
                    now_ts,
                ),
            )
            if cur.rowcount != 1:
                conn.rollback()
                return
            conn.commit()

    def _dispatch_due_reconciliations(self) -> int:
        """Dispatch bounded, account-isolated workers for durable due rows."""
        if self._closed:
            return 0
        self._cleanup_orphaned_reconciliations()
        metrics = self._reconciliation_metrics_snapshot()
        self._maybe_log_reconciliation_metrics(metrics)
        now_ts = _now()
        with self._db_lock, self._connect() as conn:
            accounts = conn.execute(
                "SELECT DISTINCT r.account_id FROM chatgpt_job_reconciliations r "
                "JOIN chatgpt_jobs j ON j.job_id=r.job_id AND j.status='running' AND j.phase='RECONCILE_PENDING' "
                "LEFT JOIN chatgpt_reconcile_leases l ON l.account_id=r.account_id "
                "WHERE (r.state='pending' AND r.next_probe_at<=?) OR "
                "(r.state='leased' AND (l.expires_at IS NULL OR l.expires_at<=?)) "
                "ORDER BY r.account_id LIMIT 64",
                (now_ts, now_ts),
            ).fetchall()
        executor = self._get_harvest_executor()
        if executor is None:
            return 0
        submitted = 0
        for item in accounts:
            account = item["account_id"]
            with self._harvest_in_flight_lock:
                if account in self._harvest_in_flight_accounts:
                    continue
                self._harvest_in_flight_accounts.add(account)
            try:
                executor.submit(self._run_reconciliation_account, account)
                submitted += 1
            except RuntimeError:
                with self._harvest_in_flight_lock:
                    self._harvest_in_flight_accounts.discard(account)
                break
        return submitted

    def _reconciliation_claim_valid(self, lease, job_id: str) -> bool:
        if not lease.valid():
            account_hash = hashlib.sha256(lease.account_id.encode()).hexdigest()[:12]
            logger.warning("chatgpt_reconciliation_stale_fence account_hash=%s", account_hash)
            return False
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM chatgpt_job_reconciliations WHERE job_id=? AND account_id=? "
                "AND state='leased' AND lease_holder=? AND lease_fencing_token=?",
                (job_id, lease.account_id, lease.holder, lease.fencing_token),
            ).fetchone()
        if row is None:
            account_hash = hashlib.sha256(lease.account_id.encode()).hexdigest()[:12]
            logger.warning("chatgpt_reconciliation_stale_claim account_hash=%s", account_hash)
            return False
        return True

    def _run_reconciliation_account(self, account: str) -> None:
        lease = AccountReconcileLease(
            self._connect, self.runtime_dir, account,
            lock_path=self._cli.account_submit_lock_path(account) + ".lock.flock",
        )
        try:
            if not lease.acquire():
                account_hash = hashlib.sha256(account.encode()).hexdigest()[:12]
                logger.info("chatgpt_reconciliation_lease_contended account_hash=%s", account_hash)
                return
            lease.start_renewal()
            now_ts = _now()
            claimed = []
            with self._db_lock, self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                # A newer fenced lease may recover rows left leased by a dead
                # process. Its token makes every old claim permanently stale.
                conn.execute(
                    "UPDATE chatgpt_job_reconciliations SET state='pending',lease_holder=NULL,"
                    "lease_fencing_token=NULL,updated_at=? WHERE account_id=? AND state='leased' "
                    "AND (lease_holder!=? OR lease_fencing_token!=?)",
                    (now_ts, account, lease.holder, lease.fencing_token),
                )
                rows = conn.execute(
                    "SELECT r.*,j.operation FROM chatgpt_job_reconciliations r "
                    "JOIN chatgpt_jobs j ON j.job_id=r.job_id "
                    "WHERE r.account_id=? AND r.state='pending' AND r.next_probe_at<=? "
                    "AND j.status='running' ORDER BY r.next_probe_at,r.submitted_at LIMIT 8",
                    (account, now_ts),
                ).fetchall()
                for row in rows:
                    changed = conn.execute(
                        "UPDATE chatgpt_job_reconciliations SET state='leased',lease_holder=?,"
                        "lease_fencing_token=?,updated_at=? WHERE job_id=? AND state='pending' AND next_probe_at<=?",
                        (lease.holder, lease.fencing_token, now_ts, row["job_id"], now_ts),
                    )
                    if changed.rowcount == 1:
                        claimed.append(dict(row))
                conn.commit()
            account_cooling_down = self._get_harvest_cooldown_until(account) > time.time()
            for row in claimed:
                if self._closed:
                    break
                if account_cooling_down or self._get_harvest_cooldown_until(account) > time.time():
                    self._release_cooldown_deferred_reconciliation(lease, row)
                    account_cooling_down = True
                    continue
                self._process_reconciliation_claim(lease, row)
                if self._get_harvest_cooldown_until(account) > time.time():
                    account_cooling_down = True
        except Exception:
            logger.exception("chatgpt_reconcile_account_worker_error")
        finally:
            try:
                lease.release()
            except Exception:
                logger.exception("chatgpt_reconcile_lease_release_failed")
            with self._harvest_in_flight_lock:
                self._harvest_in_flight_accounts.discard(account)
            self._harvest_wakeup.set()

    def _finalize_or_reschedule_reconciliation(
        self, lease, row, job, *, probe_started, error, status, error_type,
        permanent=False,
    ) -> None:
        job_id = row["job_id"]
        attempts = int(row["probe_attempts"] or 0) + 1
        try:
            submitted = datetime.fromisoformat(
                row["submitted_at"].replace("Z", "+00:00")
            )
            age = max(
                0.0,
                (datetime.now(timezone.utc) - submitted).total_seconds(),
            )
        except (TypeError, ValueError, OverflowError, AttributeError):
            age = reconcile_max_age_seconds()

        exhausted = (
            attempts >= reconcile_max_attempts()
            or age >= reconcile_max_age_seconds()
        )
        logger.info(
            "chatgpt_reconciliation_probe outcome=%s status=%s attempt=%d latency_seconds=%.3f error_type=%s",
            "permanent" if permanent else ("exhausted" if exhausted else "transient"),
            status if isinstance(status, int) else "none",
            attempts,
            time.monotonic() - probe_started,
            error_type,
        )

        if permanent or exhausted:
            if not self._reconciliation_claim_valid(lease, job_id):
                return
            self._record_job_failure_with_busy_retry(
                job_id,
                "OUTCOME_UNKNOWN",
                unknown=True,
                attempt_id=(
                    job.get("active_attempt_id")
                    if row["operation"] == "session.create"
                    else None
                ),
                pre_commit_guard=lambda: self._reconciliation_claim_valid(
                    lease, job_id
                ),
                reconciliation_lease=lease,
                reconciliation_attempts=attempts,
                reconciliation_error=error,
            )
            self._notify_events_dispatcher()
            self._notify_job_waiters()
        else:
            self._reschedule_reconciliation(
                lease, row, error, attempts=attempts, error_status=status
            )

    def _process_reconciliation_claim(self, lease, row: dict) -> None:
        job_id = row["job_id"]
        probe_started = time.monotonic()
        if not self._reconciliation_claim_valid(lease, job_id):
            return
        with self._connect() as conn:
            job = conn.execute("SELECT * FROM chatgpt_jobs WHERE job_id=?", (job_id,)).fetchone()
            if job is None or job["status"] != "running":
                return
            job = dict(job)
        api = None
        try:
            if row["operation"] == "session.create":
                result = self._reconcile_session_create(
                    job, lease_guard=lambda: self._reconciliation_claim_valid(lease, job_id),
                    reconcile_lease=lease, account_lock_held=True,
                )
                if isinstance(result, dict) and result.get("_cooldown_deferred"):
                    self._release_cooldown_deferred_reconciliation(lease, row, job)
                    return
                if isinstance(result, dict) and result.get("_harvest_pending"):
                    self._finalize_or_reschedule_reconciliation(
                        lease, row, job,
                        probe_started=probe_started,
                        error="upstream cooldown",
                        status=429,
                        error_type="UpstreamRateLimited",
                    )
                    return
                if result.get("_terminalized"):
                    logger.info("chatgpt_reconciliation_probe outcome=terminal_success latency_seconds=%.3f", time.monotonic() - probe_started)
                    return
                if not self._reconciliation_claim_valid(lease, job_id):
                    return
                with self._db_lock, self._connect() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    if not self._reconciliation_claim_valid(lease, job_id):
                        conn.rollback()
                        return
                    term_at = _now()
                    changed = conn.execute(
                        "UPDATE chatgpt_jobs SET status='succeeded',phase='completed',conversation_id=?,"
                        "resolved_account=?,result_json=?,completed_at=?,outcome_unknown=0,error_json=NULL "
                        "WHERE job_id=? AND status='running' AND active_attempt_id=?",
                        (result["conversation_id"], row["account_id"], json.dumps(result), term_at, job_id, job["active_attempt_id"]),
                    )
                    if not self._reconciliation_claim_valid(lease, job_id):
                        conn.rollback()
                        return
                    if changed.rowcount == 1:
                        conn.execute("UPDATE chatgpt_job_reconciliations SET state='completed',lease_holder=NULL,"
                                     "lease_fencing_token=NULL,updated_at=? WHERE job_id=? AND state='leased' "
                                     "AND lease_holder=? AND lease_fencing_token=?",
                                     (term_at, job_id, lease.holder, lease.fencing_token))
                    conn.commit()
                if changed.rowcount == 1:
                    self._notify_events_dispatcher()
                    self._notify_job_waiters()
                    logger.info("chatgpt_reconciliation_probe outcome=terminal_success latency_seconds=%.3f", time.monotonic() - probe_started)
                return

            if row["operation"] != "work_item.submit.v1":
                self._reschedule_reconciliation(lease, row, "unsupported reconciliation operation")
                return
            with self._connect() as conn:
                context = self._work_item_attempt_context(conn, job_id, allow_post_started=True)
            if not context.get("submitted_at") or context.get("http_status") != 200:
                raise SessionOpsError("OUTCOME_UNKNOWN", "accepted WorkItem checkpoint is incomplete")
            api = self._cli.ChatGPTAPI(account=context["account"])
            evidence = self._reconcile_work_item_submit_get(
                api, context, job, account_lock_held=True,
                lease_guard=lambda: self._reconciliation_claim_valid(lease, job_id),
            )
            if not self._reconciliation_claim_valid(lease, job_id):
                return
            self.persist_work_item_submit_evidence(
                job_id, context["attempt_id"], api, evidence,
                lease_guard=lambda: self._reconciliation_claim_valid(lease, job_id),
            )
            if not self._reconciliation_claim_valid(lease, job_id):
                return
            finalized = self._finalize_work_item_job(
                job_id, lease_guard=lambda: self._reconciliation_claim_valid(lease, job_id)
            )
            if finalized is None:
                self._reschedule_reconciliation(lease, row, "WorkItem finalization pending")
                return
            self._complete_reconciliation_claim(lease, job_id)
            logger.info("chatgpt_reconciliation_probe outcome=terminal_success latency_seconds=%.3f", time.monotonic() - probe_started)
        except Exception as exc:
            status = getattr(exc, "status", None)
            permanent = status in (404, 401, 403)
            if status in (401, 403):
                self._mark_account_auth_unavailable(row["account_id"], "reconciliation GET rejected pinned account")
            if status == 429:
                retry_after = getattr(api, "last_failure_retry_after", None) if api is not None else None
                self._cooldown_bound_account_after_429(
                    row["account_id"], cooldown_seconds=retry_after
                )
            self._finalize_or_reschedule_reconciliation(
                lease, row, job,
                probe_started=probe_started,
                error=type(exc).__name__,
                status=status,
                error_type=type(exc).__name__,
                permanent=permanent,
            )
        finally:
            session = getattr(api, "session", None) if api is not None else None
            close = getattr(session, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass

    def _complete_reconciliation_claim(self, lease, job_id: str) -> None:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not self._reconciliation_claim_valid(lease, job_id):
                conn.rollback()
                return
            conn.execute("UPDATE chatgpt_job_reconciliations SET state='completed',lease_holder=NULL,"
                         "lease_fencing_token=NULL,updated_at=? WHERE job_id=? AND state='leased' "
                         "AND lease_holder=? AND lease_fencing_token=?",
                         (_now(), job_id, lease.holder, lease.fencing_token))
            conn.commit()

    def _mark_reconciliation_unknown(self, lease, job_id: str, attempts: int, error: str) -> None:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not self._reconciliation_claim_valid(lease, job_id):
                conn.rollback()
                return
            conn.execute("UPDATE chatgpt_job_reconciliations SET state='outcome_unknown',probe_attempts=?,"
                         "last_error=?,lease_holder=NULL,lease_fencing_token=NULL,updated_at=? "
                         "WHERE job_id=? AND state='leased' AND lease_holder=? AND lease_fencing_token=?",
                         (attempts, error, _now(), job_id, lease.holder, lease.fencing_token))
            conn.commit()
        self._notify_events_dispatcher()
        self._notify_job_waiters()

    def _reschedule_reconciliation(self, lease, row: dict, error: str, *, attempts=None, error_status=None) -> None:
        attempts = int(row["probe_attempts"] or 0) + 1 if attempts is None else attempts
        exponent = min(max(0, attempts - 1), 16)
        delay = random.uniform(0.0, min(2.0 * (2 ** exponent), 120.0))
        if error_status == 429:
            cooldown = self._get_harvest_cooldown_until(row["account_id"])
            delay = max(delay, max(0.0, cooldown - time.time()))
        next_probe = self._format_harvest_after(time.time() + delay)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not self._reconciliation_claim_valid(lease, row["job_id"]):
                conn.rollback()
                return
            conn.execute("UPDATE chatgpt_job_reconciliations SET state='pending',probe_attempts=?,"
                         "next_probe_at=?,last_error=?,lease_holder=NULL,lease_fencing_token=NULL,updated_at=? "
                         "WHERE job_id=? AND state='leased' AND lease_holder=? AND lease_fencing_token=?",
                         (attempts, next_probe, error[:240], _now(), row["job_id"], lease.holder, lease.fencing_token))
            conn.commit()

    def _run_harvest_one(self, account_key: str, row: Any) -> None:
        try:
            if not self._closed:
                self._harvest_one(row)
        except Exception:
            logger.exception(
                "chatgpt_harvest_worker_error job_id=%s account=%s",
                row["job_id"],
                row["resolved_account"],
            )
        finally:
            with self._harvest_in_flight_lock:
                self._harvest_in_flight_accounts.discard(account_key)
            self._harvest_wakeup.set()

    def _probe_and_recover_auth_unavailable_accounts(
        self,
        *,
        force: bool = False,
    ) -> list[str]:
        if self._closed or getattr(self, "_quarantine_storage_failed", False):
            return []

        now_monotonic = time.monotonic()

        with self._auth_recovery_lock:
            if (
                not force
                and self._auth_recovery_last_scan_at > 0.0
                and now_monotonic - self._auth_recovery_last_scan_at
                < CHATGPT_AUTH_RECOVERY_SCAN_INTERVAL_SECONDS
            ):
                return []

            self._auth_recovery_last_scan_at = now_monotonic

        with self._db_lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT account, updated_at
                FROM chatgpt_account_health
                WHERE state='auth_unavailable'
                ORDER BY account
                """
            ).fetchall()

        active_auth_unavailable = {row["account"] for row in rows}

        with self._auth_recovery_lock:
            for account in list(self._auth_recovery_seen_fingerprints):
                if account not in active_auth_unavailable:
                    self._auth_recovery_seen_fingerprints.pop(account, None)

            for account in list(self._auth_recovery_next_probe_at):
                if account not in active_auth_unavailable:
                    self._auth_recovery_next_probe_at.pop(account, None)

        if not rows:
            return []

        operator_disabled = set(
            self._load_rotation_state().get("operator_disabled", [])
        )

        recovered = []

        for row in rows:
            account = row["account"]

            if (
                self._closed
                or account in operator_disabled
                or not re.fullmatch(r"acct[1-9][0-9]*", str(account))
            ):
                continue

            fp_info = self._credential_fingerprint_with_mtime(account)
            if fp_info is None:
                continue

            fp, max_mtime = fp_info

            try:
                updated_at = row["updated_at"]
                updated_epoch = (
                    datetime.fromisoformat(
                        updated_at.replace("Z", "+00:00")
                    ).astimezone(timezone.utc).timestamp()
                    if updated_at
                    else 0.0
                )
            except (TypeError, ValueError, AttributeError, OverflowError):
                updated_epoch = 0.0

            with self._auth_recovery_lock:
                seen_fp = self._auth_recovery_seen_fingerprints.get(account)

                if seen_fp is None:
                    if (
                        not force
                        and updated_epoch > 0.0
                        and max_mtime <= updated_epoch
                    ):
                        self._auth_recovery_seen_fingerprints[account] = fp
                        continue
                elif seen_fp == fp and not force:
                    continue

                if (
                    not force
                    and time.monotonic()
                    < self._auth_recovery_next_probe_at.get(account, 0.0)
                ):
                    continue

            try:
                self._sync_runtime_accounts()
            except Exception:
                logger.exception(
                    "chatgpt_account_auth_probe_runtime_sync_error",
                    extra={"account": account},
                )
                with self._auth_recovery_lock:
                    self._auth_recovery_next_probe_at[account] = (
                        time.monotonic()
                        + CHATGPT_AUTH_RECOVERY_PROBE_COOLDOWN_SECONDS
                    )
                continue

            fp_after_sync = self._credential_fingerprint_with_mtime(account)
            if fp_after_sync is None or fp_after_sync[0] != fp:
                logger.warning(
                    "chatgpt_account_auth_probe_generation_changed",
                    extra={"account": account, "stage": "post_sync"},
                )
                continue

            api = None
            status = None

            try:
                api = self._cli.ChatGPTAPI(account=account)
                status, _body = api.req(
                    "GET",
                    self._cli.API_BASE + "/backend-api/models",
                    timeout=CHATGPT_AUTH_RECOVERY_PROBE_TIMEOUT_SECONDS,
                )
            except Exception:
                logger.exception(
                    "chatgpt_account_auth_probe_error",
                    extra={"account": account},
                )
                with self._auth_recovery_lock:
                    self._auth_recovery_next_probe_at[account] = (
                        time.monotonic()
                        + CHATGPT_AUTH_RECOVERY_PROBE_COOLDOWN_SECONDS
                    )
                continue
            finally:
                if api is not None:
                    try:
                        close_session = getattr(
                            getattr(api, "session", None),
                            "close",
                            None,
                        )
                        if callable(close_session):
                            close_session()
                    except Exception:
                        logger.exception(
                            "chatgpt_account_auth_probe_close_session_error",
                            extra={"account": account},
                        )

            fp_after_probe = self._credential_fingerprint_with_mtime(account)
            if fp_after_probe is None or fp_after_probe[0] != fp:
                logger.warning(
                    "chatgpt_account_auth_probe_generation_changed",
                    extra={"account": account, "stage": "post_probe"},
                )
                continue

            if status == 200:
                recovered_now = False

                def recover_if_not_disabled(state):
                    nonlocal recovered_now

                    if account in set(state.get("operator_disabled", [])):
                        return

                    with self._db_lock, self._connect() as conn:
                        cur = conn.execute(
                            """
                            UPDATE chatgpt_account_health
                            SET state='active',
                                reason='auto-recovered after credential refresh and read-only probe',
                                updated_at=?
                            WHERE account=? AND state='auth_unavailable'
                            """,
                            (_now(), account),
                        )

                    if cur.rowcount == 1:
                        unavailable = state.get("unavailable")
                        if isinstance(unavailable, dict):
                            unavailable.pop(account, None)

                        failures = state.setdefault("failures", {})
                        if not isinstance(failures, dict):
                            failures = {}
                            state["failures"] = failures

                        failures[account] = 0
                        recovered_now = True

                try:
                    self._cli.mutate_rotation(recover_if_not_disabled)
                except Exception:
                    logger.exception(
                        "chatgpt_account_auth_recovery_rotation_update_error",
                        extra={"account": account},
                    )
                    continue

                if recovered_now:
                    with self._auth_recovery_lock:
                        self._auth_recovery_seen_fingerprints.pop(account, None)
                        self._auth_recovery_next_probe_at.pop(account, None)

                    logger.info(
                        "chatgpt_account_auth_recovered",
                        extra={"account": account},
                    )
                    recovered.append(account)

            elif status in (401, 403):
                with self._auth_recovery_lock:
                    self._auth_recovery_seen_fingerprints[account] = fp
                    self._auth_recovery_next_probe_at.pop(account, None)

                logger.info(
                    "chatgpt_account_auth_probe_rejected",
                    extra={"account": account, "status": status},
                )

            else:
                retry_after = (
                    self._retry_after_seconds(api)
                    if status == 429
                    else CHATGPT_AUTH_RECOVERY_PROBE_COOLDOWN_SECONDS
                )

                with self._auth_recovery_lock:
                    self._auth_recovery_next_probe_at[account] = (
                        time.monotonic() + retry_after
                    )

                logger.info(
                    "chatgpt_account_auth_probe_deferred",
                    extra={
                        "account": account,
                        "status": status,
                        "retry_after": retry_after,
                    },
                )

        return recovered

    def _dispatch_queued_jobs(self) -> int:
        if self.execution_mode != "worker" or self._executor is None or self._closed:
            return 0

        dispatched = 0
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT job_id
                FROM chatgpt_jobs
                WHERE status = 'queued'
                ORDER BY created_at, job_id
                LIMIT 50
                """
            ).fetchall()

        for row in rows:
            if self._closed:
                break

            job_id = row["job_id"]
            with self._active_job_workers_lock:
                if job_id in self._active_job_workers:
                    continue

            if self._dispatch_queued_work_item_job(job_id):
                dispatched += 1

        return dispatched

    def _record_worker_heartbeat(self, *, force: bool = False) -> None:
        if (
            getattr(self, "execution_mode", "all") == "gateway"
            or getattr(self, "_closed", False)
        ):
            return

        now_mono = time.monotonic()
        last_at = getattr(self, "_worker_heartbeat_last_at", 0.0)
        if (
            not force
            and last_at > 0.0
            and now_mono - last_at < CHATGPT_WORKER_HEARTBEAT_INTERVAL_SECONDS
        ):
            return

        seq = getattr(self, "_worker_heartbeat_seq", 0) + 1
        try:
            with self._db_lock, self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO chatgpt_worker_heartbeat (
                        worker_role, pid, loop_seq, updated_at
                    ) VALUES (?, ?, ?, ?)
                    ON CONFLICT(worker_role) DO UPDATE SET
                        pid = excluded.pid,
                        loop_seq = excluded.loop_seq,
                        updated_at = excluded.updated_at
                    """,
                    (
                        "worker",
                        os.getpid(),
                        seq,
                        _now(),
                    ),
                )
            self._worker_heartbeat_seq = seq
            self._worker_heartbeat_last_at = now_mono
        except Exception:
            logger.warning(
                "Unable to record ChatGPT worker heartbeat",
                exc_info=True,
            )

    def _clear_worker_heartbeat(self) -> None:
        if getattr(self, "execution_mode", "all") == "gateway":
            return

        try:
            with self._db_lock, self._connect() as conn:
                conn.execute(
                    """
                    DELETE FROM chatgpt_worker_heartbeat
                    WHERE worker_role = 'worker' AND pid = ?
                    """,
                    (os.getpid(),),
                )
        except Exception:
            # Heartbeat cleanup must never make graceful shutdown fail.
            logger.warning(
                "Unable to clear ChatGPT worker heartbeat during shutdown",
                exc_info=True,
            )

    def worker_heartbeat_snapshot(
        self,
        *,
        stale_after_seconds: float = CHATGPT_WORKER_HEARTBEAT_STALE_SECONDS,
    ) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT worker_role, pid, loop_seq, updated_at
                FROM chatgpt_worker_heartbeat
                WHERE worker_role IN ('worker', 'all')
                ORDER BY updated_at DESC
                LIMIT 1
                """
            ).fetchone()

        if row is None:
            return {
                "present": False,
                "pid": None,
                "loop_seq": None,
                "updated_at": None,
                "age_seconds": None,
                "stale": True,
            }

        updated_at = row["updated_at"]
        try:
            parsed = datetime.fromisoformat(
                str(updated_at).replace("Z", "+00:00")
            )
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            epoch = parsed.astimezone(timezone.utc).timestamp()
            delta = time.time() - epoch

            if delta < -CHATGPT_WORKER_HEARTBEAT_MAX_FUTURE_SKEW_SECONDS:
                age_seconds = round(delta, 1)
                stale = True
            elif delta < 0:
                age_seconds = 0.0
                stale = False
            else:
                age_seconds = round(delta, 1)
                stale = age_seconds > float(stale_after_seconds)
        except (TypeError, ValueError, OverflowError, OSError):
            age_seconds = None
            stale = True

        return {
            "present": True,
            "pid": int(row["pid"]),
            "loop_seq": int(row["loop_seq"]),
            "updated_at": updated_at,
            "age_seconds": age_seconds,
            "stale": stale,
        }

    def _harvest_loop(self) -> None:
        while not self._closed:
            try:
                # Clear before querying so a concurrent wakeup is not lost.
                self._harvest_wakeup.clear()
                self._dispatch_queued_jobs()
                self._sweep_stuck_submitting_jobs()
                self._dispatch_due_reconciliations()
                self._record_worker_heartbeat()
                self._probe_and_recover_auth_unavailable_accounts()
                self._process_snapshot_refresh_requests()
                now_ts = _now()
                with self._db_lock, self._connect() as conn:
                    due = conn.execute(
                        """SELECT * FROM chatgpt_jobs
                           WHERE status='running' AND phase='harvesting'
                             AND (harvest_after IS NULL OR harvest_after <= ?)
                           ORDER BY COALESCE(harvest_after, submitted_at, created_at) ASC,
                                    submitted_at ASC,
                                    created_at ASC
                           LIMIT 50""",
                        (now_ts,),
                    ).fetchall()
                if due:
                    dispatch_batch: list[tuple[str, Any]] = []
                    with self._harvest_in_flight_lock:
                        seen_accounts = set(self._harvest_in_flight_accounts)
                        for row in due:
                            account = row["resolved_account"]
                            account_key = (
                                str(account)
                                if account
                                else f"__no_account__:{row['job_id']}"
                            )
                            if account_key in seen_accounts:
                                continue
                            seen_accounts.add(account_key)
                            self._harvest_in_flight_accounts.add(account_key)
                            dispatch_batch.append((account_key, row))
                    if dispatch_batch:
                        executor = self._get_harvest_executor()
                        if executor is None:
                            with self._harvest_in_flight_lock:
                                for account_key, _row in dispatch_batch:
                                    self._harvest_in_flight_accounts.discard(account_key)
                        else:
                            for idx, (account_key, row) in enumerate(dispatch_batch):
                                if self._closed:
                                    with self._harvest_in_flight_lock:
                                        for rem_key, _rem_row in dispatch_batch[idx:]:
                                            self._harvest_in_flight_accounts.discard(rem_key)
                                    break
                                try:
                                    executor.submit(
                                        self._run_harvest_one, account_key, row
                                    )
                                except RuntimeError:
                                    with self._harvest_in_flight_lock:
                                        for rem_key, _rem_row in dispatch_batch[idx:]:
                                            self._harvest_in_flight_accounts.discard(rem_key)
                                    break
                if self._closed:
                    break
                if self._harvest_wakeup.is_set():
                    continue

                wait_seconds = 1.0
                next_due = None
                if not self._closed and not self._harvest_wakeup.is_set():
                    with self._harvest_in_flight_lock:
                        in_flight_real_accounts = sorted(
                            acc
                            for acc in self._harvest_in_flight_accounts
                            if not acc.startswith("__no_account__:")
                        )
                    with self._db_lock, self._connect() as conn:
                        if in_flight_real_accounts:
                            placeholders = ",".join("?" for _ in in_flight_real_accounts)
                            next_row = conn.execute(
                                f"""SELECT MIN(harvest_after) AS next_due
                                   FROM chatgpt_jobs
                                   WHERE status='running' AND phase='harvesting'
                                     AND (resolved_account IS NULL
                                          OR resolved_account NOT IN ({placeholders}))""",
                                tuple(in_flight_real_accounts),
                            ).fetchone()
                        else:
                            next_row = conn.execute(
                                """SELECT MIN(harvest_after) AS next_due
                                   FROM chatgpt_jobs
                                   WHERE status='running' AND phase='harvesting'"""
                            ).fetchone()
                    next_due = next_row["next_due"] if next_row else None
                if self._harvest_wakeup.is_set():
                    continue
                if next_due:
                    try:
                        due_at = datetime.fromisoformat(
                            str(next_due).replace("Z", "+00:00")
                        )
                        if due_at.tzinfo is None:
                            due_at = due_at.replace(tzinfo=timezone.utc)
                        wait_seconds = min(
                            1.0,
                            max(
                                0.05,
                                (due_at - datetime.now(timezone.utc)).total_seconds(),
                            ),
                        )
                    except (TypeError, ValueError, OverflowError):
                        wait_seconds = 0.25

                if self.execution_mode == "worker":
                    wait_seconds = min(
                        wait_seconds,
                        CHATGPT_WORKER_QUEUED_POLL_INTERVAL_SECONDS,
                    )
                now_mono = time.monotonic()
                if now_mono - getattr(self, "_last_memory_reconcile_at", 0.0) >= 15.0:
                    self._last_memory_reconcile_at = now_mono
                    try:
                        self.reconcile_memory_harvests(
                            limit=5, max_duration_seconds=5.0,
                            per_item_timeout_seconds=5.0,
                            min_age_seconds=25.0,
                        )
                    except Exception:
                        logger.exception("chatgpt_harvest_memory_reconcile_error")
                if now_mono - getattr(self, "_last_snapshot_evict_at", 0.0) >= CHATGPT_SNAPSHOT_EVICT_INTERVAL_SECONDS:
                    self._last_snapshot_evict_at = now_mono
                    try:
                        self._evict_stale_snapshots()
                    except Exception:
                        logger.exception("chatgpt_snapshot_evict_error")
                self._harvest_wakeup.wait(timeout=wait_seconds)
            except Exception:
                logger.exception("chatgpt_harvest_loop_error")
                self._harvest_wakeup.wait(timeout=1.0)

    def _verified_harvest_capability_snapshot(
        self, *, work_item_id: str, session_id: str
    ):
        """Build a write capability only from the current durable ownership state."""
        from src.session_ops.capability import CapabilityAuthoritySnapshot

        with self._connect() as conn:
            links = conn.execute(
                """
                SELECT s.work_item_id, o.tenant_id, o.owner_principal_id
                FROM session_links s
                JOIN work_item_owners o ON o.work_item_id = s.work_item_id
                WHERE s.session_id = ?
                  AND s.unlinked_at IS NULL
                """,
                (session_id,),
            ).fetchall()
            session_owner = conn.execute(
                """
                SELECT tenant_id, principal_id
                FROM chatgpt_session_owners
                WHERE conversation_id = ?
                """,
                (session_id,),
            ).fetchone()

        if len(links) != 1 or not session_owner:
            return None

        owner = links[0]
        if (
            owner["work_item_id"] != work_item_id
            or owner["tenant_id"] != session_owner["tenant_id"]
            or owner["owner_principal_id"] != session_owner["principal_id"]
        ):
            return None

        return CapabilityAuthoritySnapshot(
            principal_id=owner["owner_principal_id"],
            tenant_id=owner["tenant_id"],
            work_item_id=work_item_id,
            session_id=session_id,
            scope="write",
            session_link_active=True,
        )

    def _persist_harvest_memory(self, row: Any, reply: str, *, captured_at: str | None = None) -> None:
        """Persist a successful harvest independently of the Job terminal state."""
        if not self.memory_adapter_command or not isinstance(reply, str) or not reply.strip():
            return
        from src.session_ops.memory_adapter_client import (
            build_memory_adapter_client, MemoryAdapterError, MemoryProvenance,
            _compute_payload_digest,
        )
        from src.session_ops.capability import CapabilityAuthoritySnapshot
        args = json.loads(row["arguments_json"] or "{}")
        work_item_id = args.get("work_item_id") if isinstance(args, dict) else None
        if not work_item_id and row["operation"] == "work_item.submit.v1":
            with self._connect() as conn:
                attempt = conn.execute(
                    "SELECT work_item_id FROM chatgpt_work_item_attempts WHERE job_id=?",
                    (row["job_id"],),
                ).fetchone()
            work_item_id = attempt["work_item_id"] if attempt else None
        if not row["conversation_id"]:
            return
        with self._connect() as conn:
            links = conn.execute(
                "SELECT s.work_item_id,o.tenant_id,o.owner_principal_id FROM session_links s "
                "JOIN work_item_owners o ON o.work_item_id=s.work_item_id "
                "WHERE s.session_id=? AND s.unlinked_at IS NULL",
                (row["conversation_id"],),
            ).fetchall()
            owner = links[0] if len(links) == 1 else None
            if not work_item_id and row["operation"] == "session.send" and owner:
                work_item_id = owner["work_item_id"]
            session_owner = conn.execute(
                "SELECT tenant_id,principal_id FROM chatgpt_session_owners WHERE conversation_id=?",
                (row["conversation_id"],),
            ).fetchone()
        if (not session_owner or session_owner["tenant_id"] != row["tenant_id"]
                or session_owner["principal_id"] != row["principal_id"]):
            raise SessionOpsError("PERMISSION_DENIED", "harvest WorkItem/session scope is not owned by this Job")
        if not work_item_id and not links:
            if row["operation"] != "work_item.submit.v1":
                return
            raise SessionOpsError("PERMISSION_DENIED", "harvest WorkItem/session scope is not owned by this Job")
        if (not work_item_id or len(links) != 1 or not owner
                or owner["work_item_id"] != work_item_id
                or owner["tenant_id"] != row["tenant_id"]
                or owner["owner_principal_id"] != row["principal_id"]):
            raise SessionOpsError("PERMISSION_DENIED", "harvest WorkItem/session scope is not owned by this Job")
        captured_at = captured_at or row["completed_at"] or _now()
        key = "so-harvest-" + hashlib.sha256(row["job_id"].encode()).hexdigest()[:48]
        request_id = key
        provenance = MemoryProvenance("execution_result", row["job_id"], captured_at)
        metadata = {
            "job_id": row["job_id"],
            "reply_source": "assistant_harvest",
            "confidentiality_level": "private",
        }
        digest = _compute_payload_digest(
            content=reply, metadata=metadata, provenance=provenance,
            session_id=row["conversation_id"], work_item_id=work_item_id,
        )
        payload = {"work_item_id": work_item_id, "session_id": row["conversation_id"],
                   "content": reply, "provenance": {"source_type": provenance.source_type,
                   "source_id": provenance.source_id, "captured_at": provenance.captured_at},
                   "metadata": metadata}
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        with self._db_lock, self._connect() as conn:
            inserted = conn.execute("INSERT OR IGNORE INTO chatgpt_memory_harvests "
                         "(job_id,work_item_id,session_id,idempotency_key,payload_digest,payload_json,status,memory_id,request_id,updated_at) "
                         "VALUES(?,?,?,?,?,?,'OUTCOME_UNKNOWN',NULL,?,?)",
                         (row["job_id"], work_item_id, row["conversation_id"], key, digest, encoded, request_id, _now()))
            saved = conn.execute("SELECT * FROM chatgpt_memory_harvests WHERE job_id=?", (row["job_id"],)).fetchone()
        if saved["payload_digest"] != digest or saved["payload_json"] != encoded:
            raise SessionOpsError("CONFLICT", "harvest memory identity changed for an existing Job")
        if saved["status"] in ("PERSISTED", "FAILED"):
            return
        client = build_memory_adapter_client(
            self.memory_adapter_command,
            timeout_seconds=20,
            capability_key=getattr(self, "memory_capability_key", None),
            capability_signer=getattr(self, "memory_capability_signer", None),
            capability_enabled=getattr(self, "memory_capability_enabled", None),
        )
        try:
            store_kwargs = dict(
                work_item_id=work_item_id,
                session_id=row["conversation_id"],
                content=reply,
                provenance=provenance,
                metadata=payload["metadata"],
                idempotency_key=key,
                payload_digest=digest,
                request_id=request_id,
            )
            if client.capability_enabled:
                store_kwargs["capability_snapshot"] = CapabilityAuthoritySnapshot(
                    principal_id=owner["owner_principal_id"],
                    tenant_id=owner["tenant_id"],
                    work_item_id=work_item_id,
                    session_id=row["conversation_id"],
                    scope="write",
                    session_link_active=True,
                )
            stored = client.store(**store_kwargs)
            state, memory_id = "PERSISTED", stored.memory_id
        except MemoryAdapterError as exc:
            if exc.code not in {"ADAPTER_TIMEOUT", "ADAPTER_UNAVAILABLE", "ADAPTER_CRASHED", "SERIALIZATION_ERROR"}:
                state, memory_id = "FAILED", None
            else:
                state, memory_id = "OUTCOME_UNKNOWN", None
        with self._db_lock, self._connect() as conn:
            conn.execute("UPDATE chatgpt_memory_harvests SET status=?,memory_id=?,updated_at=? WHERE job_id=? AND status='OUTCOME_UNKNOWN'",
                         (state, memory_id, _now(), row["job_id"]))

    def reconcile_memory_harvests(
        self, *, limit: int = 50, max_duration_seconds: float | None = None,
        per_item_timeout_seconds: float = 20.0,
        min_age_seconds: float = 0.0,
    ) -> int:
        """Reconcile durable ambiguous MA writes without changing Job status."""
        if not self.memory_adapter_command:
            return 0
        from src.session_ops.memory_adapter_client import (
            MemoryAdapterError, MemoryProvenance, build_memory_adapter_client,
        )
        clamped_limit = max(1, min(int(limit), 500))
        with self._connect() as conn:
            if min_age_seconds > 0:
                cutoff = (
                    datetime.now(timezone.utc) - timedelta(seconds=min_age_seconds)
                ).strftime("%Y-%m-%dT%H:%M:%SZ")
                rows = conn.execute(
                    "SELECT * FROM chatgpt_memory_harvests WHERE status='OUTCOME_UNKNOWN' "
                    "AND updated_at <= ? ORDER BY updated_at,job_id LIMIT ?",
                    (cutoff, clamped_limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM chatgpt_memory_harvests WHERE status='OUTCOME_UNKNOWN' "
                    "ORDER BY updated_at,job_id LIMIT ?",
                    (clamped_limit,),
                ).fetchall()
        if not rows:
            return 0
        client = build_memory_adapter_client(
            self.memory_adapter_command,
            timeout_seconds=per_item_timeout_seconds,
            capability_key=getattr(self, "memory_capability_key", None),
            capability_signer=getattr(self, "memory_capability_signer", None),
            capability_enabled=getattr(self, "memory_capability_enabled", None),
        )
        deadline = (
            time.monotonic() + max_duration_seconds
            if max_duration_seconds is not None else None
        )
        changed = 0
        for item in rows:
            if getattr(self, "_closed", False):
                break
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining < 0.1:
                    break
                client.timeout_seconds = min(
                    float(per_item_timeout_seconds), remaining
                )
            try:
                payload = json.loads(item["payload_json"])
                store_kwargs = dict(
                    work_item_id=item["work_item_id"],
                    session_id=item["session_id"],
                    content=payload["content"],
                    provenance=MemoryProvenance(**payload["provenance"]),
                    metadata=payload["metadata"],
                    idempotency_key=item["idempotency_key"],
                    payload_digest=item["payload_digest"],
                    request_id=item["idempotency_key"],
                )
                if client.capability_enabled:
                    snapshot = self._verified_harvest_capability_snapshot(
                        work_item_id=item["work_item_id"],
                        session_id=item["session_id"],
                    )
                    if snapshot is None:
                        with self._db_lock, self._connect() as conn:
                            conn.execute(
                                "UPDATE chatgpt_memory_harvests SET updated_at=? WHERE job_id=? AND status='OUTCOME_UNKNOWN'",
                                (_now(), item["job_id"]),
                            )
                        continue
                    store_kwargs["capability_snapshot"] = snapshot
                stored = client.store(**store_kwargs)
                state, memory_id = "PERSISTED", stored.memory_id
            except MemoryAdapterError as exc:
                if exc.code not in {
                    "ADAPTER_TIMEOUT", "ADAPTER_UNAVAILABLE",
                    "ADAPTER_CRASHED", "SERIALIZATION_ERROR",
                }:
                    state, memory_id = "FAILED", None
                else:
                    with self._db_lock, self._connect() as conn:
                        conn.execute(
                            "UPDATE chatgpt_memory_harvests SET updated_at=? "
                            "WHERE job_id=? AND status='OUTCOME_UNKNOWN'",
                            (_now(), item["job_id"]),
                        )
                    continue
            except Exception:
                with self._db_lock, self._connect() as conn:
                    conn.execute(
                        "UPDATE chatgpt_memory_harvests SET updated_at=? "
                        "WHERE job_id=? AND status='OUTCOME_UNKNOWN'",
                        (_now(), item["job_id"]),
                    )
                continue
            with self._db_lock, self._connect() as conn:
                changed += conn.execute("UPDATE chatgpt_memory_harvests SET status=?,memory_id=?,updated_at=? "
                    "WHERE job_id=? AND status='OUTCOME_UNKNOWN'",
                    (state, memory_id, _now(), item["job_id"])).rowcount
        return changed

    def _harvest_one(self, row: Any) -> None:
        job_id = row["job_id"]
        conversation_id = row["conversation_id"]
        account = row["resolved_account"]
        is_session_create = row["operation"] == "session.create"
        attempts = int(row["harvest_attempts"] or 0) + 1
        elapsed_seconds = self._harvest_elapsed_seconds(row)
        if (not account) or (not is_session_create and not conversation_id):
            if is_session_create:
                self._record_job_failure_with_busy_retry(
                    job_id,
                    "OUTCOME_UNKNOWN",
                    unknown=True,
                    attempt_id=row["active_attempt_id"],
                )
                self._notify_events_dispatcher()
            else:
                with self._db_lock, self._connect() as conn:
                    term_at = _now()
                    cur = conn.execute(
                        "UPDATE chatgpt_jobs SET status='failed',phase='completed',error_json=?,outcome_unknown=1,completed_at=? WHERE job_id=? AND status='running'",
                        (json.dumps({"code": "OUTCOME_UNKNOWN", "retryable": False}), term_at, job_id),
                    )
                if cur.rowcount == 1:
                    if not is_session_create:
                        with self._connect() as attempt_conn:
                            attempt = attempt_conn.execute(
                                "SELECT state FROM chatgpt_session_send_attempts WHERE job_id=?", (job_id,)
                            ).fetchone()
                        if attempt and attempt["state"] == "SUBMITTED":
                            self._set_session_send_attempt_state(job_id, "OUTCOME_UNKNOWN")
                    self._notify_events_dispatcher()
            self._notify_job_waiters()
            return
        try:
            max_attempts = int(
                getattr(
                    self,
                    "_harvest_max_attempts",
                    os.getenv("SO_MCP_HARVEST_MAX_ATTEMPTS", "140"),
                )
            )
        except (TypeError, ValueError):
            max_attempts = 140
        max_attempts = max(1, max_attempts)
        try:
            max_seconds = float(
                getattr(
                    self,
                    "_harvest_max_seconds",
                    os.getenv("SO_MCP_HARVEST_MAX_SECONDS", "1800"),
                )
            )
        except (TypeError, ValueError):
            max_seconds = 1800.0
        max_seconds = max(1.0, max_seconds)
        if attempts > max_attempts or elapsed_seconds >= max_seconds:
            if is_session_create:
                self._record_job_failure_with_busy_retry(
                    job_id,
                    "OUTCOME_UNKNOWN",
                    unknown=True,
                    attempt_id=row["active_attempt_id"],
                )
                self._notify_events_dispatcher()
            else:
                with self._db_lock, self._connect() as conn:
                    term_at = _now()
                    cur = conn.execute(
                        "UPDATE chatgpt_jobs SET status='failed',phase='completed',error_json=?,outcome_unknown=1,completed_at=? WHERE job_id=? AND status='running'",
                        (json.dumps({"code": "OUTCOME_UNKNOWN", "retryable": False}), term_at, job_id),
                    )
                if cur.rowcount == 1:
                    if not is_session_create:
                        with self._connect() as attempt_conn:
                            attempt = attempt_conn.execute(
                                "SELECT state FROM chatgpt_session_send_attempts WHERE job_id=?", (job_id,)
                            ).fetchone()
                        if attempt and attempt["state"] == "SUBMITTED":
                            self._set_session_send_attempt_state(job_id, "OUTCOME_UNKNOWN")
                    self._notify_events_dispatcher()
            self._notify_job_waiters()
            logger.warning(
                "chatgpt_harvest_timeout job_id=%s account=%s "
                "conv_id=%s attempts=%d elapsed_seconds=%.1f",
                job_id, account, conversation_id, attempts, elapsed_seconds,
            )
            return
        cooldown_until = self._get_harvest_cooldown_until(account)
        if cooldown_until > time.time():
            next_ts = self._format_harvest_after(
                cooldown_until + self._jitter_fn(0.5, 3.0)
            )
            with self._db_lock, self._connect() as conn:
                conn.execute(
                    "UPDATE chatgpt_jobs SET harvest_after=? WHERE job_id=? AND status='running'",
                    (next_ts, job_id),
                )
            return
        pacing_until = self._get_harvest_pacing_until(account)
        if pacing_until > time.time():
            next_ts = self._format_harvest_after(
                pacing_until + self._jitter_fn(0.2, 1.0)
            )
            with self._db_lock, self._connect() as conn:
                conn.execute(
                    "UPDATE chatgpt_jobs SET harvest_after=? WHERE job_id=? AND status='running'",
                    (next_ts, job_id),
                )
            logger.debug(
                "chatgpt_harvest_paced job_id=%s account=%s conv_id=%s next=%s",
                job_id, account, conversation_id, next_ts,
            )
            return
        if is_session_create:
            self._harvest_session_create_one(row, attempts, elapsed_seconds)
            # Re-read after the worker returns: a concurrent 429 observer may
            # have extended cooldown while this attempt was finalizing its retry.
            cooldown_until = self._get_harvest_cooldown_until(account)
            if cooldown_until > time.time():
                target = self._format_harvest_after(cooldown_until + self._jitter_fn(0.5, 3.0))
                target_epoch = datetime.fromisoformat(target.replace("Z", "+00:00")).timestamp()
                with self._db_lock, self._connect() as conn:
                    saved = conn.execute("SELECT harvest_after FROM chatgpt_jobs WHERE job_id=? AND status='running'", (job_id,)).fetchone()
                    if saved:
                        try:
                            current_epoch = datetime.fromisoformat(saved["harvest_after"].replace("Z", "+00:00")).timestamp() if saved["harvest_after"] else 0.0
                        except (TypeError, ValueError, AttributeError):
                            current_epoch = 0.0
                        if current_epoch < target_epoch:
                            conn.execute("UPDATE chatgpt_jobs SET harvest_after=? WHERE job_id=? AND status='running'", (target, job_id))
            return
        try:
            api = self._cli.ChatGPTAPI(account=account)
            deferred_cooldown_until = None
            deferred_pacing_until = None
            rate_limit_result = None
            auth_failed = False
            with self._get_harvest_get_lock(account):
                cooldown_until = self._get_harvest_cooldown_until(account)
                if cooldown_until > time.time():
                    deferred_cooldown_until = cooldown_until
                else:
                    pacing_until = self._get_harvest_pacing_until(account)
                    if pacing_until > time.time():
                        deferred_pacing_until = pacing_until
                    else:
                        rate_limit_gen = self._get_harvest_rate_limit_generation(account)
                        try:
                            _tail, raw, status, _err = api.live_tail_once(
                                conversation_id,
                                timeout=CHATGPT_READ_HTTP_TIMEOUT_SECONDS,
                            )
                        finally:
                            self._record_harvest_account_get(account)
                        if status == 429:
                            # Publish the cooldown before releasing the per-account GET lock.
                            rate_limit_result = self._record_harvest_rate_limit(
                                account, getattr(api, "last_failure_retry_after", None)
                            )
                        elif status == 200:
                            self._clear_harvest_rate_limit_strikes(
                                account, rate_limit_gen
                            )
                        elif status == 401:
                            auth_failed = True

            if auth_failed:
                self._mark_account_auth_unavailable(
                    account,
                    "ChatGPT harvest GET upstream HTTP 401; credentials rejected",
                )
                logger.warning(
                    "chatgpt_harvest_auth_failed job_id=%s account=%s conv_id=%s",
                    job_id,
                    account,
                    conversation_id,
                )
                self._record_job_failure_with_busy_retry(
                    job_id,
                    "UNAUTHENTICATED",
                    unknown=False,
                    retryable=False,
                    attempt_id=row["active_attempt_id"] if is_session_create else None,
                )
                for notify in (
                    self._notify_events_dispatcher,
                    self._notify_job_waiters,
                ):
                    try:
                        notify()
                    except Exception:
                        logger.exception(
                            "chatgpt_harvest_notify_error job_id=%s",
                            job_id,
                        )
                return

            if deferred_cooldown_until is not None:
                next_ts = self._format_harvest_after(
                    deferred_cooldown_until + self._jitter_fn(0.5, 3.0)
                )
                with self._db_lock, self._connect() as conn:
                    conn.execute(
                        "UPDATE chatgpt_jobs SET harvest_after=? WHERE job_id=? AND status='running'",
                        (next_ts, job_id),
                    )
                return

            if deferred_pacing_until is not None:
                next_ts = self._format_harvest_after(
                    deferred_pacing_until + self._jitter_fn(0.2, 1.0)
                )
                with self._db_lock, self._connect() as conn:
                    conn.execute(
                        "UPDATE chatgpt_jobs SET harvest_after=? WHERE job_id=? AND status='running'",
                        (next_ts, job_id),
                    )
                logger.debug(
                    "chatgpt_harvest_paced job_id=%s account=%s conv_id=%s next=%s",
                    job_id, account, conversation_id, next_ts,
                )
                return

            if rate_limit_result is not None:
                cooldown_until, cooldown_seconds = rate_limit_result
                next_ts = self._format_harvest_after(
                    cooldown_until + self._jitter_fn(0.5, 3.0)
                )
                with self._db_lock, self._connect() as conn:
                    conn.execute(
                        "UPDATE chatgpt_jobs SET harvest_after=? WHERE job_id=? AND status='running'",
                        (next_ts, job_id),
                    )
                logger.warning(
                    "chatgpt_harvest_rate_limited job_id=%s account=%s conv_id=%s cooldown=%.1fs",
                    job_id, account, conversation_id, cooldown_seconds,
                )
                return
            if status == 200 and raw:
                timed_msgs, complete = self._extract_completed_assistant_replies_with_times(
                    raw, require_complete=True
                )
                base_asst_count = row["base_asst_count"] if "base_asst_count" in row.keys() else None
                submitted_raw = row["submitted_at"] if "submitted_at" in row.keys() else None
                if base_asst_count is not None:
                    try:
                        count_matched = len(timed_msgs) > int(base_asst_count)
                    except (TypeError, ValueError):
                        count_matched = False
                elif is_session_create:
                    count_matched = bool(timed_msgs)
                else:
                    # Fail-Closed: session.send without base_asst_count must prove
                    # recency strictly via time_matched against submitted_at.
                    count_matched = False
                time_matched = False
                if not count_matched and timed_msgs:
                    if submitted_raw:
                        sub_ep = self._cli.parse_utc_epoch(submitted_raw)
                        reply_ep = self._cli.parse_utc_epoch(timed_msgs[-1][0])
                        if sub_ep is not None and reply_ep is not None and reply_ep > sub_ep:
                            time_matched = True
                if complete and timed_msgs and (count_matched or time_matched):
                    reply = timed_msgs[-1][1]
                    snapshot_messages, snapshot_complete = self._normalize_raw_conversation(raw)
                    result = {
                        "conversation_id": conversation_id,
                        "account": account,
                        "response_chars": len(reply),
                        "reply_sha256": hashlib.sha256(reply.encode("utf-8")).hexdigest(),
                        "reply_state": "captured",
                        "reply_source": "async_harvest",
                        "receipt_durable": True,
                    }
                    with self._db_lock, self._connect() as conn:
                        term_at = _now()
                        cur = conn.execute(
                            "UPDATE chatgpt_jobs SET status='succeeded',phase='completed',result_json=?,completed_at=?,harvest_attempts=? WHERE job_id=? AND status='running'",
                            (json.dumps(result), term_at, attempts, job_id),
                        )
                        if cur.rowcount == 1 and not is_session_create:
                            conn.execute(
                                "UPDATE chatgpt_session_send_attempts SET state='FINALIZED',updated_at=? WHERE job_id=? AND state='SUBMITTED'",
                                (term_at, job_id),
                            )
                        if cur.rowcount == 1 and conversation_id:
                            self._upsert_conversation_snapshot_in_conn(
                                conn,
                                conversation_id=conversation_id,
                                tenant_id=row["tenant_id"],
                                principal_id=row["principal_id"],
                                account=account,
                                messages=snapshot_messages,
                                complete=snapshot_complete,
                                source="harvest",
                                source_job_id=job_id,
                                captured_at=term_at,
                            )
                    if cur.rowcount == 1:
                        self._notify_events_dispatcher()
                        try:
                            self._persist_harvest_memory(row, reply, captured_at=term_at)
                        except Exception:
                            logger.exception("chatgpt_harvest_memory_persist_error job_id=%s", job_id)
                    self._notify_job_waiters()
                    logger.info("chatgpt_harvest_succeeded job_id=%s account=%s conv_id=%s attempts=%d chars=%d", job_id, account, conversation_id, attempts, len(reply))
                    return
            backoff_s = self._compute_harvest_backoff_seconds(
                attempts, elapsed_seconds
            )
            next_ts = datetime.fromtimestamp(time.time() + backoff_s, tz=timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
            with self._db_lock, self._connect() as conn:
                conn.execute(
                    "UPDATE chatgpt_jobs SET harvest_attempts=?, harvest_after=? WHERE job_id=? AND status='running'",
                    (attempts, next_ts, job_id),
                )
        except Exception as exc:
            backoff_s = self._compute_harvest_backoff_seconds(
                attempts, elapsed_seconds, is_error=True
            )
            next_ts = datetime.fromtimestamp(time.time() + backoff_s, tz=timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
            with self._db_lock, self._connect() as conn:
                conn.execute(
                    "UPDATE chatgpt_jobs SET harvest_attempts=?, harvest_after=? WHERE job_id=? AND status='running'",
                    (attempts, next_ts, job_id),
                )
            logger.warning("chatgpt_harvest_retry job_id=%s account=%s conv_id=%s attempts=%d exc=%s", job_id, account, conversation_id, attempts, type(exc).__name__)

    def _harvest_session_create_one(
        self, row: Any, attempts: int, elapsed_seconds: float
    ) -> None:
        job_id = row["job_id"]
        conversation_id = row["conversation_id"]
        account = row["resolved_account"]
        attempt_id = row["active_attempt_id"]
        try:
            result = self._reconcile_session_create(
                row, conversation_id=conversation_id
            )
            if isinstance(result, dict) and result.get("_reconcile_pending"):
                self._harvest_wakeup.set()
                return
            if isinstance(result, dict) and result.get("_harvest_pending"):
                cooldown_until = self._get_harvest_cooldown_until(account)
                if result.get("_transient_retry"):
                    backoff_s = self._compute_harvest_backoff_seconds(
                        attempts, elapsed_seconds, is_error=True
                    )
                    next_epoch = time.time() + backoff_s
                    if cooldown_until > next_epoch:
                        next_epoch = cooldown_until + self._jitter_fn(0.5, 3.0)
                    next_ts = self._format_harvest_after(next_epoch)
                    with self._db_lock, self._connect() as conn:
                        cur = conn.execute(
                            """UPDATE chatgpt_jobs
                               SET harvest_attempts=COALESCE(harvest_attempts, 0) + 1,
                                   harvest_after=?
                               WHERE job_id=?
                                 AND status='running'
                                 AND COALESCE(harvest_attempts, 0) < ?""",
                            (
                                next_ts,
                                job_id,
                                CHATGPT_CREATE_RECONCILE_TRANSIENT_MAX_ATTEMPTS,
                            ),
                        )
                    if cur.rowcount == 0:
                        self._record_job_failure_with_busy_retry(
                            job_id,
                            "OUTCOME_UNKNOWN",
                            unknown=True,
                            retryable=False,
                            attempt_id=attempt_id,
                        )
                        for notify in (
                            self._notify_events_dispatcher,
                            self._notify_job_waiters,
                        ):
                            try:
                                notify()
                            except Exception:
                                logger.exception(
                                    "chatgpt_harvest_notify_error job_id=%s",
                                    job_id,
                                )
                else:
                    if cooldown_until > time.time():
                        next_ts = self._format_harvest_after(
                            cooldown_until + self._jitter_fn(0.5, 3.0)
                        )
                    else:
                        backoff_s = self._compute_harvest_backoff_seconds(
                            attempts, elapsed_seconds
                        )
                        next_ts = self._format_harvest_after(time.time() + backoff_s)
                    next_epoch = datetime.fromisoformat(next_ts.replace("Z", "+00:00")).timestamp()
                    if cooldown_until > 0:
                        next_ts = self._format_harvest_after(max(next_epoch, cooldown_until) + self._jitter_fn(0.5, 3.0))
                    with self._db_lock, self._connect() as conn:
                        conn.execute(
                            "UPDATE chatgpt_jobs SET harvest_after=? WHERE job_id=? AND status='running'",
                            (next_ts, job_id),
                        )
                return
            final_conv_id = result.get("conversation_id") or conversation_id
            final_account = result.get("account") or account
            with self._db_lock, self._connect() as conn:
                term_at = _now()
                cur = conn.execute(
                    "UPDATE chatgpt_jobs SET status='succeeded',phase='completed',"
                    "conversation_id=COALESCE(?,conversation_id),resolved_account=?,"
                    "result_json=?,completed_at=?,harvest_attempts=? "
                    "WHERE job_id=? AND status='running' AND active_attempt_id=?",
                    (
                        final_conv_id,
                        final_account,
                        json.dumps(result),
                        term_at,
                        attempts,
                        job_id,
                        attempt_id,
                    ),
                )
            prompt_path = row["prompt_path"]
            if cur.rowcount == 1:
                if prompt_path and self._cleanup_prompt_file(prompt_path):
                    with self._connect() as conn:
                        conn.execute(
                            "UPDATE chatgpt_jobs SET prompt_path=NULL WHERE job_id=? AND prompt_path=?",
                            (job_id, prompt_path),
                        )
                self._notify_events_dispatcher()
            self._notify_job_waiters()
            logger.info(
                "chatgpt_harvest_succeeded job_id=%s account=%s conv_id=%s attempts=%d chars=%d",
                job_id,
                final_account,
                final_conv_id or "-",
                attempts,
                int(result.get("response_chars") or 0),
            )
        except SessionOpsError as exc:
            logger.warning(
                "chatgpt_job_failed job_id=%s op=session.create code=%s retryable=%s",
                job_id,
                exc.code,
                exc.retryable,
            )
            self._record_job_failure_with_busy_retry(
                job_id,
                exc.code,
                unknown=(exc.code == "OUTCOME_UNKNOWN"),
                retryable=exc.retryable,
                attempt_id=attempt_id,
            )
            self._notify_events_dispatcher()
            self._notify_job_waiters()
        except Exception as exc:
            backoff_s = self._compute_harvest_backoff_seconds(
                attempts, elapsed_seconds, is_error=True
            )
            next_epoch = time.time() + backoff_s
            cooldown_until = self._get_harvest_cooldown_until(account)
            if cooldown_until > next_epoch:
                next_epoch = cooldown_until + self._jitter_fn(0.5, 3.0)
            next_ts = self._format_harvest_after(next_epoch)
            with self._db_lock, self._connect() as conn:
                conn.execute(
                    "UPDATE chatgpt_jobs SET harvest_attempts=?, harvest_after=? WHERE job_id=? AND status='running'",
                    (attempts, next_ts, job_id),
                )
            logger.warning(
                "chatgpt_harvest_retry job_id=%s account=%s conv_id=%s attempts=%d exc=%s",
                job_id,
                account,
                conversation_id or "-",
                attempts,
                type(exc).__name__,
            )

    def _extract_completed_assistant_replies(
        self, raw: str, *, require_complete: bool = True
    ) -> tuple[list[str], bool]:
        timed, complete = self._extract_completed_assistant_replies_with_times(
            raw, require_complete=require_complete
        )
        return [txt for _ctime, txt in timed], complete

    def _extract_completed_assistant_replies_with_times(
        self, raw: str, *, require_complete: bool = True
    ) -> tuple[list[tuple[float, str]], bool]:
        """Return completed, user-facing assistant replies from a conversation snapshot.

        Streaming snapshots from ChatGPT expose an assistant node with
        status='in_progress' and end_turn=False/None as soon as the first few
        tokens arrive, and intermediate tool calls use end_turn=False with
        non-'all' recipients (e.g. 'python', 'api_tool.call_tool'). Only
        finished, end-of-turn, user-visible assistant messages should count
        toward harvest completion and base_asst_count.
        """
        rows, complete = self._cli._scan_mapping(raw)
        if require_complete and not complete:
            return [], False
        try:
            data = json.loads(raw) if isinstance(raw, str) else None
        except Exception:
            data = None
        mapping = data.get("mapping") if isinstance(data, dict) else None
        if not isinstance(mapping, dict) or not mapping:
            # Preserve mock/unit-test compatibility when _scan_mapping is patched
            # with synthetic non-mapping or empty-mapping raw payloads.
            fallback = [
                (0.0, txt) for _mid, role, txt in rows
                if role == "assistant" and isinstance(txt, str)
            ]
            return fallback, bool(complete)

        completed: list[tuple[float, str]] = []
        for node in mapping.values():
            if not isinstance(node, dict):
                continue
            msg = node.get("message")
            if not isinstance(msg, dict):
                continue
            author = msg.get("author")
            if not isinstance(author, dict) or author.get("role") != "assistant":
                continue
            if "status" in msg and msg.get("status") != "finished_successfully":
                continue
            if "end_turn" in msg and msg.get("end_turn") is not True:
                continue
            recipient = msg.get("recipient")
            if recipient is not None and recipient != "all":
                continue
            content = msg.get("content")
            if not isinstance(content, dict):
                continue
            ctype = content.get("content_type")
            if ctype in ("thoughts", "reasoning_recap"):
                continue
            parts = content.get("parts")
            if parts is None:
                if ctype in ("code", "text") and isinstance(content.get("text"), str):
                    parts = [content["text"]]
                else:
                    parts = []
            elif not isinstance(parts, list):
                continue
            texts, structured, malformed = self._cli._split_parts(parts)
            if malformed or structured:
                continue
            text = self._cli._assistant_text(texts)
            if not text:
                continue
            _ok, ctime = self._cli._as_ctime(msg.get("create_time"))
            completed.append((ctime, text))
        completed.sort(key=lambda item: item[0])
        return completed, bool(complete)

    def _set_session_send_attempt_state(self, job_id, state):
        """Durably checkpoint generic session.send dispatch and outcome."""
        if not job_id:
            # Direct unit-level execution helpers may omit a persisted Job.
            return
        with self._db_lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute(
                "SELECT state FROM chatgpt_session_send_attempts WHERE job_id=?", (job_id,)
            ).fetchone()
            if current is None:
                job = conn.execute(
                    "SELECT operation,status,idempotency_key FROM chatgpt_jobs WHERE job_id=?", (job_id,)
                ).fetchone()
                if job is None:
                    # Direct adapter unit tests invoke _run_operation without
                    # an admitted durable Job; production dispatch always has one.
                    conn.execute("ROLLBACK")
                    return
                if job["operation"] != "session.send" or job["status"] != "running":
                    raise SessionOpsError("CONFLICT", "session.send durable attempt is missing")
                # Safe lazy seed for legacy/injected running rows. This is
                # committed before dispatch and cannot itself authorize POST.
                conn.execute(
                    "INSERT INTO chatgpt_session_send_attempts(job_id,attempt_id,idempotency_key,state,created_at,updated_at) "
                    "VALUES(?,?,?,'PREPARED',?,?)",
                    (job_id, "ssa_" + uuid.uuid4().hex, job["idempotency_key"], _now(), _now()),
                )
                current = conn.execute(
                    "SELECT state FROM chatgpt_session_send_attempts WHERE job_id=?", (job_id,)
                ).fetchone()
            if current["state"] == state:
                conn.execute("COMMIT")
                return
            changed = conn.execute(
                "UPDATE chatgpt_session_send_attempts SET state=?,updated_at=? WHERE job_id=? AND state=?",
                (state, _now(), job_id, current["state"]),
            )
            if changed.rowcount != 1:
                raise SessionOpsError("CONFLICT", "session.send attempt checkpoint changed concurrently")
            conn.execute("COMMIT")

    def _run_operation(self, row):
        if row["operation"] == "work_item.submit.v1":
            raise SessionOpsError(
                "WORK_ITEM_SUBMIT_DISABLED",
                "WorkItem submit v1 must use the private Attempt-aware worker dispatch",
            )
        tenant_id, principal_id = row["tenant_id"], row["principal_id"]
        requested = row["requested_account"] or "auto"
        prompt_path = row["prompt_path"]
        if row["operation"] == "session.create":
            # Re-check at execution: health can change after enqueue preflight.
            active = self._validate_create_account(requested)
            acct_lock = self._get_account_submit_lock(requested if requested != "auto" else "create_rotation")
            with acct_lock:
                try:
                    # WorkItem context disables anonymous fallback locally; do
                    # not mutate process-global environment for other callers.
                    previous = (self._cli.load_rotation().get("last") or {}).get("conv_id")
                    job_id = row["job_id"]
                    create_result = {}
                    import inspect
                    create_kwargs = {
                        "result_out": create_result,
                        "work_item_context": {
                            "job_id": job_id,
                            "tenant_id": tenant_id,
                            "principal_id": principal_id,
                            "before_post": lambda account, message_id: self.mark_session_create_post_started(
                                job_id, account, message_id, allowed_accounts=active, attempt_id=row["active_attempt_id"]
                            ),
                            "on_submitted": lambda account, message_id, status, _headers: self.mark_session_create_submitted(
                                job_id, account, message_id, status, attempt_id=row["active_attempt_id"]
                            ),
                            "return_after_submitted": True,
                        },
                        "account": None if requested == "auto" else requested,
                    }
                    supports_primary_pool = (
                        "primary_pool"
                        in inspect.signature(
                            self._cli.create_chat_rotating
                        ).parameters
                    )
                    retry_number = 0
                    while True:
                        # For auto, rotate the candidate priority without
                        # changing the durable attempt identity or allowed set.
                        base_pool = active
                        if requested == "auto" and active:
                            now_epoch = time.time()
                            non_cooled = [
                                acct for acct in active
                                if self._get_harvest_cooldown_until(acct) <= now_epoch
                            ]
                            if non_cooled:
                                base_pool = non_cooled
                        candidate_pool = base_pool
                        if requested == "auto" and base_pool and retry_number:
                            offset = retry_number % len(base_pool)
                            candidate_pool = base_pool[offset:] + base_pool[:offset]

                        if supports_primary_pool:
                            create_kwargs["primary_pool"] = candidate_pool
                            exit_code = self._cli.create_chat_rotating(
                                prompt_path, **create_kwargs
                            )
                        else:
                            with self._rotation_lock:
                                previous_pool = self._cli.ROTATION_PRIMARY
                                self._cli.ROTATION_PRIMARY = candidate_pool
                                try:
                                    exit_code = self._cli.create_chat_rotating(
                                        prompt_path, **create_kwargs
                                    )
                                finally:
                                    self._cli.ROTATION_PRIMARY = previous_pool

                        if exit_code != 4:
                            break
                        attempts = create_result.get("attempts") or []
                        last_attempt = attempts[-1] if attempts else {}
                        failure_status = last_attempt.get("status")
                        transient = (
                            last_attempt.get("stage") == "requirements"
                            and last_attempt.get("submitted") is False
                            and (
                                failure_status == 0
                                or (
                                    type(failure_status) is int
                                    and failure_status >= 500
                                )
                            )
                        )
                        if (
                            not transient
                            or retry_number >= self._pre_submit_transient_retries
                            or not self._pre_submit_retry_state_allows(
                                job_id,
                                attempt_id=row["active_attempt_id"],
                                require_prepared_receipt=True,
                            )
                        ):
                            break
                        retry_number += 1
                        delay = self._pre_submit_retry_delay(retry_number)
                        if delay:
                            self._sleep_fn(delay)
                    if exit_code == 5:
                        failure = getattr(self._cli, "LAST_CREATE_FAILURE", None) or {}
                        failed_account = failure.get("account")
                        cooldown_seconds = failure.get("cooldown_seconds")
                        quarantine_targets = (
                            (failed_account,) if failed_account in active else active
                        )
                        for target in quarantine_targets:
                            self._quarantine_account(
                                target,
                                "requirements HTTP 429 cooldown persistence failed; "
                                "conversation POST was not submitted",
                                cooldown_seconds=cooldown_seconds,
                            )
                        raise SessionOpsError(
                            "RESOURCE_EXHAUSTED",
                            "ChatGPT requirements returned HTTP 429 before conversation POST; "
                            "cooldown persistence failed, affected account quarantined, "
                            "and this job will not retry automatically",
                            retryable=False,
                        )
                    if exit_code == 4:
                        raise SessionOpsError(
                            "DEPENDENCY_UNAVAILABLE",
                            "ChatGPT requirements could not be obtained before the conversation POST; "
                            "no remote session create was submitted",
                            retryable=True,
                        )
                    conversation_id = create_result.get("conversation_id")
                    account = create_result.get("account")
                    terminal_cause = create_result.get("terminal_cause")
                    outcomes = create_result.get("outcomes") or {}
                    for failed_account in active:
                        if outcomes.get(failed_account) == 401:
                            self._mark_account_auth_unavailable(
                                failed_account,
                                "ChatGPT session.create upstream HTTP 401; credentials rejected",
                            )
                    if terminal_cause == "RECONCILE_PENDING":
                        peek_conv = (
                            str(conversation_id).lower()
                            if re.fullmatch(
                                r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
                                str(conversation_id or ""),
                                re.IGNORECASE,
                            )
                            else None
                        )
                        if peek_conv:
                            try:
                                with self._db_lock, self._connect() as conn:
                                    conn.execute(
                                        "UPDATE chatgpt_session_create_receipts "
                                        "SET conversation_id=COALESCE(NULLIF(conversation_id,''),?) "
                                        "WHERE job_id=? AND attempt_id=? AND state='SUBMITTED'",
                                        (peek_conv, job_id, row["active_attempt_id"]),
                                    )
                            except Exception:
                                logger.debug(
                                    "chatgpt_create_peek_conv_persist_skipped job_id=%s",
                                    job_id,
                                    exc_info=True,
                                )
                        return {
                            "_reconcile_pending": True,
                            "user_message_id": None,
                            "http_status": 200,
                            "conversation_id": peek_conv,
                        }
                    if terminal_cause == "SUCCESS":
                        if (
                            not re.fullmatch(r"[0-9a-f-]{36}", str(conversation_id or ""))
                            or conversation_id == previous
                            or account not in active
                        ):
                            raise SessionOpsError("OUTCOME_UNKNOWN", "create reported success without a valid new conversation/account binding; do not retry")
                    elif terminal_cause == "HTTP_413":
                        raise SessionOpsError("RESOURCE_EXHAUSTED", "ChatGPT rejected the create payload with HTTP 413; no conversation was created")
                    elif terminal_cause == "THINKING_MODEL_UNAVAILABLE":
                        raise SessionOpsError("DEPENDENCY_UNAVAILABLE", "no eligible account provided the required thinking model")
                    elif terminal_cause in ("ALL_ACCOUNTS_FAILED", "ANON_FALLBACK_BLOCKED") or exit_code == 1:
                        attempted_statuses = [outcomes.get(name) for name in active]
                        state = self._cli.load_rotation()
                        unavailable = state.get("unavailable", {})
                        for failed_account in active:
                            failure_reason = str(unavailable.get(failed_account, {}).get("reason", ""))
                            if outcomes.get(failed_account) is None and "401" in failure_reason:
                                self._mark_account_auth_unavailable(
                                    failed_account,
                                    "ChatGPT session.create upstream HTTP 401; credentials rejected",
                                )
                        result_attempts = (
                            create_result.get("attempts", [])
                            if isinstance(create_result, dict)
                            else []
                        )
                        strict_preflight_403 = bool(result_attempts) and all(
                            isinstance(attempt, dict)
                            and attempt.get("status") == 403
                            and attempt.get("submitted") is False
                            and attempt.get("failure_kind") == "REQUIREMENTS_PREFLIGHT_403"
                            and attempt.get("stage") == "requirements"
                            for attempt in result_attempts
                        )
                        if requested != "auto":
                            status = outcomes.get(requested)
                            reason = str(unavailable.get(requested, {}).get("reason", ""))
                            if status == 429 or (status is None and "429" in reason):
                                raise SessionOpsError("RESOURCE_EXHAUSTED", "explicit account is rate limited and has been cooled down", retryable=True)
                            if status == 401 or (status is None and "401" in reason):
                                raise SessionOpsError("UNAUTHENTICATED", "explicit account credentials are rejected")
                            if status == 403 and strict_preflight_403:
                                raise SessionOpsError(
                                    "DEPENDENCY_UNAVAILABLE",
                                    "ChatGPT requirements preflight rejected the pinned account before conversation POST",
                                    retryable=True,
                                )
                            if status == 403 or (status is None and "403" in reason):
                                raise SessionOpsError("PERMISSION_DENIED", "explicit account is blocked by upstream policy")
                            if (isinstance(status, int) and status >= 500) or "requirements" in reason or "HTTP 5" in reason:
                                raise SessionOpsError("DEPENDENCY_UNAVAILABLE", "ChatGPT requirements preflight failed before conversation POST", retryable=True)
                        if attempted_statuses and all(status == 429 for status in attempted_statuses):
                            raise SessionOpsError(
                                "RESOURCE_EXHAUSTED",
                                "all eligible ChatGPT accounts were rate-limited before conversation POST",
                                retryable=True,
                            )
                        if attempted_statuses and all(status == 401 for status in attempted_statuses):
                            raise SessionOpsError("UNAUTHENTICATED", "all active account credentials are rejected")
                        # A 403 is retryable only when the CLI explicitly
                        # classified every attempted 403 as a requirements
                        # preflight rejection before conversation POST.
                        # Generic account 403s remain permission failures.
                        strict_preflight_403 = strict_preflight_403 and all(
                            status == 403
                            for status in attempted_statuses
                            if status is not None
                        )
                        if strict_preflight_403:
                            raise SessionOpsError(
                                "DEPENDENCY_UNAVAILABLE",
                                "ChatGPT requirements preflight rejected all eligible accounts before conversation POST",
                                retryable=True,
                            )
                        if any(status == 403 for status in attempted_statuses):
                            raise SessionOpsError("PERMISSION_DENIED", "active accounts are blocked by upstream policy")
                        if any(isinstance(status, int) and status >= 500 for status in attempted_statuses):
                            raise SessionOpsError("DEPENDENCY_UNAVAILABLE", "ChatGPT requirements preflight failed before conversation POST", retryable=True)
                        reasons = [str(unavailable.get(name, {}).get("reason", "")) for name in active]
                        if active and all("429" in reason for reason in reasons):
                            raise SessionOpsError("RESOURCE_EXHAUSTED", "all active accounts are rate limited and have been cooled down", retryable=True)
                        if active and all("401" in reason for reason in reasons):
                            raise SessionOpsError("UNAUTHENTICATED", "all active account credentials are rejected")
                        if any("403" in reason for reason in reasons):
                            raise SessionOpsError("PERMISSION_DENIED", "active accounts are blocked by upstream policy")
                        if any("requirements" in reason or "HTTP 5" in reason for reason in reasons):
                            raise SessionOpsError("DEPENDENCY_UNAVAILABLE", "ChatGPT requirements preflight failed before conversation POST", retryable=True)
                        raise SessionOpsError(
                            "DEPENDENCY_UNAVAILABLE",
                            "all account attempts failed before an accepted conversation POST; safe to retry after recovery",
                            retryable=True,
                        )
                    elif terminal_cause == "OUTCOME_UNKNOWN" or exit_code == 2:
                        raise SessionOpsError("OUTCOME_UNKNOWN", "session create may have reached ChatGPT but did not produce a uniquely verified result; do not retry")
                    else:
                        # Compatibility fallback for older CLI adapters that
                        # only return the integer code and rotation state.
                        state = self._cli.load_rotation()
                        last = state.get("last") or {}
                        if exit_code == 0:
                            conversation_id = conversation_id or last.get("conv_id")
                            account = account or last.get("account")
                        if exit_code != 0 or not conversation_id or conversation_id == previous or account not in active:
                            raise SessionOpsError("OUTCOME_UNKNOWN", "session create returned without a uniquely verified result; do not retry")
                    if not conversation_id or conversation_id == previous or account not in active:
                        raise SessionOpsError("OUTCOME_UNKNOWN", "session create returned without a uniquely verified new conversation; do not retry")
                finally:
                    pass
            return self._reconcile_session_create(row, conversation_id=conversation_id)

        conversation_id = row["conversation_id"]
        owner = self._owner(conversation_id, tenant_id, principal_id)
        account = owner["account"]
        if account not in self._active_accounts():
            raise SessionOpsError("RESOURCE_EXHAUSTED", "recorded session account is currently unavailable")
        if requested != "auto" and requested != account:
            raise SessionOpsError("CONFLICT", "requested account does not match the recorded session owner")
        rotation = self._load_rotation_state()
        if self._cli.is_unavailable(rotation, account):
            raise SessionOpsError(
                "RESOURCE_EXHAUSTED",
                "recorded session account is rate limited and cooling down; "
                "conversation ownership prevents account rotation",
                retryable=True,
            )
        api = self._cli.ChatGPTAPI(account=account)
        if self.enable_async_harvest:
            try:
                hist_cooldown_until = None
                base_asst_count = None
                with self._get_harvest_get_lock(account):
                    if self._get_harvest_cooldown_until(account) <= time.time():
                        rate_limit_gen = self._get_harvest_rate_limit_generation(account)
                        try:
                            _ht, hist_raw, hist_status, _he = api.live_tail_once(
                                conversation_id,
                                timeout=CHATGPT_READ_HTTP_TIMEOUT_SECONDS,
                            )
                        finally:
                            self._record_harvest_account_get(account)
                        if hist_status == 429:
                            hist_cooldown_until, _cooldown_seconds = (
                                self._record_harvest_rate_limit(
                                    account,
                                    getattr(api, "last_failure_retry_after", None),
                                )
                            )
                        elif hist_status == 200:
                            self._clear_harvest_rate_limit_strikes(
                                account, rate_limit_gen
                            )
                            if hist_raw:
                                # Reuse this response inside send_prompt instead of
                                # performing another conversation-history GET.
                                api._prefetched_tail_conv_id = conversation_id
                                api._prefetched_tail_raw = hist_raw
                                hist_asst_msgs, _hc = self._extract_completed_assistant_replies(
                                    hist_raw, require_complete=False
                                )
                                base_asst_count = len(hist_asst_msgs)

                # Do SQLite writes only after releasing the per-account GET lock.
                if hist_cooldown_until is not None:
                    harvest_after = self._format_harvest_after(
                        hist_cooldown_until + self._jitter_fn(0.5, 3.0)
                    )
                    with self._db_lock, self._connect() as conn:
                        conn.execute(
                            "UPDATE chatgpt_jobs SET harvest_after=? WHERE job_id=? AND status='running'",
                            (harvest_after, row["job_id"]),
                        )
                if base_asst_count is not None:
                    with self._db_lock, self._connect() as conn:
                        conn.execute(
                            "UPDATE chatgpt_jobs SET base_asst_count=? WHERE job_id=? AND status='running'",
                            (base_asst_count, row["job_id"]),
                        )
            except Exception:
                pass
        if self.enable_async_harvest:
            api.fast_submit = True
            api.last_fast_submit_acked = False
        conv_lock = self._get_conv_lock(conversation_id)
        acct_lock = self._get_account_submit_lock(account)
        send_job_id = row["job_id"] if "job_id" in row.keys() else None
        with conv_lock, acct_lock:
            retry_number = 0
            while True:
                if retry_number > 0:
                    api = self._cli.ChatGPTAPI(account=account)
                    if self.enable_async_harvest:
                        api.fast_submit = True
                        api.last_fast_submit_acked = False
                send_exception = None
                try:
                    # Commit before entering the adapter that may issue POST.
                    # A crash from this point onward is conservatively uncertain.
                    self._set_session_send_attempt_state(send_job_id, "DISPATCH_ARMED")
                    status, path, conv = self._cli.send_prompt(
                        api, conversation_id, prompt_path
                    )
                except Exception as exc:
                    send_exception = exc
                    failure_status = getattr(api, "last_failure_status", None)
                    if failure_status is None:
                        failure_status = getattr(api, "last_status", 0)
                    status = failure_status

                failure_status = getattr(api, "last_failure_status", None)
                effective_status = status if failure_status is None else failure_status
                transient = (
                    self._is_pre_submit_transient_requirements_failure(
                        api, status
                    )
                    and effective_status == 0
                )
                known_not_submitted = self._is_known_not_submitted(api, status)
                may_retry = (
                    transient
                    and retry_number < self._pre_submit_transient_retries
                    and known_not_submitted
                    and self._pre_submit_retry_state_allows(row["job_id"])
                )
                if known_not_submitted:
                    # Persist proof that this dispatch did not reach POST. If
                    # retrying, re-arm through PREPARED in a separate durable
                    # checkpoint; the SQLite transition trigger remains strict.
                    self._set_session_send_attempt_state(send_job_id, "NOT_SUBMITTED")
                if not may_retry:
                    if send_exception is not None:
                        if known_not_submitted:
                            raise self._known_send_failure(api, status) from send_exception
                        raise send_exception
                    break

                # Explicitly transition NOT_SUBMITTED -> PREPARED before the
                # next iteration attempts PREPARED -> DISPATCH_ARMED.
                self._set_session_send_attempt_state(send_job_id, "PREPARED")
                retry_number += 1
                delay = self._pre_submit_retry_delay(retry_number)
                if delay:
                    self._sleep_fn(delay)
        if (
            self.enable_async_harvest
            and status == 200
            and getattr(api, "last_fast_submit_acked", False)
            and getattr(conv, "reply_complete", None) is not True
        ):
            self._store_owner(conversation_id, tenant_id, principal_id, account)
            return {"_harvest_pending": True, "conversation_id": conversation_id, "account": account}
        if status == 429 and self._is_known_not_submitted(api, status):
            # A requirements-preflight 429 is known not-submitted; existing
            # conversations remain pinned, so cool only the bound account.
            cooldown_persisted = self._cooldown_bound_account_after_429(
                account,
                cooldown_seconds=getattr(api, "last_failure_retry_after", None),
            )
            detail = (
                "upstream rejected send with HTTP 429; account cooldown recorded"
                if cooldown_persisted
                else "upstream rejected send with HTTP 429; account quarantined "
                     "because cooldown persistence failed"
            )
            raise SessionOpsError("RESOURCE_EXHAUSTED", detail, retryable=cooldown_persisted)
        if self._is_known_not_submitted(api, status):
            # API certainty is lower-level evidence only. Receipt/Attempt state
            # is separately guarded by the Option A transition trigger; a
            # POST_STARTED receipt is never downgraded by this classification.
            if status == 401:
                self._mark_account_auth_unavailable(
                    account,
                    "ChatGPT upstream HTTP 401 before conversation POST; credentials rejected",
                )
            raise self._known_send_failure(api, status)
        if (
            status != 200
            or getattr(conv, "send_truncated", False)
            or getattr(conv, "reply_complete", None) is not True
        ):
            raise SessionOpsError("OUTCOME_UNKNOWN", "send was not confirmed complete; do not retry automatically")
        reply = getattr(api, "_last_reply_text", None)
        import hashlib
        result = {
            "conversation_id": conversation_id,
            "account": account,
            "response_chars": len(reply) if isinstance(reply, str) else None,
            "reply_sha256": hashlib.sha256(reply.encode("utf-8")).hexdigest() if isinstance(reply, str) else None,
            "reply_state": "captured" if isinstance(reply, str) else "unavailable",
            "reply_source": "upstream_cli" if isinstance(reply, str) else None,
            "receipt_durable": bool(path),
        }
        if isinstance(reply, str) and row["operation"] == "session.send":
            result["_harvest_reply"] = reply
        return result

    def _store_owner(self, conversation_id, tenant_id, principal_id, account):
        with self._db_lock, self._connect() as conn:
            conn.execute("INSERT OR IGNORE INTO chatgpt_session_owners VALUES(?,?,?,?,?)", (conversation_id, tenant_id, principal_id, account, _now()))

    def _owner(self, conversation_id, tenant_id, principal_id):
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM chatgpt_session_owners WHERE conversation_id=?", (conversation_id,)).fetchone()
        if not row or row["tenant_id"] != tenant_id or row["principal_id"] != principal_id:
            raise SessionOpsError("NOT_FOUND", "conversation not found")
        return dict(row)

    def get_job(self, *, principal_id, tenant_id, job_id):
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM chatgpt_jobs WHERE job_id=?", (job_id,)).fetchone()
        if not row or row["tenant_id"] != tenant_id or row["principal_id"] != principal_id:
            raise SessionOpsError("NOT_FOUND", "job not found")
        return self._job_payload_with_diagnostics(row)

    def list_activity_jobs(
        self,
        tenant_id,
        principal_id,
        *,
        recent_window_days=7,
        max_conversations=20,
        max_jobs_per_conversation=3,
    ):
        """Read local Job activity only; this method never contacts ChatGPT."""
        for name, value, maximum in (
            ("recent_window_days", recent_window_days, 30),
            ("max_conversations", max_conversations, 50),
            ("max_jobs_per_conversation", max_jobs_per_conversation, 10),
        ):
            if type(value) is not int or not 1 <= value <= maximum:
                raise SessionOpsError(
                    "INVALID_ARGUMENT", "%s is outside its allowed range" % name
                )
        if not isinstance(tenant_id, str) or not tenant_id:
            raise SessionOpsError("INVALID_ARGUMENT", "tenant_id is required")
        if not isinstance(principal_id, str) or not principal_id:
            raise SessionOpsError("INVALID_ARGUMENT", "principal_id is required")

        generated = datetime.now(timezone.utc)
        cutoff = (
            generated.timestamp() - recent_window_days * 86400
        )
        cutoff_text = datetime.fromtimestamp(
            cutoff, timezone.utc
        ).isoformat().replace("+00:00", "Z")
        as_of = generated.isoformat().replace("+00:00", "Z")
        where = """
            tenant_id = ? AND principal_id = ?
            AND (
                status IN ('queued', 'running')
                OR outcome_unknown = 1
                OR created_at >= ?
            )
        """
        identity = (tenant_id, principal_id, cutoff_text)

        def project(row):
            created = datetime.fromisoformat(
                row["created_at"].replace("Z", "+00:00")
            )
            age = max(0, int((generated - created).total_seconds()))
            status = row["status"]
            queued_threshold, running_threshold = self._stall_thresholds()
            stale = (
                (status == "queued" and age > queued_threshold)
                or (status == "running" and age > running_threshold)
            )
            return {
                "job_id": row["job_id"],
                "operation": row["operation"],
                "status": status,
                "created_at": row["created_at"],
                "started_at": row["started_at"],
                "completed_at": row["completed_at"],
                "outcome_unknown": bool(row["outcome_unknown"]),
                "age_seconds": age,
                "stale_hint": stale,
            }

        with self._connect() as conn:
            total_conversations, total_conversation_jobs = conn.execute(
                """
                SELECT COUNT(DISTINCT conversation_id), COUNT(*)
                FROM chatgpt_jobs
                WHERE """ + where + """
                  AND conversation_id IS NOT NULL
                """,
                identity,
            ).fetchone()
            conversation_rows = conn.execute(
                """
                SELECT conversation_id,
                       MAX(created_at) AS last_job_at,
                       COUNT(*) AS total_job_count,
                       SUM(CASE WHEN status IN ('queued','running')
                                      OR outcome_unknown = 1
                                THEN 1 ELSE 0 END) AS unresolved_job_count
                FROM chatgpt_jobs
                WHERE """ + where + """
                  AND conversation_id IS NOT NULL
                GROUP BY conversation_id
                ORDER BY last_job_at DESC, conversation_id DESC
                LIMIT ?
                """,
                (*identity, max_conversations),
            ).fetchall()
            conversations = []
            for group in conversation_rows:
                rows = conn.execute(
                    """
                    SELECT job_id, operation, status, created_at,
                           started_at, completed_at, outcome_unknown
                    FROM chatgpt_jobs
                    WHERE """ + where + """
                      AND conversation_id = ?
                    ORDER BY CASE
                                 WHEN status IN ('queued','running')
                                      OR outcome_unknown = 1 THEN 0
                                 ELSE 1
                             END ASC,
                             created_at DESC, job_id DESC
                    LIMIT ?
                    """,
                    (*identity, group["conversation_id"],
                     max_jobs_per_conversation),
                ).fetchall()
                conversations.append({
                    "conversation_id": group["conversation_id"],
                    "last_job_at": group["last_job_at"],
                    "total_job_count": int(group["total_job_count"]),
                    "unresolved_job_count": int(
                        group["unresolved_job_count"] or 0
                    ),
                    "jobs": [project(row) for row in rows],
                })

            pending_total = conn.execute(
                "SELECT COUNT(*) FROM chatgpt_jobs WHERE " + where
                + " AND conversation_id IS NULL",
                identity,
            ).fetchone()[0]
            pending_rows = conn.execute(
                """
                SELECT job_id, operation, status, created_at,
                       started_at, completed_at, outcome_unknown
                FROM chatgpt_jobs
                WHERE """ + where + """
                  AND conversation_id IS NULL
                ORDER BY CASE
                             WHEN status IN ('queued','running')
                                  OR outcome_unknown = 1 THEN 0
                             ELSE 1
                         END ASC,
                         created_at DESC, job_id DESC
                LIMIT ?
                """,
                (*identity, max_jobs_per_conversation),
            ).fetchall()

        omitted_conversations = max(0, int(total_conversations) - len(conversation_rows))
        omitted_jobs = (
            int(total_conversation_jobs)
            - sum(len(conversation["jobs"]) for conversation in conversations)
            + int(pending_total)
            - len(pending_rows)
        )
        return {
            "conversations": conversations,
            "pending_conversation_jobs": [project(row) for row in pending_rows],
            "omitted_counts": {
                "conversations": omitted_conversations,
                "jobs": omitted_jobs,
            },
            "truncated": bool(omitted_conversations or omitted_jobs),
            "as_of": as_of,
        }

    def wait_jobs(
        self,
        *,
        principal_id,
        tenant_id,
        job_ids,
        timeout_seconds=180,
        wait_mode="all",
        include_reply=True,
        wait_cursor=None,
    ):
        import base64
        import binascii

        started = time.monotonic()
        if (
            isinstance(job_ids, (str, bytes))
            or not isinstance(job_ids, (list, tuple))
            or not 1 <= len(job_ids) <= 16
        ):
            raise SessionOpsError("INVALID_ARGUMENT", "job_ids must contain between 1 and 16 job IDs")
        job_id_pattern = r"cgj_[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
        if any(not isinstance(jid, str) or re.fullmatch(job_id_pattern, jid) is None for jid in job_ids):
            raise SessionOpsError("INVALID_ARGUMENT", "job_ids contains an invalid job ID")
        if len(set(job_ids)) != len(job_ids):
            raise SessionOpsError("INVALID_ARGUMENT", "job_ids must contain unique job IDs")
        if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, int) or not 1 <= timeout_seconds <= 240:
            raise SessionOpsError("INVALID_ARGUMENT", "timeout_seconds must be an integer between 1 and 240")
        if wait_mode not in ("all", "any"):
            raise SessionOpsError("INVALID_ARGUMENT", "wait_mode must be all or any")
        if not isinstance(include_reply, bool):
            raise SessionOpsError("INVALID_ARGUMENT", "include_reply must be a boolean")

        canonical_job_ids = sorted(job_ids)
        cursor_versions = None
        if wait_cursor is not None:
            try:
                if (
                    not isinstance(wait_cursor, str)
                    or not 1 <= len(wait_cursor) <= 4096
                    or re.fullmatch(r"[A-Za-z0-9_-]+", wait_cursor) is None
                ):
                    raise ValueError("invalid cursor encoding")
                padded = wait_cursor + ("=" * ((4 - len(wait_cursor) % 4) % 4))
                decoded = base64.b64decode(
                    padded.encode("ascii"),
                    altchars=b"-_",
                    validate=True,
                )
                cursor_payload = json.loads(decoded.decode("utf-8"))
                if (
                    not isinstance(cursor_payload, dict)
                    or set(cursor_payload) != {
                        "v",
                        "tenant_id",
                        "principal_id",
                        "job_ids",
                        "terminal_versions",
                    }
                    or cursor_payload["v"] != 1
                    or isinstance(cursor_payload["v"], bool)
                    or cursor_payload["tenant_id"] != tenant_id
                    or cursor_payload["principal_id"] != principal_id
                    or cursor_payload["job_ids"] != canonical_job_ids
                    or not isinstance(cursor_payload["terminal_versions"], dict)
                    or set(cursor_payload["terminal_versions"]) != set(canonical_job_ids)
                ):
                    raise ValueError("cursor identity or job set mismatch")
                cursor_versions = cursor_payload["terminal_versions"]
                if any(
                    isinstance(version, bool)
                    or not isinstance(version, int)
                    or version < 0
                    for version in cursor_versions.values()
                ):
                    raise ValueError("invalid terminal version watermark")
            except (ValueError, TypeError, KeyError, UnicodeError, binascii.Error):
                raise SessionOpsError("INVALID_ARGUMENT", "wait_cursor is invalid or does not match this caller and job set")

        initial_snapshots = [
            self.get_job(principal_id=principal_id, tenant_id=tenant_id, job_id=jid)
            for jid in job_ids
        ]
        if cursor_versions is not None:
            for job in initial_snapshots:
                current_version = job.get("terminal_version")
                if (
                    isinstance(current_version, bool)
                    or not isinstance(current_version, int)
                    or current_version < cursor_versions[job["job_id"]]
                ):
                    raise SessionOpsError("INVALID_ARGUMENT", "wait_cursor terminal version watermark is ahead of the current job")

        deadline = started + timeout_seconds
        terminal_states = frozenset(("succeeded", "failed"))
        timed_out = False

        with self._job_waiters:
            while True:
                snapshots = [
                    self.get_job(principal_id=principal_id, tenant_id=tenant_id, job_id=jid)
                    for jid in job_ids
                ]
                terminal_count = sum(1 for j in snapshots if j["status"] in terminal_states)
                completed = (terminal_count >= 1) if wait_mode == "any" else (terminal_count == len(job_ids))
                if completed:
                    break
                if self._closed:
                    timed_out = True
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                self._job_waiters.wait(timeout=min(remaining, 1.0))

        if include_reply and not timed_out:
            reply_jobs = [
                job for job in snapshots
                if job["status"] == "succeeded" and job.get("conversation_id")
            ]
            total_budget = (
                24576 if len(reply_jobs) == 1 else 32768
            )
            reply_budget = (
                total_budget // len(reply_jobs) if reply_jobs else 0
            )
            for job in reply_jobs:
                if time.monotonic() - started >= 245.0:
                    break
                if reply_budget < 256:
                    job["latest_reply"] = ""
                    job["reply_truncated"] = True
                    job["latest_reply_truncated"] = True
                    continue
                try:
                    remaining_reply_budget = max(
                        1.0, min(10.0, 245.0 - (time.monotonic() - started))
                    )
                    conversation = self.read_session(
                        principal_id=principal_id,
                        tenant_id=tenant_id,
                        conversation_id=job["conversation_id"],
                        limit=50,
                        _refresh_timeout_seconds=remaining_reply_budget,
                    )
                    messages = conversation.get("messages", [])
                    if not isinstance(messages, list):
                        continue
                    latest_reply = None
                    upstream_truncated = False
                    for message in reversed(messages):
                        if (
                            isinstance(message, dict)
                            and message.get("role") == "assistant"
                            and isinstance(message.get("content"), str)
                        ):
                            latest_reply = message["content"]
                            upstream_truncated = bool(message.get("content_truncated", False))
                            break
                    if latest_reply is None:
                        continue
                    reply, _chars, truncated, _raw_bytes, _json_bytes = (
                        _utf8_prefix_by_budget(latest_reply, reply_budget)
                    )
                    final_truncated = upstream_truncated or truncated
                    job["latest_reply"] = reply
                    job["reply_truncated"] = final_truncated
                    job["latest_reply_truncated"] = final_truncated
                except Exception:
                    continue

        terminal_versions = {}
        for job in snapshots:
            version = job.get("terminal_version")
            if isinstance(version, bool) or not isinstance(version, int) or version < 0:
                raise SessionOpsError("DEPENDENCY_UNAVAILABLE", "job terminal_version is malformed")
            terminal_versions[job["job_id"]] = version

        cursor_payload = {
            "v": 1,
            "tenant_id": tenant_id,
            "principal_id": principal_id,
            "job_ids": canonical_job_ids,
            "terminal_versions": {
                job_id: terminal_versions[job_id]
                for job_id in canonical_job_ids
            },
        }
        cursor_bytes = json.dumps(
            cursor_payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        next_cursor = base64.urlsafe_b64encode(cursor_bytes).decode("ascii").rstrip("=")

        elapsed = time.monotonic() - started
        return {
            "timed_out": timed_out,
            "wait_mode": wait_mode,
            "elapsed_seconds": round(elapsed, 3),
            "jobs": snapshots,
            "wait_cursor": next_cursor,
            "next_poll_after_ms": 1000 if timed_out else 0,
        }

    @staticmethod
    def _job_payload(row):
        result = dict(row)
        return {
            "job_id": result["job_id"],
            "operation": result["operation"],
            "status": result["status"],
            "terminal_version": int(result["terminal_version"]),
            "conversation_id": result["conversation_id"],
            "created_at": result["created_at"],
            "started_at": result["started_at"],
            "completed_at": result["completed_at"],
            "result": json.loads(result["result_json"]) if result["result_json"] else None,
            "error": json.loads(result["error_json"]) if result["error_json"] else None,
            "outcome_unknown": bool(result["outcome_unknown"]),
        }

    @staticmethod
    def _stall_thresholds() -> tuple[int, int]:
        try:
            queued = int(
                os.getenv(
                    "SO_MCP_STALL_QUEUED_SECONDS",
                    str(CHATGPT_STALL_QUEUED_THRESHOLD_SECONDS),
                )
            )
        except (TypeError, ValueError):
            queued = CHATGPT_STALL_QUEUED_THRESHOLD_SECONDS
        try:
            running = int(
                os.getenv(
                    "SO_MCP_STALL_RUNNING_SECONDS",
                    str(CHATGPT_STALL_RUNNING_THRESHOLD_SECONDS),
                )
            )
        except (TypeError, ValueError):
            running = CHATGPT_STALL_RUNNING_THRESHOLD_SECONDS
        return max(1, queued), max(1, running)

    @staticmethod
    def _parse_iso_utc(raw_ts: str | None) -> datetime | None:
        if not raw_ts or not isinstance(raw_ts, str):
            return None
        try:
            dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except (TypeError, ValueError, OverflowError):
            return None

    def _job_payload_with_diagnostics(self, row) -> dict[str, Any]:
        payload = self._job_payload(row)
        row_dict = dict(row)
        status = payload["status"]
        now_dt = datetime.now(timezone.utc)
        created_dt = self._parse_iso_utc(payload.get("created_at"))
        started_dt = self._parse_iso_utc(payload.get("started_at"))
        completed_dt = self._parse_iso_utc(payload.get("completed_at"))
        if status in ("succeeded", "failed"):
            ref_start = created_dt
            ref_end = completed_dt or now_dt
        elif status == "running":
            ref_start = started_dt or created_dt
            ref_end = now_dt
        else:
            ref_start = created_dt
            ref_end = now_dt
        elapsed_seconds = (
            max(0, int((ref_end - ref_start).total_seconds()))
            if ref_start is not None
            else None
        )
        age_seconds = (
            max(0, int((ref_end - created_dt).total_seconds()))
            if created_dt is not None
            else elapsed_seconds
        )
        phase = row_dict.get("phase")
        harvest_attempts = int(row_dict.get("harvest_attempts") or 0)
        next_harvest_at = row_dict.get("harvest_after")
        account = row_dict.get("resolved_account") or row_dict.get("requested_account")
        if account == "auto":
            account = None

        worker_heartbeat_stale: bool | None = None
        account_cooldown_remaining: float | None = None
        stall_warning = False
        stall_reason: str | None = None

        if status in ("queued", "running"):
            hb = self.worker_heartbeat_snapshot()
            if self.execution_mode == "gateway":
                worker_heartbeat_stale = bool(not hb.get("present") or hb.get("stale"))
            elif hb.get("present"):
                worker_heartbeat_stale = bool(hb.get("stale"))
            else:
                worker_heartbeat_stale = False
            account_cooldown_remaining = self._read_account_cooldown_remaining_seconds(
                account, worker_stale=bool(worker_heartbeat_stale)
            )
            if (
                self.execution_mode != "gateway"
                and account
                and (account_cooldown_remaining is None or account_cooldown_remaining <= 0.0)
            ):
                mem_until = self._get_harvest_cooldown_until(account)
                if mem_until > time.time():
                    account_cooldown_remaining = round(mem_until - time.time(), 1)
            queued_threshold, running_threshold = self._stall_thresholds()
            if worker_heartbeat_stale:
                stall_warning = True
                stall_reason = "worker_heartbeat_stale"
            elif account_cooldown_remaining is not None and account_cooldown_remaining > 0.0:
                stall_warning = True
                stall_reason = "account_cooldown"
            elif status == "queued" and elapsed_seconds is not None and elapsed_seconds > queued_threshold:
                stall_warning = True
                stall_reason = "queued_exceeded_threshold"
            elif (
                status == "running"
                and (
                    (elapsed_seconds is not None and elapsed_seconds > running_threshold)
                    or (age_seconds is not None and age_seconds > running_threshold)
                )
            ):
                stall_warning = True
                stall_reason = "running_exceeded_threshold"

        payload["phase"] = phase if isinstance(phase, str) else None
        payload["elapsed_seconds"] = elapsed_seconds
        payload["age_seconds"] = age_seconds
        payload["harvest_attempts"] = harvest_attempts
        payload["next_harvest_at"] = next_harvest_at if isinstance(next_harvest_at, str) else None
        payload["worker_heartbeat_stale"] = worker_heartbeat_stale
        payload["account_cooldown_remaining_seconds"] = account_cooldown_remaining
        payload["stall_warning"] = stall_warning
        payload["stall_reason"] = stall_reason
        return payload

    def _normalize_raw_conversation(self, raw: str) -> tuple[list[dict[str, Any]], bool]:
        rows, complete = self._cli._scan_mapping(raw)
        messages: list[dict[str, Any]] = []
        for row_message_id, role, content in rows:
            row_message_id = str(row_message_id) if row_message_id is not None else ""
            if role not in ("user", "assistant", "system", "tool") or not row_message_id:
                continue
            if not isinstance(content, str):
                raise SessionOpsError(
                    "DEPENDENCY_UNAVAILABLE", "conversation message content is malformed"
                )
            messages.append({
                "message_id": row_message_id,
                "role": role,
                "content": content,
                "created_at": None,
            })
        return messages, bool(complete)

    def _upsert_conversation_snapshot_in_conn(
        self,
        conn,
        *,
        conversation_id: str,
        tenant_id: str,
        principal_id: str,
        account: str,
        messages: list[dict[str, Any]],
        complete: bool,
        source: str,
        source_job_id: str | None = None,
        captured_at: str | None = None,
    ) -> bool:
        bounded_messages, trimmed = self._bound_snapshot_messages(
            messages, max_bytes=CHATGPT_SNAPSHOT_MAX_BYTES
        )
        serialized = json.dumps(bounded_messages, ensure_ascii=False, separators=(",", ":"))
        if trimmed:
            logger.warning(
                "chatgpt_snapshot_trimmed_to_budget conv_id=%s original_msgs=%d kept_msgs=%d bytes=%d limit=%d",
                conversation_id,
                len(messages),
                len(bounded_messages),
                len(serialized.encode("utf-8")),
                CHATGPT_SNAPSHOT_MAX_BYTES,
            )
            complete = False
        ts = captured_at or datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chatgpt_conversation_snapshots'"
        ).fetchone()
        if has_table is None:
            logger.warning(
                "chatgpt_snapshot_table_missing conv_id=%s source=%s",
                conversation_id,
                source,
            )
            return False
        existing = conn.execute(
            "SELECT tenant_id, principal_id, account, snapshot_epoch, snapshot_seq "
            "FROM chatgpt_conversation_snapshots WHERE conversation_id=?",
            (conversation_id,),
        ).fetchone()
        if existing is None:
            epoch = 1
            seq = 1
        elif (
            existing["tenant_id"] != tenant_id
            or existing["principal_id"] != principal_id
            or existing["account"] != account
        ):
            epoch = int(existing["snapshot_epoch"] or 1) + 1
            seq = 1
        else:
            epoch = int(existing["snapshot_epoch"] or 1)
            seq = int(existing["snapshot_seq"] or 0) + 1
        conn.execute(
            """INSERT INTO chatgpt_conversation_snapshots(
                   conversation_id, tenant_id, principal_id, account,
                   schema_version, snapshot_epoch, snapshot_seq,
                   messages_json, complete, source, source_job_id, captured_at
               ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(conversation_id) DO UPDATE SET
                   tenant_id = excluded.tenant_id,
                   principal_id = excluded.principal_id,
                   account = excluded.account,
                   schema_version = excluded.schema_version,
                   snapshot_epoch = excluded.snapshot_epoch,
                   snapshot_seq = excluded.snapshot_seq,
                   messages_json = excluded.messages_json,
                   complete = excluded.complete,
                   source = excluded.source,
                   source_job_id = excluded.source_job_id,
                   captured_at = excluded.captured_at""",
            (
                conversation_id,
                tenant_id,
                principal_id,
                account,
                CHATGPT_SNAPSHOT_SCHEMA_VERSION,
                epoch,
                seq,
                serialized,
                1 if complete else 0,
                source,
                source_job_id,
                ts,
            ),
        )
        return True

    @staticmethod
    def _bound_snapshot_messages(
        messages: list[dict[str, Any]], *, max_bytes: int = CHATGPT_SNAPSHOT_MAX_BYTES
    ) -> tuple[list[dict[str, Any]], bool]:
        serialized = json.dumps(messages, ensure_ascii=False, separators=(",", ":"))
        if len(serialized.encode("utf-8")) <= max_bytes:
            return messages, False
        if not messages:
            return [], False
        # Keep the newest tail window of complete messages that fits within max_bytes.
        kept: list[dict[str, Any]] = []
        for idx in range(len(messages) - 1, -1, -1):
            candidate = [messages[idx], *kept]
            cand_bytes = len(
                json.dumps(candidate, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            )
            if cand_bytes <= max_bytes:
                kept = candidate
            else:
                break
        if kept:
            return kept, True
        # Even the single newest message exceeds max_bytes: bound its content safely.
        newest = dict(messages[-1])
        shell = dict(newest)
        shell["content"] = ""
        shell_bytes = len(
            json.dumps([shell], ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        )
        content_budget = max(0, max_bytes - shell_bytes - 32)
        raw_content = newest.get("content") if isinstance(newest.get("content"), str) else ""
        prefix, _consumed, _trunc, _raw_used, _json_used = _utf8_prefix_by_budget(
            raw_content, content_budget
        )
        newest["content"] = prefix
        return [newest], True

    def _evict_stale_snapshots(self, *, max_rows: int = 200) -> int:
        if self.execution_mode == "gateway" or self._closed:
            return 0
        try:
            ttl_days = max(
                1,
                int(os.getenv("SO_MCP_SNAPSHOT_TTL_DAYS", str(CHATGPT_SNAPSHOT_TTL_DAYS))),
            )
        except (TypeError, ValueError):
            ttl_days = CHATGPT_SNAPSHOT_TTL_DAYS
        try:
            max_total_bytes = max(
                1024 * 1024,
                int(
                    os.getenv(
                        "SO_MCP_SNAPSHOT_MAX_TOTAL_BYTES",
                        str(CHATGPT_SNAPSHOT_MAX_TOTAL_BYTES),
                    )
                ),
            )
        except (TypeError, ValueError):
            max_total_bytes = CHATGPT_SNAPSHOT_MAX_TOTAL_BYTES
        cutoff_ts = (
            datetime.now(timezone.utc) - timedelta(days=ttl_days)
        ).isoformat(timespec="seconds").replace("+00:00", "Z")
        evicted = 0
        with self._db_lock, self._connect() as conn:
            has_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chatgpt_conversation_snapshots'"
            ).fetchone()
            if has_table is None:
                return 0
            # 1. TTL-based eviction excluding conversations with active jobs or refresh requests.
            ttl_rows = conn.execute(
                """SELECT s.conversation_id
                   FROM chatgpt_conversation_snapshots s
                   WHERE s.captured_at < ?
                     AND NOT EXISTS (
                         SELECT 1 FROM chatgpt_jobs j
                         WHERE j.conversation_id = s.conversation_id
                           AND j.status IN ('queued', 'running')
                     )
                     AND NOT EXISTS (
                         SELECT 1 FROM chatgpt_snapshot_refresh_requests r
                         WHERE r.conversation_id = s.conversation_id
                           AND r.status IN ('pending', 'running')
                     )
                   ORDER BY s.captured_at ASC
                   LIMIT ?""",
                (cutoff_ts, max_rows),
            ).fetchall()
            if ttl_rows:
                ids = [(r["conversation_id"],) for r in ttl_rows]
                conn.executemany(
                    "DELETE FROM chatgpt_conversation_snapshots WHERE conversation_id=? AND captured_at < ?",
                    [(cid, cutoff_ts) for (cid,) in ids],
                )
                evicted += len(ids)
            # 2. Total storage budget eviction (oldest captured_at first, bounded batch).
            total_bytes = conn.execute(
                "SELECT COALESCE(SUM(LENGTH(CAST(messages_json AS BLOB))), 0) FROM chatgpt_conversation_snapshots"
            ).fetchone()[0]
            if int(total_bytes or 0) > max_total_bytes and evicted < max_rows:
                remaining_budget = max_rows - evicted
                candidates = conn.execute(
                    """SELECT s.conversation_id, LENGTH(CAST(s.messages_json AS BLOB)) AS sz
                       FROM chatgpt_conversation_snapshots s
                       WHERE NOT EXISTS (
                           SELECT 1 FROM chatgpt_jobs j
                           WHERE j.conversation_id = s.conversation_id
                             AND j.status IN ('queued', 'running')
                       )
                       AND NOT EXISTS (
                           SELECT 1 FROM chatgpt_snapshot_refresh_requests r
                           WHERE r.conversation_id = s.conversation_id
                             AND r.status IN ('pending', 'running')
                       )
                       ORDER BY s.captured_at ASC
                       LIMIT ?""",
                    (remaining_budget,),
                ).fetchall()
                to_delete = []
                running_total = int(total_bytes)
                for cand in candidates:
                    if running_total <= max_total_bytes:
                        break
                    to_delete.append((cand["conversation_id"],))
                    running_total -= int(cand["sz"] or 0)
                if to_delete:
                    conn.executemany(
                        "DELETE FROM chatgpt_conversation_snapshots WHERE conversation_id=?",
                        to_delete,
                    )
                    evicted += len(to_delete)
        return evicted

    def _is_snapshot_fresh(
        self, conn, snap_row, *, conversation_id: str, tenant_id: str, principal_id: str, account: str
    ) -> bool:
        if snap_row is None:
            return False
        if (
            snap_row["tenant_id"] != tenant_id
            or snap_row["principal_id"] != principal_id
            or snap_row["account"] != account
            or int(snap_row["schema_version"] or 0) != CHATGPT_SNAPSHOT_SCHEMA_VERSION
        ):
            return False
        in_flight = conn.execute(
            "SELECT 1 FROM chatgpt_jobs "
            "WHERE conversation_id=? AND status IN ('queued','running') LIMIT 1",
            (conversation_id,),
        ).fetchone()
        if in_flight is not None:
            return False
        latest_job = conn.execute(
            "SELECT job_id, completed_at FROM chatgpt_jobs "
            "WHERE conversation_id=? AND status='succeeded' "
            "ORDER BY completed_at DESC, job_id DESC LIMIT 1",
            (conversation_id,),
        ).fetchone()
        if latest_job is not None:
            if snap_row["source_job_id"] == latest_job["job_id"]:
                return True
            if snap_row["source"] not in ("refresh", "direct_read"):
                return False
            snap_dt = self._parse_iso_utc(snap_row["captured_at"])
            job_dt = self._parse_iso_utc(latest_job["completed_at"])
            if snap_dt is None or job_dt is None:
                return False
            return snap_dt > job_dt
        return snap_row["source"] in ("harvest", "refresh", "direct_read")

    def _enqueue_snapshot_refresh(
        self, *, conversation_id: str, tenant_id: str, principal_id: str, account: str
    ) -> int:
        now_ts = _now()
        with self._db_lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT status, request_gen, lease_expires_at "
                "FROM chatgpt_snapshot_refresh_requests WHERE conversation_id=?",
                (conversation_id,),
            ).fetchone()
            if existing is None:
                conn.execute(
                    """INSERT INTO chatgpt_snapshot_refresh_requests(
                           conversation_id, tenant_id, principal_id, account,
                           status, request_gen, completed_gen, failed_gen,
                           claim_token, lease_expires_at, rerun_requested,
                           error_code, error_detail, retryable,
                           requested_at, updated_at, completed_at
                       ) VALUES(?, ?, ?, ?, 'pending', 1, 0, 0, NULL, NULL, 0, NULL, NULL, 0, ?, ?, NULL)""",
                    (conversation_id, tenant_id, principal_id, account, now_ts, now_ts),
                )
                target_gen = 1
            elif existing["status"] == "pending":
                target_gen = int(existing["request_gen"] or 1)
                conn.execute(
                    "UPDATE chatgpt_snapshot_refresh_requests "
                    "SET tenant_id=?, principal_id=?, account=?, updated_at=? "
                    "WHERE conversation_id=?",
                    (tenant_id, principal_id, account, now_ts, conversation_id),
                )
            elif existing["status"] == "running":
                lease_dt = self._parse_iso_utc(existing["lease_expires_at"])
                lease_expired = lease_dt is None or lease_dt.timestamp() <= time.time()
                target_gen = int(existing["request_gen"] or 1) + 1
                if lease_expired:
                    conn.execute(
                        """UPDATE chatgpt_snapshot_refresh_requests
                           SET tenant_id=?, principal_id=?, account=?,
                               status='pending', request_gen=?, claim_token=NULL,
                               lease_expires_at=NULL, rerun_requested=0,
                               error_code=NULL, error_detail=NULL, retryable=0,
                               requested_at=?, updated_at=?, completed_at=NULL
                           WHERE conversation_id=?""",
                        (tenant_id, principal_id, account, target_gen, now_ts, now_ts, conversation_id),
                    )
                else:
                    cur = conn.execute(
                        """UPDATE chatgpt_snapshot_refresh_requests
                           SET tenant_id=?, principal_id=?, account=?,
                               request_gen=?, rerun_requested=1, updated_at=?
                           WHERE conversation_id=? AND status='running'""",
                        (tenant_id, principal_id, account, target_gen, now_ts, conversation_id),
                    )
                    if cur.rowcount == 0:
                        conn.execute(
                            """UPDATE chatgpt_snapshot_refresh_requests
                               SET tenant_id=?, principal_id=?, account=?,
                                   status='pending', request_gen=?, claim_token=NULL,
                                   lease_expires_at=NULL, rerun_requested=0,
                                   error_code=NULL, error_detail=NULL, retryable=0,
                                   requested_at=?, updated_at=?, completed_at=NULL
                               WHERE conversation_id=?""",
                            (
                                tenant_id, principal_id, account,
                                target_gen, now_ts, now_ts, conversation_id,
                            ),
                        )
            else:
                target_gen = int(existing["request_gen"] or 1) + 1
                conn.execute(
                    """UPDATE chatgpt_snapshot_refresh_requests
                       SET tenant_id=?, principal_id=?, account=?,
                           status='pending', request_gen=?, claim_token=NULL,
                           lease_expires_at=NULL, rerun_requested=0,
                           error_code=NULL, error_detail=NULL, retryable=0,
                           requested_at=?, updated_at=?, completed_at=NULL
                       WHERE conversation_id=?""",
                    (tenant_id, principal_id, account, target_gen, now_ts, now_ts, conversation_id),
                )
            conn.commit()
        if self.execution_mode != "gateway":
            self._harvest_wakeup.set()
        return target_gen

    def _process_snapshot_refresh_requests(self) -> int:
        if self.execution_mode == "gateway" or self._closed:
            return 0
        now_ts = _now()
        with self._db_lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            due_rows = conn.execute(
                """SELECT * FROM chatgpt_snapshot_refresh_requests
                   WHERE status='pending'
                      OR (status='running' AND (lease_expires_at IS NULL OR lease_expires_at <= ?))
                   ORDER BY requested_at ASC
                   LIMIT 10""",
                (now_ts,),
            ).fetchall()
            conn.commit()

        processed = 0
        for row in due_rows:
            if self._closed:
                break
            conv_id = row["conversation_id"]
            account = row["account"]
            if self._get_harvest_pacing_until(account) > time.time():
                continue

            with self._harvest_in_flight_lock:
                if conv_id in self._snapshot_refresh_in_flight_conversations:
                    continue
                self._snapshot_refresh_in_flight_conversations.add(conv_id)

            claim_token = str(uuid.uuid4())
            lease_until = self._format_harvest_after(
                time.time() + CHATGPT_SNAPSHOT_REFRESH_LEASE_SECONDS
            )
            claim_ts = _now()
            try:
                with self._db_lock, self._connect() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    cur = conn.execute(
                        """UPDATE chatgpt_snapshot_refresh_requests
                           SET status='running', claim_token=?, lease_expires_at=?, updated_at=?
                           WHERE conversation_id=?
                             AND (status='pending'
                                  OR (status='running' AND (lease_expires_at IS NULL OR lease_expires_at <= ?)))""",
                        (claim_token, lease_until, claim_ts, conv_id, claim_ts),
                    )
                    claimed_row = (
                        conn.execute(
                            "SELECT * FROM chatgpt_snapshot_refresh_requests "
                            "WHERE conversation_id=? AND claim_token=?",
                            (conv_id, claim_token),
                        ).fetchone()
                        if cur.rowcount == 1
                        else None
                    )
                    conn.commit()
            except BaseException:
                with self._harvest_in_flight_lock:
                    self._snapshot_refresh_in_flight_conversations.discard(conv_id)
                raise

            if claimed_row is None:
                with self._harvest_in_flight_lock:
                    self._snapshot_refresh_in_flight_conversations.discard(conv_id)
                continue

            executor = self._get_harvest_executor()
            if executor is None:
                try:
                    self._release_snapshot_refresh_claim(conv_id, claim_token)
                finally:
                    with self._harvest_in_flight_lock:
                        self._snapshot_refresh_in_flight_conversations.discard(conv_id)
                continue

            try:
                executor.submit(
                    self._run_claimed_snapshot_refresh,
                    claimed_row,
                    claim_token,
                )
            except Exception:
                try:
                    self._release_snapshot_refresh_claim(conv_id, claim_token)
                finally:
                    with self._harvest_in_flight_lock:
                        self._snapshot_refresh_in_flight_conversations.discard(conv_id)
                continue
            processed += 1

        return processed

    def _release_snapshot_refresh_claim(
        self, conversation_id: str, claim_token: str
    ) -> None:
        now_ts = _now()
        with self._db_lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """UPDATE chatgpt_snapshot_refresh_requests
                   SET status='pending', claim_token=NULL,
                       lease_expires_at=NULL, updated_at=?
                   WHERE conversation_id=?
                     AND status='running' AND claim_token=?""",
                (now_ts, conversation_id, claim_token),
            )
            conn.commit()

    def _run_claimed_snapshot_refresh(
        self, claimed_row: Any, claim_token: str
    ) -> None:
        conv_id = claimed_row["conversation_id"]
        account = claimed_row["account"]
        claimed_gen = int(claimed_row["request_gen"] or 1)
        err_code: str | None = None
        err_detail: str | None = None
        err_retryable = False
        snapshot_messages: list[dict[str, Any]] | None = None
        snapshot_complete = False

        try:
            if account not in self._active_accounts():
                err_code = "RESOURCE_EXHAUSTED"
                err_detail = "recorded session account is currently unavailable"
                err_retryable = True
            else:
                api = self._cli.ChatGPTAPI(account=account)
                with self._get_harvest_get_lock(account):
                    if self._get_harvest_cooldown_until(account) > time.time():
                        err_code = "RESOURCE_EXHAUSTED"
                        err_detail = "recorded session account is cooling down"
                        err_retryable = True
                    else:
                        rate_limit_gen = self._get_harvest_rate_limit_generation(account)
                        try:
                            _tail, raw, status, upstream_error = api.live_tail_once(
                                conv_id,
                                timeout=CHATGPT_READ_HTTP_TIMEOUT_SECONDS,
                            )
                        finally:
                            self._record_harvest_account_get(account)
                        if status == 429:
                            self._record_harvest_rate_limit(
                                account, getattr(api, "last_failure_retry_after", None)
                            )
                            err_code = "RESOURCE_EXHAUSTED"
                            err_detail = "upstream conversation read returned HTTP 429; account cooldown recorded"
                            err_retryable = True
                        elif status == 401:
                            self._mark_account_auth_unavailable(
                                account,
                                "ChatGPT snapshot refresh upstream HTTP 401; credentials rejected",
                            )
                            err_code = "UNAUTHENTICATED"
                            err_detail = "upstream conversation read returned HTTP 401"
                            err_retryable = False
                        elif status == 404:
                            err_code = "NOT_FOUND"
                            err_detail = "upstream conversation read returned HTTP 404"
                            err_retryable = False
                        elif status != 200:
                            if status in (408, 504) or (
                                status == 0
                                and any(
                                    tok in str(upstream_error).lower()
                                    for tok in ("timeout", "timed out")
                                )
                            ):
                                err_code = "TIMEOUT"
                                err_detail = "upstream conversation read timed out"
                            else:
                                err_code = "DEPENDENCY_UNAVAILABLE"
                                err_detail = f"upstream conversation read returned HTTP {status}"
                            err_retryable = True
                        elif not raw:
                            err_code = "DEPENDENCY_UNAVAILABLE"
                            err_detail = "conversation read returned no mapping"
                            err_retryable = True
                        else:
                            self._clear_harvest_rate_limit_strikes(account, rate_limit_gen)
                            snapshot_messages, snapshot_complete = self._normalize_raw_conversation(raw)
        except SessionOpsError as exc:
            err_code = exc.code
            err_detail = str(exc)
            err_retryable = exc.retryable
        except Exception as exc:
            err_code = "DEPENDENCY_UNAVAILABLE"
            err_detail = f"snapshot refresh failed: {type(exc).__name__}"
            err_retryable = True

        try:
            done_ts = _now()
            with self._db_lock, self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                current = conn.execute(
                    "SELECT rerun_requested, request_gen, completed_gen, failed_gen "
                    "FROM chatgpt_snapshot_refresh_requests "
                    "WHERE conversation_id=? AND status='running' AND claim_token=?",
                    (conv_id, claim_token),
                ).fetchone()
                if current is None:
                    conn.rollback()
                    return

                rerun = bool(current["rerun_requested"])
                if err_code is None and snapshot_messages is not None:
                    persisted = self._upsert_conversation_snapshot_in_conn(
                        conn,
                        conversation_id=conv_id,
                        tenant_id=claimed_row["tenant_id"],
                        principal_id=claimed_row["principal_id"],
                        account=account,
                        messages=snapshot_messages,
                        complete=snapshot_complete,
                        source="refresh",
                        source_job_id=None,
                        captured_at=None,
                    )
                    if not persisted:
                        err_code = "RESOURCE_EXHAUSTED"
                        err_detail = "conversation snapshot exceeded local storage size limit"
                        err_retryable = False

                if err_code is None:
                    next_completed = max(int(current["completed_gen"] or 0), claimed_gen)
                    if rerun:
                        conn.execute(
                            """UPDATE chatgpt_snapshot_refresh_requests
                               SET status='pending', completed_gen=?, rerun_requested=0,
                                   claim_token=NULL, lease_expires_at=NULL,
                                   error_code=NULL, error_detail=NULL, retryable=0,
                                   updated_at=?, completed_at=?
                               WHERE conversation_id=? AND status='running' AND claim_token=?""",
                            (next_completed, done_ts, done_ts, conv_id, claim_token),
                        )
                    else:
                        conn.execute(
                            """UPDATE chatgpt_snapshot_refresh_requests
                               SET status='succeeded', completed_gen=?, rerun_requested=0,
                                   claim_token=NULL, lease_expires_at=NULL,
                                   error_code=NULL, error_detail=NULL, retryable=0,
                                   updated_at=?, completed_at=?
                               WHERE conversation_id=? AND status='running' AND claim_token=?""",
                            (next_completed, done_ts, done_ts, conv_id, claim_token),
                        )
                else:
                    next_failed = max(int(current["failed_gen"] or 0), claimed_gen)
                    if rerun:
                        conn.execute(
                            """UPDATE chatgpt_snapshot_refresh_requests
                               SET status='pending', failed_gen=?, rerun_requested=0,
                                   claim_token=NULL, lease_expires_at=NULL,
                                   error_code=?, error_detail=?, retryable=?,
                                   updated_at=?, completed_at=?
                               WHERE conversation_id=? AND status='running' AND claim_token=?""",
                            (next_failed, err_code, err_detail, 1 if err_retryable else 0,
                             done_ts, done_ts, conv_id, claim_token),
                        )
                    else:
                        conn.execute(
                            """UPDATE chatgpt_snapshot_refresh_requests
                               SET status='failed', failed_gen=?, rerun_requested=0,
                                   claim_token=NULL, lease_expires_at=NULL,
                                   error_code=?, error_detail=?, retryable=?,
                                   updated_at=?, completed_at=?
                               WHERE conversation_id=? AND status='running' AND claim_token=?""",
                            (next_failed, err_code, err_detail, 1 if err_retryable else 0,
                             done_ts, done_ts, conv_id, claim_token),
                        )
                conn.commit()
        finally:
            with self._harvest_in_flight_lock:
                self._snapshot_refresh_in_flight_conversations.discard(conv_id)

    @staticmethod
    def _paginate_normalized_messages(
        *,
        conversation_id: str,
        raw_messages: list[dict[str, Any]],
        complete: bool,
        after_message_id: str | None = None,
        limit: int = 20,
        content_offset: int = 0,
        message_id: str | None = None,
    ) -> dict[str, Any]:
        messages = []
        found_anchor = after_message_id is None
        for item in raw_messages:
            row_message_id = str(item.get("message_id")) if item.get("message_id") is not None else ""
            role = item.get("role")
            content = item.get("content")
            if after_message_id is not None and not found_anchor:
                if row_message_id == after_message_id:
                    found_anchor = True
                continue
            if after_message_id is not None and row_message_id == after_message_id:
                continue
            if role not in ("user", "assistant", "system", "tool") or not row_message_id:
                continue
            messages.append({
                "message_id": row_message_id,
                "role": role,
                "content": content,
                "created_at": item.get("created_at"),
            })
        if after_message_id is not None and not found_anchor:
            raise SessionOpsError("INVALID_ARGUMENT", "after_message_id was not found in the conversation")
        if message_id is not None:
            messages = [message for message in messages if message["message_id"] == message_id]
            if not messages:
                raise SessionOpsError("INVALID_ARGUMENT", "message_id was not found in the conversation")
        page = (
            messages[-1:] if message_id is not None
            else messages[-limit:] if after_message_id is None
            else messages[:limit]
        )
        candidates = (
            messages[:-1] if message_id is not None
            else messages[:-len(page)] if after_message_id is None and page
            else messages[len(page):]
        )
        next_after = (
            page[-1]["message_id"]
            if after_message_id is not None and candidates and page else None
        )
        remaining = SESSION_READ_CONTENT_BUDGET_BYTES
        content_was_truncated = False
        original_page_len = len(page)
        indexed_page = list(enumerate(page))
        allocation_order = (
            list(reversed(indexed_page))
            if after_message_id is None and message_id is None and limit > 1
            else indexed_page
        )
        included_indices = set()
        for idx, message in allocation_order:
            metadata_overhead = _message_metadata_budget_bytes(message)
            if included_indices and remaining < metadata_overhead:
                content_was_truncated = True
                break
            content = message["content"]
            if not isinstance(content, str):
                raise SessionOpsError(
                    "DEPENDENCY_UNAVAILABLE", "conversation message content is malformed"
                )
            start = min(content_offset, len(content))
            if not included_indices and remaining < metadata_overhead and not content[start:]:
                content_was_truncated = True
                break
            overhead = metadata_overhead
            content_budget = max(0, remaining - overhead)
            prefix, consumed, truncated, raw_used, json_used = (
                _utf8_prefix_by_budget(content[start:], content_budget)
            )
            if content[start:] and consumed == 0:
                content_was_truncated = True
                break
            message["content"] = prefix
            included_indices.add(idx)
            remaining -= overhead + max(raw_used, json_used)
            if truncated:
                content_was_truncated = True
                message["content_truncated"] = True
                message["next_content_offset"] = start + consumed
                message["total_chars"] = len(content)
        page = [message for idx, message in indexed_page if idx in included_indices]
        if len(page) < original_page_len:
            content_was_truncated = True
            if after_message_id is not None and page:
                next_after = page[-1]["message_id"]

        result = {
            "conversation_id": conversation_id,
            "messages": page,
            "complete": bool(complete),
            "next_after_message_id": next_after,
        }
        if len(page) == 1 and page[0].get("content_truncated"):
            result["content_truncated"] = True
            result["next_content_offset"] = page[0]["next_content_offset"]
            result["total_chars"] = page[0]["total_chars"]
            result["content_message_id"] = page[0]["message_id"]
        elif content_was_truncated:
            result["content_truncated"] = True
        if message_id is not None and not page:
            raise SessionOpsError("INVALID_ARGUMENT", "message_id was not found in the conversation")
        return result

    def list_sessions(self, *, principal_id, tenant_id, page_size=25, cursor=None):
        offset = int(cursor or 0)
        if offset < 0 or offset > 1000000:
            raise SessionOpsError("INVALID_ARGUMENT", "invalid cursor")
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM chatgpt_session_owners WHERE tenant_id=? AND principal_id=? ORDER BY created_at DESC,conversation_id LIMIT ? OFFSET ?", (tenant_id, principal_id, page_size + 1, offset)).fetchall()
        has_more = len(rows) > page_size
        rows = rows[:page_size]
        return {"items": [{"conversation_id": r["conversation_id"], "account": r["account"], "created_at": r["created_at"], "last_message_at": None, "message_count": None} for r in rows], "next_cursor": str(offset + page_size) if has_more else None}

    def read_session(
        self, *, principal_id, tenant_id, conversation_id,
        after_message_id=None, limit=20, content_offset=0, message_id=None,
        _refresh_timeout_seconds=None,
    ):
        if (
            isinstance(content_offset, bool)
            or not isinstance(content_offset, int)
            or content_offset < 0
        ):
            raise SessionOpsError(
                "INVALID_ARGUMENT", "content_offset must be a non-negative integer"
            )
        if content_offset > 0 and limit != 1:
            raise SessionOpsError(
                "INVALID_ARGUMENT", "content_offset > 0 requires limit=1"
            )
        if content_offset > 0 and message_id is None:
            raise SessionOpsError(
                "INVALID_ARGUMENT", "content_offset > 0 requires message_id"
            )
        if message_id is not None and (
            not isinstance(message_id, str) or not 1 <= len(message_id) <= 256
        ):
            raise SessionOpsError(
                "INVALID_ARGUMENT", "message_id must contain 1..256 characters"
            )
        owner = self._owner(conversation_id, tenant_id, principal_id)
        if self.execution_mode == "gateway":
            with self._connect() as conn:
                snap_row = conn.execute(
                    "SELECT * FROM chatgpt_conversation_snapshots WHERE conversation_id=?",
                    (conversation_id,),
                ).fetchone()
                if self._is_snapshot_fresh(
                    conn,
                    snap_row,
                    conversation_id=conversation_id,
                    tenant_id=tenant_id,
                    principal_id=principal_id,
                    account=owner["account"],
                ):
                    try:
                        cached_messages = json.loads(snap_row["messages_json"])
                    except Exception:
                        cached_messages = None
                    if isinstance(cached_messages, list):
                        return self._paginate_normalized_messages(
                            conversation_id=conversation_id,
                            raw_messages=cached_messages,
                            complete=bool(snap_row["complete"]),
                            after_message_id=after_message_id,
                            limit=limit,
                            content_offset=content_offset,
                            message_id=message_id,
                        )
            hb = self.worker_heartbeat_snapshot()
            if not hb.get("present") or hb.get("stale"):
                raise SessionOpsError(
                    "DEPENDENCY_UNAVAILABLE",
                    "worker heartbeat is stale; snapshot refresh unavailable",
                    retryable=True,
                )
            target_gen = self._enqueue_snapshot_refresh(
                conversation_id=conversation_id,
                tenant_id=tenant_id,
                principal_id=principal_id,
                account=owner["account"],
            )
            timeout_s = (
                float(_refresh_timeout_seconds)
                if _refresh_timeout_seconds is not None
                else float(CHATGPT_SNAPSHOT_REFRESH_DEFAULT_TIMEOUT_SECONDS)
            )
            deadline = time.monotonic() + max(0.05, timeout_s)
            poll_interval = CHATGPT_SNAPSHOT_REFRESH_POLL_INTERVAL_SECONDS
            last_hb_check = time.monotonic()
            while True:
                with self._connect() as conn:
                    req_row = conn.execute(
                        "SELECT status, completed_gen, failed_gen, error_code, error_detail, retryable "
                        "FROM chatgpt_snapshot_refresh_requests WHERE conversation_id=?",
                        (conversation_id,),
                    ).fetchone()
                    if req_row is not None and int(req_row["completed_gen"] or 0) >= target_gen:
                        snap_row = conn.execute(
                            "SELECT * FROM chatgpt_conversation_snapshots WHERE conversation_id=?",
                            (conversation_id,),
                        ).fetchone()
                        if (
                            snap_row is not None
                            and snap_row["tenant_id"] == tenant_id
                            and snap_row["principal_id"] == principal_id
                            and snap_row["account"] == owner["account"]
                        ):
                            cached_messages = json.loads(snap_row["messages_json"])
                            return self._paginate_normalized_messages(
                                conversation_id=conversation_id,
                                raw_messages=cached_messages,
                                complete=bool(snap_row["complete"]),
                                after_message_id=after_message_id,
                                limit=limit,
                                content_offset=content_offset,
                                message_id=message_id,
                            )
                        raise SessionOpsError(
                            "DEPENDENCY_UNAVAILABLE",
                            "refreshed conversation snapshot is unavailable",
                            retryable=True,
                        )
                    if req_row is not None and int(req_row["failed_gen"] or 0) >= target_gen:
                        raise SessionOpsError(
                            req_row["error_code"] or "DEPENDENCY_UNAVAILABLE",
                            req_row["error_detail"] or "conversation snapshot refresh failed",
                            retryable=bool(req_row["retryable"]),
                        )
                if self._closed or time.monotonic() >= deadline:
                    raise SessionOpsError(
                        "TIMEOUT",
                        "conversation snapshot refresh timed out waiting for worker",
                        retryable=True,
                    )
                now_mono = time.monotonic()
                if now_mono - last_hb_check >= CHATGPT_SNAPSHOT_REFRESH_HEARTBEAT_CHECK_INTERVAL_SECONDS:
                    last_hb_check = now_mono
                    hb_now = self.worker_heartbeat_snapshot()
                    if not hb_now.get("present") or hb_now.get("stale"):
                        raise SessionOpsError(
                            "DEPENDENCY_UNAVAILABLE",
                            "worker heartbeat became stale while waiting for snapshot refresh",
                            retryable=True,
                        )
                time.sleep(min(poll_interval, max(0.01, deadline - time.monotonic())))
                poll_interval = min(
                    CHATGPT_SNAPSHOT_REFRESH_POLL_MAX_INTERVAL_SECONDS,
                    round(poll_interval * 1.5, 3),
                )

        if owner["account"] not in self._active_accounts():
            raise SessionOpsError("RESOURCE_EXHAUSTED", "recorded session account is currently unavailable")
        api = self._cli.ChatGPTAPI(account=owner["account"])
        _tail, raw, status, upstream_error = api.live_tail_once(
            conversation_id,
            timeout=CHATGPT_READ_HTTP_TIMEOUT_SECONDS,
        )
        if status != 200:
            detail = f"upstream conversation read returned HTTP {status}"
            if status == 401:
                self._mark_account_auth_unavailable(
                    owner["account"],
                    "ChatGPT conversation read upstream HTTP 401; credentials rejected",
                )
                raise SessionOpsError("UNAUTHENTICATED", detail)
            if status == 429:
                cooldown_seconds = self._retry_after_seconds(api, upstream_error)
                cooldown_persisted = self._cooldown_bound_account_after_429(
                    owner["account"], cooldown_seconds=cooldown_seconds
                )
                raise SessionOpsError(
                    "RESOURCE_EXHAUSTED",
                    detail + ("; pinned account cooldown recorded" if cooldown_persisted
                              else "; pinned account quarantined because cooldown persistence failed"),
                    retryable=cooldown_persisted,
                )
            if status == 404:
                raise SessionOpsError("NOT_FOUND", detail)
            if status in (408, 504) or (
                status == 0
                and any(token in str(upstream_error).lower() for token in ("timeout", "timed out"))
            ):
                raise SessionOpsError("TIMEOUT", "upstream conversation read timed out")
            raise SessionOpsError("DEPENDENCY_UNAVAILABLE", detail)
        if not raw:
            raise SessionOpsError("DEPENDENCY_UNAVAILABLE", "conversation read returned no mapping")
        normalized_messages, complete = self._normalize_raw_conversation(raw)
        try:
            with self._db_lock, self._connect() as conn:
                self._upsert_conversation_snapshot_in_conn(
                    conn,
                    conversation_id=conversation_id,
                    tenant_id=tenant_id,
                    principal_id=principal_id,
                    account=owner["account"],
                    messages=normalized_messages,
                    complete=complete,
                    source="direct_read",
                    source_job_id=None,
                )
        except Exception:
            logger.warning(
                "chatgpt_direct_read_snapshot_backfill_failed conv_id=%s",
                conversation_id,
                exc_info=True,
            )
        return self._paginate_normalized_messages(
            conversation_id=conversation_id,
            raw_messages=normalized_messages,
            complete=complete,
            after_message_id=after_message_id,
            limit=limit,
            content_offset=content_offset,
            message_id=message_id,
        )

    def _reconcile_work_item_submit_get(self, api, context, row, *, account_lock_held=False, lease_guard=None):
        """Run accepted WorkItem reconciliation under the pinned account lock."""
        account = context["account"]
        with (nullcontext() if account_lock_held else self._get_account_submit_lock(account)):
            # Accepted work is pinned to its original account. This check
            # preserves operator-disable and cooldown behavior immediately
            # before the read-only remote reconciliation.
            self._validate_create_account(account)
            if lease_guard is not None and not lease_guard():
                raise SessionOpsError("OUTCOME_UNKNOWN", "stale reconciliation fencing token before WorkItem GET")
            return self._cli.reconcile_work_item_submit(
                api,
                context["attempt_id"],
                context["work_item_id"],
                context["conversation_id"],
                context["session_link_id"],
                row["prompt_path"],
                context["_prompt_text"],
                context["user_message_id"],
                context["http_status"],
            )


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
