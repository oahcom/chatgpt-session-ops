"""Domain mixin: lifecycle_runtime."""

from __future__ import annotations

import contextlib
from contextlib import contextmanager
from typing import Callable, TypeVar

from .common import *  # noqa: F401,F403

CHATGPT_READONLY_SQLITE_TIMEOUT_SECONDS = 0.5
CHATGPT_READONLY_SQLITE_MAX_TIMEOUT_SECONDS = 1.0
SQLITE_CANTOPEN_MAX_ATTEMPTS = 3
SQLITE_CANTOPEN_RETRY_DELAYS_SECONDS = (0.01, 0.02)
_INIT_HARVEST_JOIN_TIMEOUT_SECONDS = 5.0
_STOP_HARVEST_JOIN_TIMEOUT_SECONDS = 5.0

_T = TypeVar("_T")


def _is_sqlite_cantopen_error(exc: sqlite3.OperationalError) -> bool:
    """Return True if *exc* represents SQLite SQLITE_CANTOPEN (code 14)."""
    code = getattr(exc, "sqlite_errorcode", None)
    cantopen_code = getattr(sqlite3, "SQLITE_CANTOPEN", None)
    if code is not None and cantopen_code is not None:
        return code == cantopen_code or (code & 0xFF) == cantopen_code
    return "unable to open database file" in str(exc).lower()


def _close_wal_anchor_conn(conn: sqlite3.Connection | None) -> None:
    """Close an idle WAL anchor connection safely (used by weakref.finalize)."""
    if conn is None:
        return
    try:
        conn.close()
    except Exception:
        pass


def _run_sqlite_cantopen_retry(
    owner: Any,
    fn: Callable[[sqlite3.Connection], _T],
    *,
    readonly: bool = False,
    with_db_lock: bool = True,
    begin_immediate: bool = False,
    timeout_seconds: float | None = None,
    max_attempts: int = SQLITE_CANTOPEN_MAX_ATTEMPTS,
    retry_delays: tuple[float, ...] = SQLITE_CANTOPEN_RETRY_DELAYS_SECONDS,
) -> _T:
    """Execute *fn(conn)* with bounded retry on transient SQLITE_CANTOPEN.

    Each retry rebuilds the SQLite connection so SQLite re-runs
    ``unixShmMap()`` after a concurrent WAL clean-close unlinks ``-shm``/``-wal``.
    """
    attempts = max(1, int(max_attempts))
    for attempt in range(attempts):
        try:
            if readonly:
                conn_cm = (
                    owner._connect_readonly(timeout_seconds=timeout_seconds)
                    if timeout_seconds is not None
                    else owner._connect_readonly()
                )
                with conn_cm as conn:
                    return fn(conn)
            if with_db_lock and hasattr(owner, "_db_lock"):
                with owner._db_lock:
                    with owner._connect() as conn:
                        if begin_immediate:
                            conn.execute("BEGIN IMMEDIATE")
                        return fn(conn)
            with owner._connect() as conn:
                if begin_immediate:
                    conn.execute("BEGIN IMMEDIATE")
                return fn(conn)
        except sqlite3.OperationalError as exc:
            if attempt < attempts - 1 and _is_sqlite_cantopen_error(exc):
                delay = (
                    retry_delays[attempt]
                    if attempt < len(retry_delays)
                    else (retry_delays[-1] if retry_delays else 0.01)
                )
                time.sleep(delay)
                continue
            raise


class LifecycleRuntimeMixin:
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
        self._wal_anchor_conn: sqlite3.Connection | None = None
        self._wal_anchor_finalizer: weakref.finalize | None = None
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
        self._reconciliation_lease_contention_lock = threading.Lock()
        self._reconciliation_lease_contention_backoff: dict[str, tuple[int, float, float]] = {}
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
            self._open_wal_anchor()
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
            self._closed = True
            harvest_wakeup = getattr(self, "_harvest_wakeup", None)
            if harvest_wakeup is not None:
                harvest_wakeup.set()
            harvest_thread = getattr(self, "_harvest_thread", None)
            try:
                executor = getattr(self, "_executor", None)
                if executor is not None:
                    executor.shutdown(wait=True, cancel_futures=True)
                harvest_executor = getattr(self, "_harvest_executor", None)
                if harvest_executor is not None:
                    harvest_executor.shutdown(wait=True, cancel_futures=True)
                if harvest_thread is not None and harvest_thread.is_alive():
                    harvest_thread.join(timeout=_INIT_HARVEST_JOIN_TIMEOUT_SECONDS)
            finally:
                harvest_still_alive = bool(
                    harvest_thread is not None and harvest_thread.is_alive()
                )
                try:
                    if not harvest_still_alive:
                        try:
                            self._close_wal_anchor()
                        finally:
                            self._release_process_lock()
                    else:
                        logger.warning(
                            "chatgpt_direct_client_init_harvest_stop_timed_out timeout=%.2f",
                            _INIT_HARVEST_JOIN_TIMEOUT_SECONDS,
                        )
                        finalizer = getattr(self, "_wal_anchor_finalizer", None)
                        self._wal_anchor_finalizer = None
                        if finalizer is not None and finalizer.alive:
                            finalizer.detach()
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
        root = Path(os.environ.get("CHATGPT_SESSION_OPS_ROOT", Path(__file__).resolve().parents[3]))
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
                harvest_timeout = _STOP_HARVEST_JOIN_TIMEOUT_SECONDS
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
                if self._harvest_thread.is_alive():
                    self._shutdown_timed_out = True
                    logger.warning(
                        "chatgpt_direct_client_harvest_stop_timed_out timeout=%.2f",
                        bounded_timeout if wait_timeout is not None else harvest_timeout,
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
                # database. Keep its WAL anchor and process lock until process
                # exit so closing the anchor fd cannot drop POSIX
                # fcntl(F_SETLK) WAL locks held by live threads and a
                # replacement Worker cannot start concurrently.
                if not getattr(self, "_shutdown_timed_out", False):
                    try:
                        self._close_wal_anchor()
                    finally:
                        self._release_process_lock()
                else:
                    finalizer = getattr(self, "_wal_anchor_finalizer", None)
                    self._wal_anchor_finalizer = None
                    if finalizer is not None and finalizer.alive:
                        finalizer.detach()
            finally:
                try:
                    self._release_process_cli_owner()
                finally:
                    _ACTIVE_DIRECT_CLIENTS.discard(self)

    def _open_wal_anchor(self) -> None:
        """Keep one idle autocommit connection open on WAL databases.

        Preventing SQLite's last-connection ``walClose()`` from unlinking
        ``-shm``/``-wal`` eliminates the race where an external root
        ``?mode=ro`` reader recreates ``-shm`` with ``0600 root:root`` before
        ``fchown()``, which causes ``SQLITE_CANTOPEN`` (code 14) for service
        connections. Because ``isolation_level=None`` is used and no
        transaction is ever left open, ``in_transaction`` stays False and
        ``PRAGMA wal_checkpoint(TRUNCATE)`` is never blocked.
        """
        if getattr(self, "_wal_anchor_conn", None) is not None:
            return
        if os.fspath(self.database_path) == ":memory:":
            return
        attempts = max(1, int(SQLITE_CANTOPEN_MAX_ATTEMPTS))
        retry_delays = SQLITE_CANTOPEN_RETRY_DELAYS_SECONDS
        for attempt in range(attempts):
            conn: sqlite3.Connection | None = None
            try:
                conn = sqlite3.connect(
                    str(self.database_path),
                    timeout=10,
                    isolation_level=None,
                    check_same_thread=False,
                )
                with contextlib.closing(conn.execute("PRAGMA journal_mode")) as cur:
                    row = cur.fetchone()
                journal_mode = (
                    str(row[0]).strip().lower()
                    if row and row[0] is not None
                    else ""
                )
                if journal_mode != "wal":
                    conn.close()
                    return
                with contextlib.closing(
                    conn.execute("SELECT 1 FROM sqlite_master LIMIT 1")
                ) as cur:
                    cur.fetchone()
                secure_sqlite_artifacts(self.database_path)
                self._wal_anchor_conn = conn
                self._wal_anchor_finalizer = weakref.finalize(
                    self, _close_wal_anchor_conn, conn
                )
                return
            except sqlite3.OperationalError as exc:
                if conn is not None:
                    _close_wal_anchor_conn(conn)
                if attempt < attempts - 1 and _is_sqlite_cantopen_error(exc):
                    delay = (
                        retry_delays[attempt]
                        if attempt < len(retry_delays)
                        else (retry_delays[-1] if retry_delays else 0.01)
                    )
                    time.sleep(delay)
                    continue
                raise
            except BaseException:
                if conn is not None:
                    _close_wal_anchor_conn(conn)
                raise

    def _close_wal_anchor(self) -> None:
        """Close and detach the idle WAL anchor connection idempotently."""
        finalizer = getattr(self, "_wal_anchor_finalizer", None)
        self._wal_anchor_finalizer = None
        if finalizer is not None and finalizer.alive:
            finalizer.detach()
        conn = getattr(self, "_wal_anchor_conn", None)
        self._wal_anchor_conn = None
        if conn is not None:
            _close_wal_anchor_conn(conn)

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
                _facade_attr("_release_process_lock_files", _release_process_lock_files)(lock_files)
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
        _facade_attr("_release_process_lock_files", _release_process_lock_files)(lock_files, suppress_errors=False)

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

    @contextmanager
    def _connect_readonly(
        self,
        *,
        timeout_seconds: float = CHATGPT_READONLY_SQLITE_TIMEOUT_SECONDS,
    ):
        if isinstance(timeout_seconds, bool) or not isinstance(
            timeout_seconds, (int, float)
        ):
            raise ValueError("timeout_seconds must be a finite number in (0, 1.0]")
        timeout = float(timeout_seconds)
        if (
            not math.isfinite(timeout)
            or timeout <= 0.0
            or timeout > CHATGPT_READONLY_SQLITE_MAX_TIMEOUT_SECONDS
        ):
            raise ValueError("timeout_seconds must be a finite number in (0, 1.0]")
        busy_timeout_ms = max(1, int(round(timeout * 1000)))
        db_path = Path(os.path.abspath(os.fspath(self.database_path)))
        database_uri = db_path.as_uri() + "?mode=ro"
        # Read-only probes must never create directories/files, tighten permissions,
        # or hold a 10s write-path busy_timeout on contention.
        wal_path = Path(f"{db_path}-wal")
        shm_path = Path(f"{db_path}-shm")
        # Never open/close -shm here: on POSIX, closing any fd to the -shm
        # inode drops all fcntl(F_SETLK) WAL locks held by other SQLite
        # connections in this process, allowing another process to truncate or
        # unlink -shm and trigger SIGBUS on active mmap() mappings.
        for attempt in range(3):
            try:
                wal_meta = wal_path.lstat()
            except FileNotFoundError:
                break
            except OSError as exc:
                raise sqlite3.OperationalError(
                    "SQLite WAL sidecar is inaccessible"
                ) from exc
            if not stat.S_ISREG(wal_meta.st_mode):
                raise sqlite3.OperationalError(
                    "SQLite WAL sidecar must be a regular non-symlink file"
                )
            shm_missing_exc: FileNotFoundError | None = None
            try:
                shm_meta = shm_path.lstat()
            except FileNotFoundError as exc:
                shm_missing_exc = exc
            except OSError as exc:
                raise sqlite3.OperationalError(
                    "SQLite WAL shared-memory sidecar is missing or inaccessible"
                ) from exc
            else:
                if not stat.S_ISREG(shm_meta.st_mode):
                    raise sqlite3.OperationalError(
                        "SQLite WAL shared-memory sidecar must be a regular non-symlink file"
                    )
                if os.access(shm_path, os.R_OK):
                    break
                if os.path.lexists(shm_path):
                    raise sqlite3.OperationalError(
                        "SQLite WAL shared-memory sidecar is missing or inaccessible"
                    )
            # SQLite unlinks -shm immediately before -wal on a clean close;
            # re-check briefly so a concurrent writer close does not false-fail.
            if attempt < 2:
                time.sleep(0.005)
                continue
            try:
                wal_path.lstat()
            except FileNotFoundError:
                break
            except OSError as exc:
                raise sqlite3.OperationalError(
                    "SQLite WAL sidecar is inaccessible"
                ) from exc
            raise sqlite3.OperationalError(
                "SQLite WAL shared-memory sidecar is missing or inaccessible"
            ) from shm_missing_exc
        conn = sqlite3.connect(
            database_uri,
            timeout=timeout,
            uri=True,
            isolation_level=None,
        )
        try:
            conn.row_factory = sqlite3.Row
            conn.execute(f"PRAGMA busy_timeout={busy_timeout_ms}")
            conn.execute("PRAGMA query_only=ON")
            yield conn
        finally:
            conn.close()

    def _run_with_sqlite_cantopen_retry(
        self,
        fn: Callable[[sqlite3.Connection], _T],
        *,
        readonly: bool = False,
        with_db_lock: bool = True,
        begin_immediate: bool = False,
        timeout_seconds: float | None = None,
        max_attempts: int = SQLITE_CANTOPEN_MAX_ATTEMPTS,
        retry_delays: tuple[float, ...] = SQLITE_CANTOPEN_RETRY_DELAYS_SECONDS,
    ) -> _T:
        return _run_sqlite_cantopen_retry(
            self,
            fn,
            readonly=readonly,
            with_db_lock=with_db_lock,
            begin_immediate=begin_immediate,
            timeout_seconds=timeout_seconds,
            max_attempts=max_attempts,
            retry_delays=retry_delays,
        )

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
