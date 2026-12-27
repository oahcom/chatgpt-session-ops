"""Private filesystem handling for SO-owned SQLite databases.

The parent directory is the primary confidentiality boundary: SQLite may
create WAL/SHM/journal sidecars after the connection is opened, so every
artifact must live in a service-owned directory that is not traversable by
other users. Files are additionally forced to mode 0600 as defense in depth.
"""

from __future__ import annotations

from contextlib import closing, nullcontext
import logging, os, sqlite3, stat, time
from pathlib import Path

_LOGGER = logging.getLogger(__name__)


_PRIVATE_DIRECTORY_MODE = 0o700
_PRIVATE_FILE_MODE = 0o600
_SQLITE_SUFFIXES = ("", "-wal", "-shm", "-journal")

DEFAULT_SQLITE_BUSY_TIMEOUT_MS, MIN_SQLITE_BUSY_TIMEOUT_MS, MAX_SQLITE_BUSY_TIMEOUT_MS, SQLITE_BUSY_TIMEOUT_ENV = 30000, 1000, 300000, "SO_MCP_SQLITE_BUSY_TIMEOUT_MS"
def sqlite_busy_timeout_ms():
    r = os.environ.get(SQLITE_BUSY_TIMEOUT_ENV, "").strip()
    try: return max(1000, min(int(r) if r else 30000, 300000))
    except ValueError: return 30000
def sqlite_connect_timeout_seconds(): return sqlite_busy_timeout_ms() / 1000.0
def is_sqlite_lock_error(e): return isinstance(e, sqlite3.OperationalError) and any(k in str(e).lower() for k in ("locked", "busy"))
def apply_sqlite_connection_pragmas(conn, *, foreign_keys=True, read_only=False):
    ms = sqlite_busy_timeout_ms()
    for p in (f"busy_timeout = {ms}", "temp_store = MEMORY") + (("query_only = ON",) if read_only else (("foreign_keys = ON",) if foreign_keys else ()) + ("synchronous = NORMAL",)): conn.execute("PRAGMA " + p)
    return ms
def run_with_sqlite_lock_retry(op, *, max_attempts=6, base_delay_seconds=0.25, max_delay_seconds=4.0, sleep_fn=None):
    n, s = max(1, int(max_attempts)), sleep_fn or time.sleep
    for i in range(n):
        try: return op()
        except sqlite3.OperationalError as e:
            if not is_sqlite_lock_error(e) or i + 1 >= n: raise
            s(min(max_delay_seconds, base_delay_seconds * 2 ** i))


def safe_rollback(conn, *, logger=None) -> None:
    """Roll back an active SQLite transaction without masking a primary error."""
    if not getattr(conn, "in_transaction", False):
        return
    try:
        conn.execute("ROLLBACK")
    except sqlite3.Error as exc:
        (logger or _LOGGER).warning("SQLite rollback failed: %s", exc)


def with_immediate_tx(
    connect_fn,
    body_fn,
    *,
    db_lock=None,
    max_attempts=3,
    base_delay_seconds=0.25,
    max_delay_seconds=4.0,
    sleep_fn=None,
):
    """Run body_fn(conn) inside BEGIN IMMEDIATE with lock retry and guarded ROLLBACK."""
    lock_ctx = db_lock if db_lock is not None else nullcontext()

    def _op():
        with lock_ctx, closing(connect_fn()) as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                result = body_fn(conn)
                conn.execute("COMMIT")
                return result
            except BaseException:
                safe_rollback(conn)
                raise

    return run_with_sqlite_lock_retry(
        _op,
        max_attempts=max_attempts,
        base_delay_seconds=base_delay_seconds,
        max_delay_seconds=max_delay_seconds,
        sleep_fn=sleep_fn,
    )


def _service_uid() -> int:
    getter = getattr(os, "geteuid", None)
    return getter() if getter is not None else os.getuid()


def _absolute_lexical_path(database: str | os.PathLike[str]) -> Path:
    """Make a path absolute without resolving away symlink components."""
    return Path(os.path.abspath(os.path.expanduser(os.fspath(database))))


def _reject_symlink_components(path: Path) -> None:
    """Reject symlinks anywhere in the DB path, including its parent chain."""
    current = Path(path.anchor)
    for component in path.parts[1:]:
        current = current / component
        try:
            metadata = current.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(metadata.st_mode):
            raise PermissionError("SQLite path must not contain symlinks: %s" % current)


def _secure_regular_file(
    path: Path, *, allow_missing: bool = True, allow_disappear: bool = False
) -> None:
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        if allow_missing:
            return
        raise
    if not stat.S_ISREG(metadata.st_mode):
        raise PermissionError("SQLite artifact must be a regular non-symlink file: %s" % path)
    if metadata.st_uid != _service_uid():
        raise PermissionError("SQLite artifact must be owned by the service user: %s" % path)
    try:
        os.chmod(path, _PRIVATE_FILE_MODE, follow_symlinks=False)
    except FileNotFoundError:
        # SQLite may remove a transient WAL/SHM/journal file while another
        # connection is closing. The private parent still protects the DB.
        if allow_disappear:
            return
        raise
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        if allow_disappear:
            return
        raise
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != _service_uid():
        raise PermissionError("SQLite artifact changed while securing permissions: %s" % path)
    if stat.S_IMODE(metadata.st_mode) != _PRIVATE_FILE_MODE:
        raise PermissionError("SQLite artifact must have mode 0600: %s" % path)


def prepare_private_sqlite_path(database: str | os.PathLike[str]) -> Path | None:
    """Create/check a private DB parent before SQLite can create any files.

    ``:memory:`` is retained for isolated in-memory tests and callers. File
    databases require a service-owned, non-symlink directory with no group or
    other permissions. Existing DB files are tightened to 0600, never read.
    """
    if os.fspath(database) == ":memory:":
        return None
    path = _absolute_lexical_path(database)
    _reject_symlink_components(path)
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True, mode=_PRIVATE_DIRECTORY_MODE)
    # Re-check after mkdir so a symlinked ancestor is never accepted as the
    # private directory boundary.
    _reject_symlink_components(path)
    parent_metadata = parent.lstat()
    if not stat.S_ISDIR(parent_metadata.st_mode):
        raise PermissionError("SQLite parent must be a real directory: %s" % parent)
    if parent_metadata.st_uid != _service_uid():
        raise PermissionError("SQLite parent must be owned by the service user: %s" % parent)
    if stat.S_IMODE(parent_metadata.st_mode) & 0o077:
        raise PermissionError("SQLite parent directory must have mode 0700 or stricter: %s" % parent)
    _secure_regular_file(path)
    return path


def secure_sqlite_artifacts(database: str | os.PathLike[str]) -> None:
    """Force the DB and any live SQLite sidecars to service-private mode."""
    if os.fspath(database) == ":memory:":
        return
    path = _absolute_lexical_path(database)
    _reject_symlink_components(path)
    _secure_regular_file(path, allow_missing=False)
    for suffix in _SQLITE_SUFFIXES[1:]:
        _secure_regular_file(
            Path(str(path) + suffix), allow_missing=True, allow_disappear=True
        )
