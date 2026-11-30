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
import re
import sqlite3
import stat
import sys
import threading
import weakref
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.session_ops.sqlite_security import (
    prepare_private_sqlite_path,
    secure_sqlite_artifacts,
)


class SessionOpsError(RuntimeError):
    def __init__(self, code: str, detail: str = "", *, retryable: bool = False):
        self.code = code
        self.retryable = bool(retryable)
        super().__init__(detail or code)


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


def _release_process_lock_files(lock_files: Any) -> None:
    for lock_file in reversed(tuple(lock_files or ())):
        try:
            if not lock_file.closed:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        except (AttributeError, OSError, ValueError):
            pass
        try:
            lock_file.close()
        except (AttributeError, OSError, ValueError):
            pass


def _finalize_process_cli_owner(lock_files: Any, owner_lock: threading.Lock) -> None:
    """Release DB/runtime flocks before making the process-global CLI owner available."""
    try:
        _release_process_lock_files(lock_files)
    finally:
        try:
            owner_lock.release()
        except RuntimeError:
            pass


logger = logging.getLogger(__name__)

CHATGPT_READ_HTTP_TIMEOUT_SECONDS = 15.0


_DEFAULT_ACCOUNT_HEALTH = (
    ("acct4", "auth_unavailable", "upstream HTTP 401; awaiting authorized reauthentication and read-only probe"),
    ("acct5", "operator_disabled", "operator disabled; do not reauthenticate"),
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
        # Capacity includes the active job: one executor slot plus eight
        # durable queued jobs. Keep this aligned with the MCP admission bound.
        max_queue_size: int = 9,
        allow_multi_worker: bool = False,
        enable_async_harvest: bool = False,
        completion_event_publisher: Any | None = None,
    ):
        raw_database_path = os.fspath(database_path)
        if raw_database_path == ":memory:":
            raise ValueError("the durable ChatGPT job queue requires a file-backed SQLite database")
        self.database_path = Path(
            os.path.abspath(os.path.expanduser(raw_database_path))
        )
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
        self._completion_event_publisher = completion_event_publisher
        self._db_lock = threading.RLock()
        self._job_waiters = threading.Condition()
        self._rotation_lock = _CLI_GLOBAL_STATE_LOCK
        self._lifecycle_lock = threading.Lock()
        self._closed = False
        self._locks_guard = threading.Lock()
        self._account_submit_locks: dict[str, threading.Lock] = {}
        self._conv_locks: dict[str, threading.Lock] = {}
        self._harvest_wakeup = threading.Event()
        self._harvest_account_cooldowns: dict[str, float] = {}
        self._harvest_thread: threading.Thread | None = None
        self._emergency_unavailable_accounts = set()
        self._emergency_quarantine_deadlines = {}
        self._quarantine_storage_failed = False
        self._emergency_quarantine_path = self.runtime_dir / "account-quarantine.json"
        self._quarantine_fatal_path = self.runtime_dir / ".account-quarantine-fatal"
        self._process_cli_owner_acquired = False
        self._process_lock_files = ()
        if not _PROCESS_CLI_OWNER_LOCK.acquire(blocking=False):
            raise SessionOpsError(
                "SERVICE_UNAVAILABLE",
                "another ChatGPTDirectClient instance already owns the process-global CLI runtime",
            )
        self._process_cli_owner_acquired = True
        try:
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
            if self.enable_async_harvest:
                self._harvest_thread = threading.Thread(
                    target=self._harvest_loop,
                    name="chatgpt-harvest",
                    daemon=True,
                )
                self._harvest_thread.start()
            self._recover_queued_jobs()
            _ACTIVE_DIRECT_CLIENTS.add(self)
        except BaseException:
            try:
                executor = getattr(self, "_executor", None)
                if executor is not None:
                    executor.shutdown(wait=True, cancel_futures=True)
            finally:
                self._release_process_lock()
                self._release_process_cli_owner()
            raise

    @classmethod
    def from_env(
        cls,
        database_path: str | Path,
        *,
        completion_event_publisher: Any | None = None,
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
            completion_event_publisher=completion_event_publisher,
        )

    def _publish_terminal_event_in_tx(
        self,
        conn,
        *,
        job_id,
        tenant_id,
        principal_id,
        operation,
        status,
        completed_at,
        conversation_id=None,
        account=None,
        response_chars=None,
        error_code=None,
        outcome_unknown=None,
    ):
        publisher = self._completion_event_publisher
        if publisher is None:
            return
        canonical_conversation_id = None
        if isinstance(conversation_id, str) and re.fullmatch(
            r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
            conversation_id,
        ):
            canonical_conversation_id = conversation_id
        summary_parts = [f"{operation} {status}"]
        if account:
            summary_parts.append(f"account={account}")
        if canonical_conversation_id:
            summary_parts.append(f"conversation_id={canonical_conversation_id}")
        if response_chars is not None:
            summary_parts.append(f"response_chars={int(response_chars)}")
        if error_code:
            summary_parts.append(f"error_code={error_code}")
        summary = "; ".join(summary_parts)[:4000]
        publisher(
            conn,
            tenant_id,
            principal_id,
            job_id,
            summary,
            event_id=f"evt_{job_id}",
            completed_at=completed_at,
            source_conversation_ids=(
                [canonical_conversation_id]
                if canonical_conversation_id is not None
                else None
            ),
            status=status,
            error_code=error_code if status == "failed" else None,
            outcome_unknown=bool(outcome_unknown),
        )

    def start(self) -> None:
        """ASGI lifespan hook; the durable executor is initialized in __init__."""
        with self._lifecycle_lock:
            if self._closed:
                raise SessionOpsError("SERVICE_UNAVAILABLE", "ChatGPT executor is shutting down")

    def stop(self) -> None:
        """Drain the active send and cancel queued futures for restart recovery."""
        with self._lifecycle_lock:
            if self._closed:
                return
            self._closed = True
        # Queued jobs remain status='queued' in SQLite and are recovered on
        # the next process start. Only the single active remote operation is
        # allowed to finish before the service exits.
        self._harvest_wakeup.set()
        try:
            self._executor.shutdown(wait=True, cancel_futures=True)
            if self._harvest_thread is not None and self._harvest_thread.is_alive():
                self._harvest_thread.join(timeout=5.0)
        finally:
            self._release_process_lock()
            self._release_process_cli_owner()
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
        except BaseException:
            _release_process_lock_files(lock_files)
            raise
        finally:
            if runtime_dir_fd is not None:
                os.close(runtime_dir_fd)

    def _release_process_lock(self) -> None:
        lock_files = self._process_lock_files
        self._process_lock_files = ()
        _release_process_lock_files(lock_files)

    def _connect(self):
        prepare_private_sqlite_path(self.database_path)
        conn = sqlite3.connect(str(self.database_path), timeout=10)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=10000")
            secure_sqlite_artifacts(self.database_path)
            return conn
        except BaseException:
            conn.close()
            raise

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

        # Re-open and compare the root identity before any path-based prompt
        # directory operation, then create logs relative to that pinned root.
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
            reopened_info = os.fstat(runtime_dir_fd)
            if (
                not stat.S_ISDIR(reopened_info.st_mode)
                or (reopened_info.st_dev, reopened_info.st_ino) != runtime_identity
            ):
                raise SessionOpsError(
                    "DEPENDENCY_UNAVAILABLE",
                    "runtime directory changed while preparing child directories",
                )
            logs_fd = _open_private_runtime_directory(runtime_dir_fd, "logs")
            os.close(logs_fd)
        finally:
            os.close(runtime_dir_fd)
        self.prompt_dir.mkdir(exist_ok=True, mode=0o700)
        prompt_stat = self.prompt_dir.lstat()
        if stat.S_ISLNK(prompt_stat.st_mode) or not stat.S_ISDIR(prompt_stat.st_mode):
            raise SessionOpsError("DEPENDENCY_UNAVAILABLE", "prompt directory must be a real directory")
        prompt_dir_fd = os.open(
            self.prompt_dir,
            os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
        )
        try:
            if not stat.S_ISDIR(os.fstat(prompt_dir_fd).st_mode):
                raise SessionOpsError("DEPENDENCY_UNAVAILABLE", "prompt directory must be a real directory")
            os.fchmod(prompt_dir_fd, 0o700)
        finally:
            os.close(prompt_dir_fd)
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
                            link.unlink()
                        elif link.exists():
                            if not link.is_file():
                                raise SessionOpsError("DEPENDENCY_UNAVAILABLE", "runtime credential path is not a regular file")
                            continue
                        src_cred_fd = os.open(credential, os.O_RDONLY | os.O_NOFOLLOW)
                        tmp_name = f".{filename}.{uuid.uuid4().hex}.tmp"
                        dst_fd = None
                        try:
                            cred_info = os.fstat(src_cred_fd)
                            if not stat.S_ISREG(cred_info.st_mode):
                                raise SessionOpsError("DEPENDENCY_UNAVAILABLE", "account vault credentials must be regular files")
                            dst_fd = os.open(
                                tmp_name,
                                os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                                0o600,
                                dir_fd=target_fd,
                            )
                            os.fchmod(dst_fd, 0o600)
                            while True:
                                chunk = os.read(src_cred_fd, 1024 * 1024)
                                if not chunk:
                                    break
                                view = memoryview(chunk)
                                while view:
                                    written = os.write(dst_fd, view)
                                    view = view[written:]
                            os.fsync(dst_fd)
                            os.close(dst_fd)
                            dst_fd = None
                            os.replace(tmp_name, filename, src_dir_fd=target_fd, dst_dir_fd=target_fd)
                        finally:
                            if dst_fd is not None:
                                os.close(dst_fd)
                            try:
                                os.unlink(tmp_name, dir_fd=target_fd)
                            except FileNotFoundError:
                                pass
                            os.close(src_cred_fd)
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
                    UNIQUE(tenant_id, principal_id, operation, idempotency_key)
                );
                CREATE INDEX IF NOT EXISTS idx_chatgpt_jobs_owner
                    ON chatgpt_jobs(tenant_id, principal_id, created_at DESC);
                CREATE TABLE IF NOT EXISTS chatgpt_migrations (
                    name TEXT PRIMARY KEY,
                    source_path TEXT NOT NULL,
                    completed_at TEXT NOT NULL,
                    owners_migrated INTEGER NOT NULL,
                    health_migrated INTEGER NOT NULL
                );
            """)
            conn.executemany(
                "INSERT OR IGNORE INTO chatgpt_account_health(account,state,reason,updated_at) VALUES(?,?,?,?)",
                [(account, state, reason, _now()) for account, state, reason in _DEFAULT_ACCOUNT_HEALTH],
            )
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
            # Queued jobs and confirmed-submitted (phase='harvesting') jobs are safe to resume.
            # Only jobs stuck in pre-ACK submit (phase IS NULL OR phase='submitting') become OUTCOME_UNKNOWN.
            recovery_rows = conn.execute(
                "SELECT job_id, tenant_id, principal_id, operation, conversation_id, resolved_account FROM chatgpt_jobs WHERE status='running' AND (phase IS NULL OR phase='submitting') ORDER BY created_at, job_id"
            ).fetchall()
            stale_rows = conn.execute(
                "SELECT job_id, prompt_path FROM chatgpt_jobs WHERE (status='running' AND (phase IS NULL OR phase='submitting')) OR (status IN ('succeeded','failed') AND prompt_path IS NOT NULL)"
            ).fetchall()
            for recovered in recovery_rows:
                rec_completed_at = _now()
                cur = conn.execute("""UPDATE chatgpt_jobs SET status='failed', phase='completed', completed_at=?,
                    outcome_unknown=1, error_json=? WHERE job_id=? AND status='running' AND (phase IS NULL OR phase='submitting')""",
                    (rec_completed_at, json.dumps({"code": "OUTCOME_UNKNOWN", "retryable": False}), recovered["job_id"]))
                if cur.rowcount == 1:
                    self._publish_terminal_event_in_tx(
                        conn,
                        job_id=recovered["job_id"],
                        tenant_id=recovered["tenant_id"],
                        principal_id=recovered["principal_id"],
                        operation=recovered["operation"],
                        status="failed",
                        completed_at=rec_completed_at,
                        conversation_id=recovered["conversation_id"],
                        account=recovered["resolved_account"],
                        error_code="OUTCOME_UNKNOWN",
                        outcome_unknown=True,
                    )
            conn.execute(
                "UPDATE chatgpt_jobs SET harvest_after=? WHERE status='running' AND phase='harvesting'",
                (_now(),),
            )
            if stale_rows:
                for stale in stale_rows:
                    sp = stale["prompt_path"]
                    if sp:
                        try:
                            Path(sp).unlink(missing_ok=True)
                        except OSError as exc:
                            logger.warning("prompt_cleanup_failed job_id=%s stage=startup_recovery exc=%s", stale["job_id"], type(exc).__name__)
                conn.execute("UPDATE chatgpt_jobs SET prompt_path=NULL WHERE status IN ('succeeded','failed') AND prompt_path IS NOT NULL")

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
        cli.AUTH_BASE = str(self.runtime_dir)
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

    def _mark_account_auth_unavailable(self, account: str, reason: str) -> None:
        if not account or not re.fullmatch(r"acct[1-9][0-9]*", str(account)):
            return
        with self._db_lock, self._connect() as conn:
            conn.execute(
                """INSERT INTO chatgpt_account_health(account,state,reason,updated_at)
                   VALUES(?, 'auth_unavailable', ?, ?)
                   ON CONFLICT(account) DO UPDATE SET
                       state=CASE WHEN chatgpt_account_health.state='operator_disabled' THEN chatgpt_account_health.state ELSE excluded.state END,
                       reason=CASE WHEN chatgpt_account_health.state='operator_disabled' THEN chatgpt_account_health.reason ELSE excluded.reason END,
                       updated_at=excluded.updated_at""",
                (account, reason, _now()),
            )
        logger.warning("chatgpt_account_marked_auth_unavailable account=%s reason=%s", account, reason)

    def _account_health(self, account: str) -> tuple[str, str]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT state, reason FROM chatgpt_account_health WHERE account=?",
                (account,),
            ).fetchone()
        return (row["state"], row["reason"]) if row else ("active", "")

    def _quarantine_account(self, account: str, reason: str):
        """Persist an emergency cooldown independently of rotation and SQLite state."""
        deadline = time.time() + float(self._cli.COOLDOWN_429)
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
        path = self.prompt_dir / (uuid.uuid4().hex + ".txt")
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(prompt)
        return str(path)

    def _notify_job_waiters(self) -> None:
        with self._job_waiters:
            self._job_waiters.notify_all()

    def _recover_queued_jobs(self):
        """Resubmit durable jobs accepted before the previous process stopped."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT job_id FROM chatgpt_jobs WHERE status='queued' ORDER BY created_at, job_id"
            ).fetchall()
        for row in rows:
            self._executor.submit(self._execute_job, row["job_id"])

    def enqueue(self, *, principal_id, tenant_id, operation, arguments, idempotency_key):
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
        payload_hash = hashlib.sha256(json.dumps(
            {"operation": operation, "arguments": effective_args},
            ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        ).encode("utf-8")).hexdigest()
        # Idempotent retries return the original job even if account health has
        # changed since it was accepted. New creates are preflighted before a
        # prompt file or queued job is created.
        with self._db_lock, self._connect() as conn:
            existing = conn.execute("""SELECT * FROM chatgpt_jobs WHERE tenant_id=? AND principal_id=? AND idempotency_key=?""", (tenant_id, principal_id, idempotency_key)).fetchone()
            if existing:
                if existing["operation"] != operation or existing["payload_hash"] != payload_hash:
                    raise SessionOpsError("CONFLICT", "idempotency key was already used for a different or unverifiable request")
                if existing["status"] == "queued":
                    # A prior worker may have exhausted bounded claim retries
                    # while the database was busy. An idempotent replay is a
                    # safe way to schedule the same still-queued Job again.
                    self._executor.submit(self._execute_job, existing["job_id"])
                return self._job_payload(existing)
        if operation == "session.create":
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
        prompt_path = self._write_prompt(prompt) if prompt is not None else None
        created = _now()
        job_id = "cgj_" + str(uuid.uuid4())
        existing_payload = None
        existing_job_id = None
        with self._db_lock, self._connect() as conn:
            # Serialize capacity check + insert across concurrent MCP requests.
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute("""SELECT * FROM chatgpt_jobs WHERE tenant_id=? AND principal_id=? AND idempotency_key=?""", (tenant_id, principal_id, idempotency_key)).fetchone()
            if existing:
                if prompt_path:
                    Path(prompt_path).unlink(missing_ok=True)
                if existing["operation"] != operation or existing["payload_hash"] != payload_hash:
                    raise SessionOpsError("CONFLICT", "idempotency key was already used for a different or unverifiable request")
                existing_payload = self._job_payload(existing)
                if existing["status"] == "queued":
                    existing_job_id = existing["job_id"]
            else:
                outstanding = conn.execute(
                    "SELECT count(*) FROM chatgpt_jobs WHERE status IN ('queued','running')"
                ).fetchone()[0]
                if outstanding >= self.max_queue_size:
                    if prompt_path:
                        Path(prompt_path).unlink(missing_ok=True)
                    raise SessionOpsError(
                        "RESOURCE_EXHAUSTED",
                        f"ChatGPT job queue is full ({outstanding}/{self.max_queue_size}); retry after capacity is available",
                    )
                conn.execute("""INSERT INTO chatgpt_jobs(job_id,tenant_id,principal_id,operation,idempotency_key,status,conversation_id,requested_account,prompt_path,created_at,payload_hash)
                    VALUES(?,?,?,?,?,'queued',?,?,?,?,?)""", (job_id, tenant_id, principal_id, operation, idempotency_key, args.get("conversation_id"), requested_account, prompt_path, created, payload_hash))
        if existing_payload is not None:
            if existing_job_id is not None:
                try:
                    self._executor.submit(self._execute_job, existing_job_id)
                except RuntimeError:
                    pass
            return existing_payload
        try:
            self._executor.submit(self._execute_job, job_id)
        except RuntimeError:
            # Shutdown raced with admission after the durable insert. Leave the
            # job queued for restart recovery rather than dropping or replaying it.
            pass
        return {"job_id": job_id, "operation": operation, "status": "queued", "created_at": created, "conversation_id": args.get("conversation_id")}

    def _claim_job(self, job_id):
        """Atomically claim a queued job across all processes sharing SQLite.

        The instance-local lock is only an in-process optimization. The
        BEGIN IMMEDIATE transaction and conditional UPDATE are the actual
        cross-process ownership boundary. A losing claimant must never run
        the remote operation.
        """
        with self._db_lock, self._connect() as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                changed = conn.execute(
                    """UPDATE chatgpt_jobs
                       SET status='running', phase='submitting', started_at=?
                       WHERE job_id=? AND status='queued'""",
                    (_now(), job_id),
                ).rowcount
                if changed != 1:
                    conn.execute("ROLLBACK")
                    return None
                row = conn.execute(
                    "SELECT * FROM chatgpt_jobs WHERE job_id=? AND status='running'",
                    (job_id,),
                ).fetchone()
                if row is None:
                    raise SessionOpsError("INTERNAL", "claimed ChatGPT job could not be read")
                conn.execute("COMMIT")
                return row
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def _execute_job(self, job_id, claim_retry=0):
        try:
            row = self._claim_job(job_id)
        except sqlite3.OperationalError as exc:
            # Claim acquisition is pre-POST. Busy/locked errors leave the Job
            # queued and are safe to retry with bounded backoff. Other SQLite
            # failures remain visible to the executor caller/diagnostics.
            message = str(exc).lower()
            if "locked" not in message and "busy" not in message:
                raise
            retry_delays = (0.05, 0.1, 0.2)
            if claim_retry < len(retry_delays):
                time.sleep(retry_delays[claim_retry])
                self._executor.submit(
                    self._execute_job, job_id, claim_retry + 1
                )
            return
        if row is None:
            return
        t_start = time.monotonic()
        operation = row["operation"]
        requested_account = row["requested_account"] or "auto"
        conv_id = row["conversation_id"]
        logger.info(
            "chatgpt_job_started job_id=%s op=%s requested_account=%s conv_id=%s",
            job_id, operation, requested_account, conv_id or "-",
        )
        try:
            result = self._run_operation(row)
            elapsed_s = round(time.monotonic() - t_start, 2)
            if isinstance(result, dict) and result.get("_harvest_pending"):
                ack_conv_id = result["conversation_id"]
                ack_account = result["account"]
                now_ts = _now()
                with self._db_lock, self._connect() as conn:
                    conn.execute(
                        """UPDATE chatgpt_jobs
                           SET phase='harvesting',
                               conversation_id=COALESCE(?, conversation_id),
                               resolved_account=?,
                               submitted_at=?,
                               harvest_after=?
                           WHERE job_id=? AND status='running'""",
                        (ack_conv_id, ack_account, now_ts, now_ts, job_id),
                    )
                self._harvest_wakeup.set()
                logger.info(
                    "chatgpt_job_submitted_for_harvest job_id=%s op=%s account=%s conv_id=%s submit_elapsed_s=%.2f",
                    job_id, operation, ack_account, ack_conv_id, elapsed_s,
                )
            else:
                with self._db_lock, self._connect() as conn:
                    term_at = _now()
                    cur = conn.execute("UPDATE chatgpt_jobs SET status='succeeded',phase='completed',conversation_id=COALESCE(?,conversation_id),resolved_account=?,result_json=?,completed_at=? WHERE job_id=? AND status='running'", (result.get("conversation_id"), result.get("account"), json.dumps(result), term_at, job_id))
                    if cur.rowcount == 1:
                        self._publish_terminal_event_in_tx(
                            conn,
                            job_id=job_id,
                            tenant_id=row["tenant_id"],
                            principal_id=row["principal_id"],
                            operation=operation,
                            status="succeeded",
                            completed_at=term_at,
                            conversation_id=result.get("conversation_id") or conv_id,
                            account=result.get("account") or row["resolved_account"],
                            response_chars=result.get("response_chars"),
                            outcome_unknown=False,
                        )
                logger.info(
                    "chatgpt_job_succeeded job_id=%s op=%s account=%s conv_id=%s elapsed_s=%.2f",
                    job_id, operation, result.get("account") or "-", result.get("conversation_id") or conv_id or "-", elapsed_s,
                )
        except SessionOpsError as exc:
            elapsed_s = round(time.monotonic() - t_start, 2)
            stage = getattr(exc, "stage", None) or ("unknown" if exc.code == "OUTCOME_UNKNOWN" else "direct_client")
            reason_code = getattr(exc, "reason_code", None) or exc.code
            err_payload = {"code": exc.code, "retryable": exc.retryable}
            with self._db_lock, self._connect() as conn:
                term_at = _now()
                cur = conn.execute("UPDATE chatgpt_jobs SET status='failed',phase='completed',error_json=?,outcome_unknown=?,completed_at=? WHERE job_id=? AND status='running'", (json.dumps(err_payload), int(exc.code == "OUTCOME_UNKNOWN"), term_at, job_id))
                if cur.rowcount == 1:
                    self._publish_terminal_event_in_tx(
                        conn,
                        job_id=job_id,
                        tenant_id=row["tenant_id"],
                        principal_id=row["principal_id"],
                        operation=operation,
                        status="failed",
                        completed_at=term_at,
                        conversation_id=conv_id,
                        account=row["resolved_account"],
                        error_code=exc.code,
                        outcome_unknown=(exc.code == "OUTCOME_UNKNOWN"),
                    )
            logger.warning(
                "chatgpt_job_failed job_id=%s op=%s requested_account=%s conv_id=%s code=%s stage=%s reason_code=%s retryable=%s elapsed_s=%.2f",
                job_id, operation, requested_account, conv_id or "-", exc.code, stage, reason_code, exc.retryable, elapsed_s,
            )
        except Exception as exc:
            elapsed_s = round(time.monotonic() - t_start, 2)
            exc_type = type(exc).__name__
            err_payload = {"code": "OUTCOME_UNKNOWN", "retryable": False}
            with self._db_lock, self._connect() as conn:
                term_at = _now()
                cur = conn.execute("UPDATE chatgpt_jobs SET status='failed',phase='completed',error_json=?,outcome_unknown=1,completed_at=? WHERE job_id=? AND status='running'", (json.dumps(err_payload), term_at, job_id))
                if cur.rowcount == 1:
                    self._publish_terminal_event_in_tx(
                        conn,
                        job_id=job_id,
                        tenant_id=row["tenant_id"],
                        principal_id=row["principal_id"],
                        operation=operation,
                        status="failed",
                        completed_at=term_at,
                        conversation_id=conv_id,
                        account=row["resolved_account"],
                        error_code="OUTCOME_UNKNOWN",
                        outcome_unknown=True,
                    )
            logger.exception(
                "chatgpt_job_crashed job_id=%s op=%s requested_account=%s conv_id=%s exc_type=%s elapsed_s=%.2f",
                job_id, operation, requested_account, conv_id or "-", exc_type, elapsed_s,
            )
        finally:
            with self._db_lock, self._connect() as conn:
                cleanup_row = conn.execute("SELECT prompt_path FROM chatgpt_jobs WHERE job_id=?", (job_id,)).fetchone()
                if cleanup_row and cleanup_row["prompt_path"]:
                    try:
                        Path(cleanup_row["prompt_path"]).unlink(missing_ok=True)
                    except OSError as exc:
                        logger.warning("prompt_cleanup_failed job_id=%s exc=%s", job_id, type(exc).__name__)
                    conn.execute("UPDATE chatgpt_jobs SET prompt_path=NULL WHERE job_id=?", (job_id,))
            self._notify_job_waiters()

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

    def _get_account_submit_lock(self, account: str) -> threading.Lock:
        with self._locks_guard:
            lock = self._account_submit_locks.get(account)
            if lock is None:
                lock = threading.Lock()
                self._account_submit_locks[account] = lock
            return lock

    def _get_conv_lock(self, conversation_id: str) -> threading.Lock:
        with self._locks_guard:
            lock = self._conv_locks.get(conversation_id)
            if lock is None:
                lock = threading.Lock()
                self._conv_locks[conversation_id] = lock
            return lock

    def _harvest_loop(self) -> None:
        while not self._closed:
            try:
                now_ts = _now()
                with self._db_lock, self._connect() as conn:
                    due = conn.execute(
                        """SELECT * FROM chatgpt_jobs
                           WHERE status='running' AND phase='harvesting'
                             AND (harvest_after IS NULL OR harvest_after <= ?)
                           ORDER BY submitted_at ASC, created_at ASC
                           LIMIT 10""",
                        (now_ts,),
                    ).fetchall()
                if due:
                    for row in due:
                        if self._closed:
                            break
                        self._harvest_one(row)
                self._harvest_wakeup.wait(timeout=1.5)
                self._harvest_wakeup.clear()
            except Exception:
                logger.exception("chatgpt_harvest_loop_error")
                self._harvest_wakeup.wait(timeout=2.0)
                self._harvest_wakeup.clear()

    def _harvest_one(self, row: Any) -> None:
        job_id = row["job_id"]
        conversation_id = row["conversation_id"]
        account = row["resolved_account"]
        attempts = int(row["harvest_attempts"] or 0) + 1
        if not conversation_id or not account:
            with self._db_lock, self._connect() as conn:
                term_at = _now()
                cur = conn.execute(
                    "UPDATE chatgpt_jobs SET status='failed',phase='completed',error_json=?,outcome_unknown=1,completed_at=? WHERE job_id=? AND status='running'",
                    (json.dumps({"code": "OUTCOME_UNKNOWN", "retryable": False}), term_at, job_id),
                )
                if cur.rowcount == 1:
                    self._publish_terminal_event_in_tx(
                        conn,
                        job_id=job_id,
                        tenant_id=row["tenant_id"],
                        principal_id=row["principal_id"],
                        operation=row["operation"],
                        status="failed",
                        completed_at=term_at,
                        conversation_id=conversation_id,
                        account=account,
                        error_code="OUTCOME_UNKNOWN",
                        outcome_unknown=True,
                    )
            self._notify_job_waiters()
            return
        cooldown_until = self._harvest_account_cooldowns.get(account, 0.0)
        if cooldown_until > time.time():
            return
        if attempts > 140:
            with self._db_lock, self._connect() as conn:
                term_at = _now()
                cur = conn.execute(
                    "UPDATE chatgpt_jobs SET status='failed',phase='completed',error_json=?,outcome_unknown=1,completed_at=? WHERE job_id=? AND status='running'",
                    (json.dumps({"code": "OUTCOME_UNKNOWN", "retryable": False}), term_at, job_id),
                )
                if cur.rowcount == 1:
                    self._publish_terminal_event_in_tx(
                        conn,
                        job_id=job_id,
                        tenant_id=row["tenant_id"],
                        principal_id=row["principal_id"],
                        operation=row["operation"],
                        status="failed",
                        completed_at=term_at,
                        conversation_id=conversation_id,
                        account=account,
                        error_code="OUTCOME_UNKNOWN",
                        outcome_unknown=True,
                    )
            self._notify_job_waiters()
            logger.warning("chatgpt_harvest_timeout job_id=%s account=%s conv_id=%s attempts=%d", job_id, account, conversation_id, attempts)
            return
        try:
            api = self._cli.ChatGPTAPI(account=account)
            _tail, raw, status, _err = api.live_tail_once(
                conversation_id,
                timeout=CHATGPT_READ_HTTP_TIMEOUT_SECONDS,
            )
            if status == 429:
                self._harvest_account_cooldowns[account] = time.time() + 60.0
                next_ts = datetime.fromtimestamp(time.time() + 60.0, tz=timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
                with self._db_lock, self._connect() as conn:
                    conn.execute(
                        "UPDATE chatgpt_jobs SET harvest_attempts=?, harvest_after=? WHERE job_id=? AND status='running'",
                        (attempts, next_ts, job_id),
                    )
                logger.warning("chatgpt_harvest_rate_limited job_id=%s account=%s conv_id=%s cooldown=60s", job_id, account, conversation_id)
                return
            if status == 200 and raw:
                rows, complete = self._cli._scan_mapping(raw)
                asst_msgs = [txt for _mid, role, txt in rows if role == "assistant" and isinstance(txt, str)]
                base_asst_count = row["base_asst_count"] if "base_asst_count" in row.keys() else None
                if complete and asst_msgs and (base_asst_count is None or len(asst_msgs) > int(base_asst_count)):
                    reply = asst_msgs[-1]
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
                        if cur.rowcount == 1:
                            self._publish_terminal_event_in_tx(
                                conn,
                                job_id=job_id,
                                tenant_id=row["tenant_id"],
                                principal_id=row["principal_id"],
                                operation=row["operation"],
                                status="succeeded",
                                completed_at=term_at,
                                conversation_id=conversation_id,
                                account=account,
                                response_chars=len(reply),
                                outcome_unknown=False,
                            )
                    self._notify_job_waiters()
                    logger.info("chatgpt_harvest_succeeded job_id=%s account=%s conv_id=%s attempts=%d chars=%d", job_id, account, conversation_id, attempts, len(reply))
                    return
            backoff_s = min(20, 3 + attempts * 2)
            next_ts = datetime.fromtimestamp(time.time() + backoff_s, tz=timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
            with self._db_lock, self._connect() as conn:
                conn.execute(
                    "UPDATE chatgpt_jobs SET harvest_attempts=?, harvest_after=? WHERE job_id=? AND status='running'",
                    (attempts, next_ts, job_id),
                )
        except Exception as exc:
            backoff_s = min(30, 5 + attempts * 2)
            next_ts = datetime.fromtimestamp(time.time() + backoff_s, tz=timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
            with self._db_lock, self._connect() as conn:
                conn.execute(
                    "UPDATE chatgpt_jobs SET harvest_attempts=?, harvest_after=? WHERE job_id=? AND status='running'",
                    (attempts, next_ts, job_id),
                )
            logger.warning("chatgpt_harvest_retry job_id=%s account=%s conv_id=%s attempts=%d exc=%s", job_id, account, conversation_id, attempts, type(exc).__name__)

    def _run_operation(self, row):
        tenant_id, principal_id = row["tenant_id"], row["principal_id"]
        requested = row["requested_account"] or "auto"
        prompt_path = row["prompt_path"]
        if row["operation"] == "session.create":
            # Re-check at execution: health can change after enqueue preflight.
            active = self._validate_create_account(requested)
            acct_lock = self._get_account_submit_lock(requested if requested != "auto" else "create_rotation")
            with acct_lock:
                previous = (self._cli.load_rotation().get("last") or {}).get("conv_id")
                create_result = {}
                try:
                    import inspect
                    sig = inspect.signature(self._cli.create_chat_rotating)
                    if "primary_pool" in sig.parameters:
                        exit_code = self._cli.create_chat_rotating(
                            prompt_path,
                            result_out=create_result,
                            work_item_context={"job_id": row["job_id"], "tenant_id": tenant_id, "principal_id": principal_id},
                            account=None if requested == "auto" else requested,
                            primary_pool=active,
                        )
                    else:
                        with self._rotation_lock:
                            previous_pool = self._cli.ROTATION_PRIMARY
                            self._cli.ROTATION_PRIMARY = active
                            try:
                                exit_code = self._cli.create_chat_rotating(
                                    prompt_path,
                                    result_out=create_result,
                                    work_item_context={"job_id": row["job_id"], "tenant_id": tenant_id, "principal_id": principal_id},
                                    account=None if requested == "auto" else requested,
                                )
                            finally:
                                self._cli.ROTATION_PRIMARY = previous_pool
                    conversation_id = create_result.get("conversation_id")
                    account = create_result.get("account")
                    terminal_cause = create_result.get("terminal_cause")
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
                    elif terminal_cause in ("ALL_ACCOUNTS_FAILED", "ANON_FALLBACK_BLOCKED"):
                        outcomes = create_result.get("outcomes", {})
                        attempted_statuses = [outcomes.get(name) for name in active]
                        for acct_name, acct_status in outcomes.items():
                            if acct_status == 401:
                                self._mark_account_auth_unavailable(acct_name, "upstream HTTP 401 on create; awaiting authorized reauthentication")
                        if requested != "auto":
                            status = outcomes.get(requested)
                            if status == 429:
                                raise SessionOpsError("RESOURCE_EXHAUSTED", "explicit account is rate limited and has been cooled down", retryable=True)
                            if status == 401:
                                raise SessionOpsError("UNAUTHENTICATED", "explicit account credentials are rejected")
                            if status == 403:
                                raise SessionOpsError("PERMISSION_DENIED", "explicit account is blocked by upstream policy")
                            if isinstance(status, int) and status >= 500:
                                raise SessionOpsError("DEPENDENCY_UNAVAILABLE", "ChatGPT requirements preflight failed before conversation POST", retryable=True)
                        if attempted_statuses and all(status == 429 for status in attempted_statuses):
                            raise SessionOpsError(
                                "RESOURCE_EXHAUSTED",
                                "all eligible ChatGPT accounts were rate-limited before conversation POST",
                                retryable=True,
                            )
                        if attempted_statuses and all(status == 401 for status in attempted_statuses):
                            raise SessionOpsError("UNAUTHENTICATED", "all active account credentials are rejected")
                        if any(status == 403 for status in attempted_statuses):
                            raise SessionOpsError("PERMISSION_DENIED", "active accounts are blocked by upstream policy")
                        if any(isinstance(status, int) and status >= 500 for status in attempted_statuses):
                            raise SessionOpsError("DEPENDENCY_UNAVAILABLE", "ChatGPT requirements preflight failed before conversation POST", retryable=True)
                        raise SessionOpsError(
                            "DEPENDENCY_UNAVAILABLE",
                            "all account attempts failed before an accepted conversation POST; safe to retry after recovery",
                            retryable=True,
                        )
                    elif terminal_cause == "OUTCOME_UNKNOWN" or exit_code == 2:
                        raise SessionOpsError("OUTCOME_UNKNOWN", "session create may have reached ChatGPT but did not produce a uniquely verified result; do not retry")
                    else:
                        raise SessionOpsError("OUTCOME_UNKNOWN", "session create returned without a uniquely verified result; do not retry")
                    if not conversation_id or conversation_id == previous or account not in active:
                        raise SessionOpsError("OUTCOME_UNKNOWN", "session create returned without a uniquely verified new conversation; do not retry")
                finally:
                    pass
            self._store_owner(conversation_id, tenant_id, principal_id, account)
            return {"conversation_id": conversation_id, "account": account, "reply_state": "unverified", "receipt_durable": False}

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
            )
        if self.enable_async_harvest:
            try:
                hist_api = self._cli.ChatGPTAPI(account=account)
                _ht, hist_raw, hist_status, _he = hist_api.live_tail_once(
                    conversation_id,
                    timeout=CHATGPT_READ_HTTP_TIMEOUT_SECONDS,
                )
                if hist_status == 200 and hist_raw:
                    hist_rows, _hc = self._cli._scan_mapping(hist_raw)
                    base_asst_count = sum(
                        1 for _m, role, txt in hist_rows if role == "assistant" and isinstance(txt, str)
                    )
                    with self._db_lock, self._connect() as conn:
                        conn.execute(
                            "UPDATE chatgpt_jobs SET base_asst_count=? WHERE job_id=? AND status='running'",
                            (base_asst_count, row["job_id"]),
                        )
            except Exception:
                pass
        api = self._cli.ChatGPTAPI(account=account)
        if self.enable_async_harvest:
            api.fast_submit = True
            api.last_fast_submit_acked = False
        conv_lock = self._get_conv_lock(conversation_id)
        acct_lock = self._get_account_submit_lock(account)
        with conv_lock, acct_lock:
            try:
                status, path, conv = self._cli.send_prompt(api, conversation_id, prompt_path)
            except Exception as exc:
                if self._is_known_not_submitted(api, getattr(api, "last_status", 0)):
                    raise self._known_send_failure(api, getattr(api, "last_status", 0)) from exc
                raise
        if (
            self.enable_async_harvest
            and status == 200
            and getattr(api, "last_fast_submit_acked", False)
            and getattr(conv, "reply_complete", None) is not True
        ):
            self._store_owner(conversation_id, tenant_id, principal_id, account)
            return {"_harvest_pending": True, "conversation_id": conversation_id, "account": account}
        if status == 429 and self._is_known_not_submitted(api, status):
            # A definitive 429 from requirements preflight or the conversation
            # POST is known not-submitted. Preserve that outcome, cool down only
            # the bound account, and never rotate an existing conversation.
            reason = "HTTP 429 限速冷却"

            def record_rate_limit(state):
                failures = state.setdefault("failures", {})
                failures[account] = int(failures.get(account, 0) or 0) + 1
                self._cli.mark_unavailable(
                    state, account, reason, self._cli.COOLDOWN_429
                )

            cooldown_persisted = False
            try:
                rotation = self._cli.mutate_rotation(record_rate_limit)
                cooldown = rotation.get("unavailable", {}).get(account)
                cooldown_persisted = bool(
                    cooldown and cooldown.get("reason") == reason
                )
            except Exception:
                # The upstream 429 is already authoritative. A local state-file
                # error must not turn NOT_SUBMITTED into OUTCOME_UNKNOWN.
                cooldown_persisted = False
            if not cooldown_persisted:
                self._quarantine_account(
                    account,
                    "HTTP 429 received but rotation cooldown persistence failed; "
                    "manual account recovery required",
                )
            detail = (
                "upstream rejected send with HTTP 429; account cooldown recorded"
                if cooldown_persisted
                else "upstream rejected send with HTTP 429; account quarantined "
                     "because cooldown persistence failed"
            )
            raise SessionOpsError("RESOURCE_EXHAUSTED", detail, retryable=True)
        if status == 401 and self._is_known_not_submitted(api, status):
            self._mark_account_auth_unavailable(account, "upstream HTTP 401 on send; awaiting authorized reauthentication")
        if self._is_known_not_submitted(api, status):
            # Preserve the shared certainty/stage classification for both
            # modern adapters and legacy adapters with authoritative HTTP codes.
            raise self._known_send_failure(api, status)
        if (
            status != 200
            or getattr(conv, "send_truncated", False)
            or getattr(conv, "reply_complete", None) is not True
        ):
            raise SessionOpsError("OUTCOME_UNKNOWN", "send was not confirmed complete; do not retry automatically")
        reply = getattr(api, "_last_reply_text", None)
        import hashlib
        return {
            "conversation_id": conversation_id,
            "account": account,
            "response_chars": len(reply) if isinstance(reply, str) else None,
            "reply_sha256": hashlib.sha256(reply.encode("utf-8")).hexdigest() if isinstance(reply, str) else None,
            "reply_state": "captured" if isinstance(reply, str) else "unavailable",
            "reply_source": "upstream_cli" if isinstance(reply, str) else None,
            "receipt_durable": bool(path),
        }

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
        return self._job_payload(row)

    def wait_jobs(
        self,
        *,
        principal_id,
        tenant_id,
        job_ids,
        timeout_seconds=180,
        wait_mode="all",
        include_reply=True,
    ):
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

        for jid in job_ids:
            self.get_job(principal_id=principal_id, tenant_id=tenant_id, job_id=jid)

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
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                self._job_waiters.wait(timeout=min(remaining, 1.0))

        if include_reply and not timed_out:
            for job in snapshots:
                if job["status"] != "succeeded" or not job.get("conversation_id"):
                    continue
                if time.monotonic() - started >= 245.0:
                    break
                try:
                    conversation = self.read_session(
                        principal_id=principal_id,
                        tenant_id=tenant_id,
                        conversation_id=job["conversation_id"],
                        limit=50,
                    )
                    messages = conversation.get("messages", [])
                    if not isinstance(messages, list):
                        continue
                    latest_reply = None
                    for message in reversed(messages):
                        if (
                            isinstance(message, dict)
                            and message.get("role") == "assistant"
                            and isinstance(message.get("content"), str)
                        ):
                            latest_reply = message["content"]
                            break
                    if latest_reply is None:
                        continue
                    truncated = len(latest_reply) > 32768
                    job["latest_reply"] = latest_reply[:32768] if truncated else latest_reply
                    job["reply_truncated"] = truncated
                except Exception:
                    continue

        elapsed = time.monotonic() - started
        return {
            "timed_out": timed_out,
            "wait_mode": wait_mode,
            "elapsed_seconds": round(elapsed, 3),
            "jobs": snapshots,
        }

    @staticmethod
    def _job_payload(row):
        result = dict(row)
        return {
            "job_id": result["job_id"], "operation": result["operation"], "status": result["status"],
            "conversation_id": result["conversation_id"], "created_at": result["created_at"],
            "started_at": result["started_at"], "completed_at": result["completed_at"],
            "result": json.loads(result["result_json"]) if result["result_json"] else None,
            "error": json.loads(result["error_json"]) if result["error_json"] else None,
            "outcome_unknown": bool(result["outcome_unknown"]),
        }

    def list_sessions(self, *, principal_id, tenant_id, page_size=25, cursor=None):
        offset = int(cursor or 0)
        if offset < 0 or offset > 1000000:
            raise SessionOpsError("INVALID_ARGUMENT", "invalid cursor")
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM chatgpt_session_owners WHERE tenant_id=? AND principal_id=? ORDER BY created_at DESC,conversation_id LIMIT ? OFFSET ?", (tenant_id, principal_id, page_size + 1, offset)).fetchall()
        has_more = len(rows) > page_size
        rows = rows[:page_size]
        return {"items": [{"conversation_id": r["conversation_id"], "account": r["account"], "created_at": r["created_at"], "last_message_at": None, "message_count": None} for r in rows], "next_cursor": str(offset + page_size) if has_more else None}

    def read_session(self, *, principal_id, tenant_id, conversation_id, after_message_id=None, limit=20):
        owner = self._owner(conversation_id, tenant_id, principal_id)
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
                raise SessionOpsError("UNAUTHENTICATED", detail)
            if status == 429:
                raise SessionOpsError("RESOURCE_EXHAUSTED", detail)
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
        rows, complete = self._cli._scan_mapping(raw)
        messages = []
        found_anchor = after_message_id is None
        for message_id, role, content in rows:
            if after_message_id is not None and not found_anchor:
                if message_id == after_message_id:
                    found_anchor = True
                continue
            if after_message_id is not None and message_id == after_message_id:
                continue
            if role not in ("user", "assistant", "system", "tool") or not message_id:
                continue
            messages.append({"message_id": str(message_id), "role": role, "content": content, "created_at": None})
        if after_message_id is not None and not found_anchor:
            raise SessionOpsError("INVALID_ARGUMENT", "after_message_id was not found in the conversation")
        page = messages[-limit:] if after_message_id is None else messages[:limit]
        next_after = page[-1]["message_id"] if after_message_id is not None and len(messages) > limit and page else None
        return {"conversation_id": conversation_id, "messages": page, "complete": bool(complete), "next_after_message_id": next_after}


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
