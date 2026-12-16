"""AST guardrail and real multiprocess stress tests for SQLite WAL POSIX locks.

Background (PR #440 -> SIGBUS incident, fixed in PR #675):
On Linux/POSIX, fcntl(F_SETLK) byte-range locks are bound to (process, inode).
Closing *any* file descriptor pointing to a SQLite database or its -shm/-wal
sidecars immediately releases ALL POSIX locks held by EVERY SQLite connection
in the same process on that inode. If a concurrent process (e.g. so-mcp-worker)
then checkpoints and unlinks/truncates -shm, active mmap() readers in so-mcp
crash with SIGBUS (exit status 7/BUS).
"""

from __future__ import annotations

import ast
import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
RUNTIME_SRC_ROOT = REPO_ROOT / "src"

_SQLITE_PATH_TOKENS = (
    "-shm",
    "-wal",
    "-journal",
    ".sqlite",
    ".sqlite3",
)

_SQLITE_VAR_HINTS = (
    "db_path",
    "database_path",
    "shm_path",
    "wal_path",
    "journal_path",
    "sqlite_path",
    "sidecar",
)

_POSIX_LOCK_REASON = (
    "Never open/close raw file descriptors on SQLite DB/-shm/-wal/-journal "
    "files in runtime code: on POSIX, closing any fd to the inode releases "
    "all fcntl(F_SETLK) WAL locks held by other SQLite connections in the "
    "same process, allowing concurrent writers to unlink/truncate -shm and "
    "trigger SIGBUS on active mmap() readers. Use lstat()/os.access()/"
    "os.chmod(..., follow_symlinks=False) instead."
)


def _name_suggests_sqlite_path(name: str) -> bool:
    lowered = name.lower()
    if lowered in ("database", "db", "shm", "wal"):
        return True
    return any(hint in lowered for hint in _SQLITE_VAR_HINTS)


def _expr_references_sqlite_path(node: ast.AST, tainted: set[str]) -> bool:
    """Return True if an AST expression constructs or references a SQLite path."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        lowered = node.value.lower()
        return any(tok in lowered for tok in _SQLITE_PATH_TOKENS)
    if isinstance(node, ast.Name):
        return node.id in tainted or _name_suggests_sqlite_path(node.id)
    if isinstance(node, ast.Attribute):
        if _name_suggests_sqlite_path(node.attr):
            return True
        return _expr_references_sqlite_path(node.value, tainted)
    if isinstance(node, ast.JoinedStr):
        return any(_expr_references_sqlite_path(v, tainted) for v in node.values)
    if isinstance(node, ast.FormattedValue):
        return _expr_references_sqlite_path(node.value, tainted)
    if isinstance(node, ast.BinOp):
        return _expr_references_sqlite_path(
            node.left, tainted
        ) or _expr_references_sqlite_path(node.right, tainted)
    if isinstance(node, ast.Call):
        func_name = _dotted_name(node.func)
        if func_name in (
            "Path",
            "pathlib.Path",
            "str",
            "os.fspath",
            "os.path.abspath",
            "os.path.expanduser",
            "os.path.join",
        ):
            return any(
                _expr_references_sqlite_path(arg, tainted) for arg in node.args
            )
    return False


def _dotted_name(node: ast.AST) -> str:
    parts: list[str] = []
    cur: ast.AST | None = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        return ".".join(reversed(parts))
    return ""


def _target_names(target: ast.AST) -> list[str]:
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, (ast.Tuple, ast.List)):
        out: list[str] = []
        for elt in target.elts:
            out.extend(_target_names(elt))
        return out
    return []


class _SQLiteRawOpenScanner(ast.NodeVisitor):
    """AST visitor detecting os.open/open/Path.open on SQLite DB or WAL sidecars."""

    def __init__(self, rel_path: str) -> None:
        self.rel_path = rel_path
        self.violations: list[str] = []
        self._scopes: list[set[str]] = [set()]

    @property
    def _tainted(self) -> set[str]:
        merged: set[str] = set()
        for scope in self._scopes:
            merged.update(scope)
        return merged

    def _mark(self, name: str) -> None:
        self._scopes[-1].add(name)

    def _visit_func(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self._scopes.append(set())
        try:
            all_args = (
                list(node.args.posonlyargs)
                + list(node.args.args)
                + list(node.args.kwonlyargs)
            )
            for arg in all_args:
                if _name_suggests_sqlite_path(arg.arg):
                    self._mark(arg.arg)
            self.generic_visit(node)
        finally:
            self._scopes.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_func(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_func(node)

    def visit_Assign(self, node: ast.Assign) -> None:
        if _expr_references_sqlite_path(node.value, self._tainted):
            for target in node.targets:
                for name in _target_names(target):
                    self._mark(name)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if node.value is not None and _expr_references_sqlite_path(
            node.value, self._tainted
        ):
            for name in _target_names(node.target):
                self._mark(name)
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        func_name = _dotted_name(node.func)
        tainted = self._tainted

        if func_name in (
            "os.open",
            "open",
            "io.open",
            "builtins.open",
            "io.FileIO",
            "FileIO",
        ):
            target_arg: ast.AST | None = node.args[0] if node.args else None
            if target_arg is None:
                for kw in node.keywords:
                    if kw.arg in ("path", "file"):
                        target_arg = kw.value
                        break
            if target_arg is not None and _expr_references_sqlite_path(
                target_arg, tainted
            ):
                self.violations.append(
                    f"{self.rel_path}:{node.lineno}: forbidden {func_name}() "
                    f"on SQLite DB/sidecar path. {_POSIX_LOCK_REASON}"
                )
        elif func_name in ("shutil.copy", "shutil.copy2", "shutil.copyfile"):
            candidate_args: list[ast.AST] = list(node.args[:2])
            for kw in node.keywords:
                if kw.arg in ("src", "dst"):
                    candidate_args.append(kw.value)
            if any(
                _expr_references_sqlite_path(arg, tainted) for arg in candidate_args
            ):
                self.violations.append(
                    f"{self.rel_path}:{node.lineno}: forbidden {func_name}() "
                    f"on SQLite DB/sidecar path. {_POSIX_LOCK_REASON}"
                )
        elif isinstance(node.func, ast.Attribute) and node.func.attr in (
            "open",
            "read_bytes",
            "read_text",
            "write_bytes",
            "write_text",
        ):
            if _expr_references_sqlite_path(node.func.value, tainted):
                self.violations.append(
                    f"{self.rel_path}:{node.lineno}: forbidden "
                    f"Path.{node.func.attr}() on SQLite DB/sidecar path. "
                    f"{_POSIX_LOCK_REASON}"
                )

        self.generic_visit(node)


def scan_source_for_sqlite_raw_opens(source: str, rel_path: str) -> list[str]:
    tree = ast.parse(source, filename=rel_path)
    scanner = _SQLiteRawOpenScanner(rel_path)
    scanner.visit(tree)
    return scanner.violations


class SQLiteWalPosixLockAstGuardTests(unittest.TestCase):
    def test_runtime_src_never_opens_raw_fd_on_sqlite_db_or_wal_sidecars(self):
        violations: list[str] = []
        scanned = 0
        for py_file in sorted(RUNTIME_SRC_ROOT.rglob("*.py")):
            scanned += 1
            rel = py_file.relative_to(REPO_ROOT).as_posix()
            source = py_file.read_text(encoding="utf-8")
            violations.extend(scan_source_for_sqlite_raw_opens(source, rel))
        self.assertGreater(scanned, 20)
        self.assertEqual(violations, [], "\n".join(violations))

    def test_ast_guard_catches_pr440_style_regressions_and_allows_safe_ops(self):
        bad_samples = [
            (
                "pr440_os_open_shm",
                "import os\nfrom pathlib import Path\n"
                "def f(db_path):\n"
                "    shm_path = Path(f'{db_path}-shm')\n"
                "    fd = os.open(shm_path, os.O_RDONLY)\n"
                "    os.close(fd)\n",
            ),
            (
                "builtin_open_wal",
                "def f(self):\n"
                "    with open(str(self.database_path) + '-wal', 'rb') as fh:\n"
                "        return fh.read(1)\n",
            ),
            (
                "path_open_shm",
                "from pathlib import Path\n"
                "def f(db_path):\n"
                "    p = Path(f'{db_path}-shm')\n"
                "    with p.open('rb') as fh:\n"
                "        return fh.read(1)\n",
            ),
            (
                "os_open_main_sqlite",
                "import os\n"
                "def f():\n"
                "    fd = os.open('/tmp/so_mcp.sqlite3', os.O_RDONLY)\n"
                "    os.close(fd)\n",
            ),
            (
                "path_read_bytes_shm",
                "from pathlib import Path\n"
                "def f(db_path):\n"
                "    return Path(f'{db_path}-shm').read_bytes()\n",
            ),
            (
                "path_read_text_wal",
                "from pathlib import Path\n"
                "def f(db_path):\n"
                "    return Path(f'{db_path}-wal').read_text()\n",
            ),
            (
                "path_write_bytes_shm",
                "from pathlib import Path\n"
                "def f(db_path):\n"
                "    Path(f'{db_path}-shm').write_bytes(b'')\n",
            ),
            (
                "path_write_text_wal",
                "from pathlib import Path\n"
                "def f(db_path):\n"
                "    Path(f'{db_path}-wal').write_text('')\n",
            ),
            (
                "io_fileio_shm",
                "import io\nfrom pathlib import Path\n"
                "def f(db_path):\n"
                "    shm_path = Path(f'{db_path}-shm')\n"
                "    return io.FileIO(shm_path, 'rb')\n",
            ),
            (
                "shutil_copy_sqlite",
                "import shutil\n"
                "def f(db_path):\n"
                "    shutil.copy(db_path, '/tmp/backup.bin')\n",
            ),
            (
                "shutil_copy2_wal",
                "import shutil\n"
                "def f(wal_path):\n"
                "    shutil.copy2(wal_path, '/tmp/backup-wal')\n",
            ),
            (
                "shutil_copyfile_shm",
                "import shutil\n"
                "def f(shm_path):\n"
                "    shutil.copyfile('/tmp/src.bin', shm_path)\n",
            ),
        ]
        for label, code in bad_samples:
            with self.subTest(sample=label):
                found = scan_source_for_sqlite_raw_opens(code, f"virtual/{label}.py")
                self.assertTrue(found, f"AST guard missed forbidden pattern: {label}")
                self.assertIn("fcntl(F_SETLK)", found[0])

        safe_code = (
            "import os\nfrom pathlib import Path\n"
            "def f(db_path, lock_path):\n"
            "    shm_path = Path(f'{db_path}-shm')\n"
            "    _ = shm_path.lstat()\n"
            "    _ = os.access(shm_path, os.R_OK)\n"
            "    os.chmod(shm_path, 0o600, follow_symlinks=False)\n"
            "    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)\n"
            "    os.close(fd)\n"
        )
        self.assertEqual(
            scan_source_for_sqlite_raw_opens(safe_code, "virtual/safe.py"),
            [],
        )


_WORKER_STRESS_SCRIPT = r"""
import json
import sqlite3
import sys
import time
from pathlib import Path

repo_root, db_path, accounts_dir, runtime_dir, ready_flag_path, stop_flag_path = sys.argv[1:7]
sys.path.insert(0, repo_root)

from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient

ready_flag = Path(ready_flag_path)
stop_flag = Path(stop_flag_path)
worker = ChatGPTDirectClient(
    Path(db_path),
    repository_root=Path(repo_root),
    accounts_dir=Path(accounts_dir),
    runtime_dir=Path(runtime_dir),
    execution_mode="worker",
    enable_async_harvest=False,
)
writes = 0
checkpoints = 0
errors = []
hard_deadline = time.monotonic() + 25.0
try:
    worker._record_worker_heartbeat(force=True)
    writes += 1
    ready_flag.write_text("ready", encoding="utf-8")
    while not stop_flag.exists() and time.monotonic() < hard_deadline:
        try:
            worker._record_worker_heartbeat(force=True)
            writes += 1
            if writes % 5 == 0:
                with worker._connect() as conn:
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
                checkpoints += 1
        except Exception as exc:
            errors.append(f"{type(exc).__name__}: {exc}")
        time.sleep(0.005)
finally:
    worker.stop()

print(json.dumps({"writes": writes, "checkpoints": checkpoints, "errors": errors}))
sys.exit(0 if not errors else 2)
"""

_GATEWAY_STRESS_SCRIPT = r"""
import json
import os
import sqlite3
import sys
import threading
import time
from pathlib import Path

repo_root, db_path, accounts_dir, runtime_dir, duration_s = sys.argv[1:6]
sys.path.insert(0, repo_root)

from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient

gateway = ChatGPTDirectClient(
    Path(db_path),
    repository_root=Path(repo_root),
    accounts_dir=Path(accounts_dir),
    runtime_dir=Path(runtime_dir),
    execution_mode="gateway",
    enable_async_harvest=False,
)

stop_at = time.monotonic() + float(duration_s)
counts = {"heartbeats": 0, "rw_reads": 0}
errors = []
lock = threading.Lock()


def heartbeat_reader():
    while time.monotonic() < stop_at:
        try:
            hb = gateway.worker_heartbeat_snapshot()
            if not hb.get("present"):
                with lock:
                    errors.append(f"heartbeat_not_present: {hb}")
            else:
                with lock:
                    counts["heartbeats"] += 1
        except Exception as exc:
            with lock:
                errors.append(f"hb:{type(exc).__name__}: {exc}")


def active_wal_reader():
    while time.monotonic() < stop_at:
        try:
            with gateway._connect() as conn:
                conn.execute("BEGIN")
                conn.execute(
                    "SELECT loop_seq FROM chatgpt_worker_heartbeat LIMIT 1"
                ).fetchall()
                time.sleep(0.002)
                conn.execute("COMMIT")
            with lock:
                counts["rw_reads"] += 1
        except Exception as exc:
            with lock:
                errors.append(f"rw:{type(exc).__name__}: {exc}")


threads = [
    threading.Thread(target=heartbeat_reader, daemon=True),
    threading.Thread(target=heartbeat_reader, daemon=True),
    threading.Thread(target=active_wal_reader, daemon=True),
]
for t in threads:
    t.start()
for t in threads:
    t.join(timeout=float(duration_s) + 10.0)
gateway.stop()

print(json.dumps({"counts": counts, "errors": errors}))
sys.exit(0 if not errors else 2)
"""

_BEGIN_IMMEDIATE_WORKER_STRESS_SCRIPT = r"""
import json
import sys
import time
from pathlib import Path

repo_root, db_path, accounts_dir, runtime_dir, ready_flag_path, stop_flag_path = sys.argv[1:7]
sys.path.insert(0, repo_root)

from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient

ready_flag = Path(ready_flag_path)
stop_flag = Path(stop_flag_path)
worker = ChatGPTDirectClient(
    Path(db_path),
    repository_root=Path(repo_root),
    accounts_dir=Path(accounts_dir),
    runtime_dir=Path(runtime_dir),
    execution_mode="worker",
    enable_async_harvest=False,
)
counts = {"cleanup": 0, "refresh": 0, "dispatch": 0, "heartbeats": 0, "checkpoints": 0}
errors = []
hard_deadline = time.monotonic() + 25.0
try:
    worker._record_worker_heartbeat(force=True)
    counts["heartbeats"] += 1
    ready_flag.write_text("ready", encoding="utf-8")
    while not stop_flag.exists() and time.monotonic() < hard_deadline:
        try:
            worker._cleanup_orphaned_reconciliations()
            counts["cleanup"] += 1
            worker._process_snapshot_refresh_requests()
            counts["refresh"] += 1
            worker._dispatch_due_reconciliations()
            counts["dispatch"] += 1
            if counts["cleanup"] % 4 == 0:
                worker._record_worker_heartbeat(force=True)
                counts["heartbeats"] += 1
                with worker._connect() as conn:
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
                counts["checkpoints"] += 1
        except Exception as exc:
            errors.append(f"{type(exc).__name__}: {exc}")
        time.sleep(0.002)
finally:
    worker.stop()

print(json.dumps({"counts": counts, "errors": errors}))
sys.exit(0 if not errors else 2)
"""


class SQLiteWalMultiprocessConcurrencyTests(unittest.TestCase):
    def test_concurrent_gateway_reads_and_worker_wal_checkpoints_zero_sigbus(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            os.chmod(root, 0o700)
            db_path = root / "so_mcp.sqlite3"
            accounts_dir = root / "accounts"
            accounts_dir.mkdir(mode=0o700)
            worker_runtime = root / "worker_runtime"
            worker_runtime.mkdir(mode=0o700)
            gateway_runtime = root / "gateway_runtime"
            gateway_runtime.mkdir(mode=0o700)

            duration_s = "2.5"
            ready_flag = root / "worker.ready"
            stop_flag = root / "worker.stop"
            worker_proc = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    _WORKER_STRESS_SCRIPT,
                    str(REPO_ROOT),
                    str(db_path),
                    str(accounts_dir),
                    str(worker_runtime),
                    str(ready_flag),
                    str(stop_flag),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            ready_deadline = time.monotonic() + 15.0
            while not ready_flag.exists() and time.monotonic() < ready_deadline:
                if worker_proc.poll() is not None:
                    break
                time.sleep(0.02)
            self.assertTrue(
                ready_flag.exists(),
                f"Worker did not write initial heartbeat before startup deadline",
            )
            gateway_proc = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    _GATEWAY_STRESS_SCRIPT,
                    str(REPO_ROOT),
                    str(db_path),
                    str(accounts_dir),
                    str(gateway_runtime),
                    duration_s,
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )

            try:
                g_out, g_err = gateway_proc.communicate(timeout=30)
            finally:
                stop_flag.write_text("stop", encoding="utf-8")
            w_out, w_err = worker_proc.communicate(timeout=30)

            sigbus_rc = -getattr(signal, "SIGBUS", 7)
            self.assertNotEqual(
                gateway_proc.returncode,
                sigbus_rc,
                f"Gateway crashed with SIGBUS! stderr={g_err!r}",
            )
            self.assertNotEqual(
                worker_proc.returncode,
                sigbus_rc,
                f"Worker crashed with SIGBUS! stderr={w_err!r}",
            )
            self.assertEqual(
                worker_proc.returncode,
                0,
                f"Worker failed rc={worker_proc.returncode} out={w_out!r} err={w_err!r}",
            )
            self.assertEqual(
                gateway_proc.returncode,
                0,
                f"Gateway failed rc={gateway_proc.returncode} out={g_out!r} err={g_err!r}",
            )

            w_data = json.loads(w_out.strip().splitlines()[-1])
            g_data = json.loads(g_out.strip().splitlines()[-1])
            self.assertEqual(w_data["errors"], [])
            self.assertEqual(g_data["errors"], [])
            self.assertGreaterEqual(w_data["writes"], 15)
            self.assertGreaterEqual(w_data["checkpoints"], 3)
            self.assertGreaterEqual(g_data["counts"]["heartbeats"], 50)
            self.assertGreaterEqual(g_data["counts"]["rw_reads"], 20)

    @unittest.skipIf(os.name != "posix", "POSIX fcntl(F_SETLK) lock test requires POSIX")
    def test_concurrent_readonly_burst_preserves_posix_fcntl_lock_on_shm(self):
        from contextlib import closing
        import fcntl
        import threading

        from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            os.chmod(root, 0o700)
            db_path = root / "so_mcp.sqlite3"
            accounts_dir = root / "accounts"
            accounts_dir.mkdir(mode=0o700)
            runtime_dir = root / "runtime"
            runtime_dir.mkdir(mode=0o700)

            worker = ChatGPTDirectClient(
                db_path,
                repository_root=REPO_ROOT,
                accounts_dir=accounts_dir,
                runtime_dir=runtime_dir,
                execution_mode="worker",
                enable_async_harvest=False,
            )
            gateway = ChatGPTDirectClient(
                db_path,
                repository_root=REPO_ROOT,
                accounts_dir=accounts_dir,
                runtime_dir=runtime_dir,
                execution_mode="gateway",
                enable_async_harvest=False,
            )
            try:
                worker._record_worker_heartbeat(force=True)
                with closing(sqlite3.connect(str(db_path), isolation_level=None)) as wal_conn:
                    wal_conn.execute("BEGIN IMMEDIATE")
                    wal_conn.execute(
                        "UPDATE chatgpt_worker_heartbeat SET loop_seq = loop_seq + 1"
                    )
                    wal_conn.execute("COMMIT")
                    shm_path = Path(f"{db_path}-shm")
                    self.assertTrue(shm_path.exists())

                    lock_fd = os.open(shm_path, os.O_RDWR)
                    try:
                        fcntl.lockf(
                            lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB, 1, 512, os.SEEK_SET
                        )
                        errors: list[str] = []

                        def _burst():
                            for _ in range(50):
                                try:
                                    hb = gateway.worker_heartbeat_snapshot()
                                    if not hb.get("present"):
                                        errors.append(f"missing:{hb}")
                                except Exception as exc:
                                    errors.append(f"{type(exc).__name__}:{exc}")

                        threads = [
                            threading.Thread(target=_burst) for _ in range(4)
                        ]
                        for t in threads:
                            t.start()
                        for t in threads:
                            t.join(timeout=15.0)
                        self.assertEqual(errors, [])

                        probe = subprocess.run(
                            [
                                sys.executable,
                                "-c",
                                "import errno, fcntl, os, sys\n"
                                "fd = os.open(sys.argv[1], os.O_RDWR)\n"
                                "try:\n"
                                "  fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB, 1, 512, os.SEEK_SET)\n"
                                "except OSError as e:\n"
                                "  sys.exit(0 if e.errno in (errno.EAGAIN, errno.EACCES) else 3)\n"
                                "finally:\n"
                                "  os.close(fd)\n"
                                "sys.exit(1)",
                                str(shm_path),
                            ],
                            capture_output=True,
                            text=True,
                            timeout=10.0,
                            check=False,
                        )
                        self.assertEqual(
                            probe.returncode,
                            0,
                            f"POSIX fcntl lock on -shm was dropped! rc={probe.returncode} err={probe.stderr!r}",
                        )
                    finally:
                        os.close(lock_fd)
            finally:
                gateway.stop()
                worker.stop()

    def test_concurrent_begin_immediate_and_readonly_wal_zero_sigbus_zero_cantopen(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            os.chmod(root, 0o700)
            db_path = root / "so_mcp.sqlite3"
            accounts_dir = root / "accounts"
            accounts_dir.mkdir(mode=0o700)
            worker_runtime = root / "worker_runtime"
            worker_runtime.mkdir(mode=0o700)
            gateway_runtime = root / "gateway_runtime"
            gateway_runtime.mkdir(mode=0o700)

            duration_s = "2.5"
            ready_flag = root / "worker.ready"
            stop_flag = root / "worker.stop"
            worker_proc = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    _BEGIN_IMMEDIATE_WORKER_STRESS_SCRIPT,
                    str(REPO_ROOT),
                    str(db_path),
                    str(accounts_dir),
                    str(worker_runtime),
                    str(ready_flag),
                    str(stop_flag),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            ready_deadline = time.monotonic() + 15.0
            while not ready_flag.exists() and time.monotonic() < ready_deadline:
                if worker_proc.poll() is not None:
                    break
                time.sleep(0.02)
            self.assertTrue(
                ready_flag.exists(),
                "Worker did not write initial heartbeat before startup deadline",
            )
            gateway_proc = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    _GATEWAY_STRESS_SCRIPT,
                    str(REPO_ROOT),
                    str(db_path),
                    str(accounts_dir),
                    str(gateway_runtime),
                    duration_s,
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )

            try:
                g_out, g_err = gateway_proc.communicate(timeout=30)
            finally:
                stop_flag.write_text("stop", encoding="utf-8")
            w_out, w_err = worker_proc.communicate(timeout=30)

            sigbus_rc = -getattr(signal, "SIGBUS", 7)
            self.assertNotEqual(
                gateway_proc.returncode,
                sigbus_rc,
                f"Gateway crashed with SIGBUS! stderr={g_err!r}",
            )
            self.assertNotEqual(
                worker_proc.returncode,
                sigbus_rc,
                f"Worker crashed with SIGBUS! stderr={w_err!r}",
            )
            self.assertEqual(
                worker_proc.returncode,
                0,
                f"Worker failed rc={worker_proc.returncode} out={w_out!r} err={w_err!r}",
            )
            self.assertEqual(
                gateway_proc.returncode,
                0,
                f"Gateway failed rc={gateway_proc.returncode} out={g_out!r} err={g_err!r}",
            )

            w_data = json.loads(w_out.strip().splitlines()[-1])
            g_data = json.loads(g_out.strip().splitlines()[-1])
            self.assertEqual(w_data["errors"], [])
            self.assertEqual(g_data["errors"], [])
            self.assertGreaterEqual(w_data["counts"]["cleanup"], 10)
            self.assertGreaterEqual(w_data["counts"]["refresh"], 10)
            self.assertGreaterEqual(w_data["counts"]["dispatch"], 10)
            self.assertGreaterEqual(g_data["counts"]["heartbeats"], 30)


_EXTERNAL_RO_STRESS_SCRIPT = r"""
import json
import sqlite3
import sys
import time
from pathlib import Path

db_path, duration_s = sys.argv[1:3]
db_uri = Path(db_path).resolve().as_uri() + "?mode=ro"
stop_at = time.monotonic() + float(duration_s)
ro_reads = 0
errors = []
while time.monotonic() < stop_at:
    conn = None
    try:
        conn = sqlite3.connect(db_uri, timeout=1.0, uri=True, isolation_level=None)
        conn.execute("PRAGMA busy_timeout=1000")
        conn.execute("PRAGMA query_only=ON")
        rows = conn.execute(
            "SELECT loop_seq FROM chatgpt_worker_heartbeat LIMIT 1"
        ).fetchall()
        if rows:
            ro_reads += 1
    except Exception as exc:
        errors.append(f"{type(exc).__name__}: {exc}")
    finally:
        if conn is not None:
            conn.close()

print(json.dumps({"ro_reads": ro_reads, "errors": errors}))
sys.exit(0 if not errors else 2)
"""


class SQLiteWalAnchorLifecycleTests(unittest.TestCase):
    def test_wal_anchor_pins_shm_without_blocking_truncate_checkpoint_and_cleans_on_stop(
        self,
    ):
        from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            os.chmod(root, 0o700)
            db_path = root / "so_mcp.sqlite3"
            wal_path = Path(f"{db_path}-wal")
            shm_path = Path(f"{db_path}-shm")
            accounts_dir = root / "accounts"
            accounts_dir.mkdir(mode=0o700)
            runtime_dir = root / "runtime"
            runtime_dir.mkdir(mode=0o700)

            client = ChatGPTDirectClient(
                db_path,
                repository_root=REPO_ROOT,
                accounts_dir=accounts_dir,
                runtime_dir=runtime_dir,
                execution_mode="worker",
                enable_async_harvest=False,
            )
            try:
                self.assertIsNotNone(client._wal_anchor_conn)
                self.assertFalse(client._wal_anchor_conn.in_transaction)
                self.assertTrue(shm_path.exists())

                # Short-lived _connect() write & read close immediately, yet -shm stays pinned.
                client._record_worker_heartbeat(force=True)
                with client._connect() as conn:
                    rows = conn.execute(
                        "SELECT loop_seq FROM chatgpt_worker_heartbeat"
                    ).fetchall()
                    self.assertEqual(len(rows), 1)
                self.assertTrue(shm_path.exists())
                self.assertFalse(client._wal_anchor_conn.in_transaction)

                # An independent connection must be able to TRUNCATE-checkpoint without blocking.
                other_conn = sqlite3.connect(str(db_path), isolation_level=None)
                try:
                    ckpt = tuple(
                        other_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                    )
                finally:
                    other_conn.close()
                self.assertEqual(ckpt, (0, 0, 0))
                self.assertTrue(wal_path.exists())
                self.assertEqual(wal_path.stat().st_size, 0)
                self.assertTrue(shm_path.exists())
            finally:
                client.stop()

            self.assertIsNone(client._wal_anchor_conn)
            self.assertFalse(shm_path.exists())
            self.assertFalse(wal_path.exists())

    def test_wal_anchor_preserved_on_timed_out_shutdown_for_posix_lock_safety(self):
        from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            os.chmod(root, 0o700)
            db_path = root / "so_mcp.sqlite3"
            shm_path = Path(f"{db_path}-shm")
            accounts_dir = root / "accounts"
            accounts_dir.mkdir(mode=0o700)
            runtime_dir = root / "runtime"
            runtime_dir.mkdir(mode=0o700)

            client = ChatGPTDirectClient(
                db_path,
                repository_root=REPO_ROOT,
                accounts_dir=accounts_dir,
                runtime_dir=runtime_dir,
                execution_mode="worker",
                enable_async_harvest=False,
            )
            try:
                anchor_conn = client._wal_anchor_conn
                anchor_finalizer = client._wal_anchor_finalizer
                self.assertIsNotNone(anchor_conn)
                self.assertIsNotNone(anchor_finalizer)
                self.assertTrue(anchor_finalizer.alive)
                self.assertTrue(shm_path.exists())

                # Simulate bounded stop() timing out while worker threads are still alive.
                client._shutdown_timed_out = True
                client.stop()

                # Anchor connection must remain open (and its finalizer detached) so
                # closing the -shm fd cannot drop POSIX fcntl(F_SETLK) locks on live threads.
                self.assertIs(client._wal_anchor_conn, anchor_conn)
                self.assertFalse(anchor_finalizer.alive)
                self.assertEqual(anchor_conn.execute("SELECT 1").fetchone()[0], 1)
                self.assertFalse(anchor_conn.in_transaction)
                self.assertTrue(shm_path.exists())
            finally:
                client._close_wal_anchor()
                client._release_process_lock()

            self.assertIsNone(client._wal_anchor_conn)
            self.assertFalse(shm_path.exists())

    @unittest.skipIf(os.name != "posix", "POSIX flock verification requires POSIX")
    def test_init_failure_stops_and_joins_harvest_thread_before_closing_wal_anchor_and_lock(
        self,
    ):
        import fcntl
        import threading
        from unittest.mock import patch

        from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            os.chmod(root, 0o700)
            db_path = root / "so_mcp.sqlite3"
            shm_path = Path(f"{db_path}-shm")
            lock_path = Path(f"{db_path}.lock")
            accounts_dir = root / "accounts"
            accounts_dir.mkdir(mode=0o700)
            runtime_dir = root / "runtime"
            runtime_dir.mkdir(mode=0o700)

            harvest_entered = threading.Event()
            harvest_exited = threading.Event()
            anchor_open_on_exit: list[bool] = []
            captured: list[ChatGPTDirectClient] = []

            def _fake_harvest_loop(client_self):
                harvest_entered.set()
                client_self._harvest_wakeup.wait(timeout=5.0)
                anchor_open_on_exit.append(client_self._wal_anchor_conn is not None)
                harvest_exited.set()

            def _failing_recover(client_self):
                self.assertTrue(
                    harvest_entered.wait(timeout=5.0),
                    "harvest thread did not start before _recover_queued_jobs",
                )
                captured.append(client_self)
                raise RuntimeError("injected_recover_queued_jobs_failure")

            with (
                patch.object(ChatGPTDirectClient, "_harvest_loop", _fake_harvest_loop),
                patch.object(
                    ChatGPTDirectClient, "_recover_queued_jobs", _failing_recover
                ),
            ):
                with self.assertRaisesRegex(
                    RuntimeError, "injected_recover_queued_jobs_failure"
                ):
                    ChatGPTDirectClient(
                        db_path,
                        repository_root=REPO_ROOT,
                        accounts_dir=accounts_dir,
                        runtime_dir=runtime_dir,
                        execution_mode="worker",
                        enable_async_harvest=True,
                    )

            self.assertEqual(len(captured), 1)
            client = captured[0]
            self.assertTrue(client._closed)
            self.assertTrue(harvest_exited.is_set())
            self.assertEqual(anchor_open_on_exit, [True])
            self.assertIsNotNone(client._harvest_thread)
            self.assertFalse(client._harvest_thread.is_alive())
            self.assertIsNone(client._wal_anchor_conn)
            self.assertFalse(shm_path.exists())
            self.assertEqual(client._process_lock_files, ())

            # Process lock must be released so a fresh flock succeeds immediately.
            fd = os.open(lock_path, os.O_RDWR)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    @unittest.skipIf(os.name != "posix", "POSIX flock verification requires POSIX")
    def test_init_failure_preserves_wal_anchor_and_lock_when_harvest_join_times_out(
        self,
    ):
        import fcntl
        import threading
        from unittest.mock import patch

        from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient
        from src.session_ops.direct_client_pkg import lifecycle_runtime

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            os.chmod(root, 0o700)
            db_path = root / "so_mcp.sqlite3"
            shm_path = Path(f"{db_path}-shm")
            lock_path = Path(f"{db_path}.lock")
            accounts_dir = root / "accounts"
            accounts_dir.mkdir(mode=0o700)
            runtime_dir = root / "runtime"
            runtime_dir.mkdir(mode=0o700)

            harvest_entered = threading.Event()
            release_harvest = threading.Event()
            harvest_exited = threading.Event()
            captured: list[tuple[ChatGPTDirectClient, sqlite3.Connection, object]] = []

            def _stuck_harvest_loop(_client_self):
                harvest_entered.set()
                release_harvest.wait(timeout=10.0)
                harvest_exited.set()

            def _failing_recover(client_self):
                self.assertTrue(
                    harvest_entered.wait(timeout=5.0),
                    "harvest thread did not start before _recover_queued_jobs",
                )
                captured.append(
                    (
                        client_self,
                        client_self._wal_anchor_conn,
                        client_self._wal_anchor_finalizer,
                    )
                )
                raise RuntimeError("injected_recover_timeout_failure")

            try:
                with (
                    patch.object(
                        lifecycle_runtime,
                        "_INIT_HARVEST_JOIN_TIMEOUT_SECONDS",
                        0.05,
                    ),
                    patch.object(
                        ChatGPTDirectClient, "_harvest_loop", _stuck_harvest_loop
                    ),
                    patch.object(
                        ChatGPTDirectClient, "_recover_queued_jobs", _failing_recover
                    ),
                    self.assertLogs(
                        lifecycle_runtime.logger, level="WARNING"
                    ) as log_cm,
                ):
                    with self.assertRaisesRegex(
                        RuntimeError, "injected_recover_timeout_failure"
                    ):
                        ChatGPTDirectClient(
                            db_path,
                            repository_root=REPO_ROOT,
                            accounts_dir=accounts_dir,
                            runtime_dir=runtime_dir,
                            execution_mode="worker",
                            enable_async_harvest=True,
                        )

                self.assertEqual(len(captured), 1)
                client, anchor_conn, anchor_finalizer = captured[0]
                self.assertTrue(
                    any(
                        "chatgpt_direct_client_init_harvest_stop_timed_out" in msg
                        for msg in log_cm.output
                    ),
                    f"Expected init harvest timeout warning, got {log_cm.output!r}",
                )
                self.assertTrue(client._closed)
                self.assertIsNotNone(client._harvest_thread)
                self.assertTrue(client._harvest_thread.is_alive())
                self.assertIs(client._wal_anchor_conn, anchor_conn)
                self.assertIsNone(client._wal_anchor_finalizer)
                self.assertFalse(anchor_finalizer.alive)
                self.assertEqual(anchor_conn.execute("SELECT 1").fetchone()[0], 1)
                self.assertFalse(anchor_conn.in_transaction)
                self.assertTrue(shm_path.exists())
                self.assertTrue(client._process_lock_files)

                # Process lock must still be held so no second worker can start concurrently.
                fd = os.open(lock_path, os.O_RDWR)
                try:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    os.close(fd)
            finally:
                release_harvest.set()
                if captured:
                    client = captured[0][0]
                    if client._harvest_thread is not None:
                        client._harvest_thread.join(timeout=5.0)
                    client._close_wal_anchor()
                    client._release_process_lock()

            self.assertTrue(harvest_exited.is_set())
            self.assertFalse(captured[0][0]._harvest_thread.is_alive())
            self.assertIsNone(captured[0][0]._wal_anchor_conn)
            self.assertFalse(shm_path.exists())

    def test_multiprocess_wal_anchor_concurrent_rw_and_ro_zero_cantopen_zero_sigbus(
        self,
    ):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            os.chmod(root, 0o700)
            db_path = root / "so_mcp.sqlite3"
            accounts_dir = root / "accounts"
            accounts_dir.mkdir(mode=0o700)
            worker_runtime = root / "worker_runtime"
            worker_runtime.mkdir(mode=0o700)
            gateway_runtime = root / "gateway_runtime"
            gateway_runtime.mkdir(mode=0o700)

            duration_s = "2.5"
            ready_flag = root / "worker.ready"
            stop_flag = root / "worker.stop"
            worker_proc = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    _BEGIN_IMMEDIATE_WORKER_STRESS_SCRIPT,
                    str(REPO_ROOT),
                    str(db_path),
                    str(accounts_dir),
                    str(worker_runtime),
                    str(ready_flag),
                    str(stop_flag),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            ready_deadline = time.monotonic() + 15.0
            while not ready_flag.exists() and time.monotonic() < ready_deadline:
                if worker_proc.poll() is not None:
                    break
                time.sleep(0.02)
            self.assertTrue(
                ready_flag.exists(),
                "Worker did not write initial heartbeat before startup deadline",
            )
            gateway_proc = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    _GATEWAY_STRESS_SCRIPT,
                    str(REPO_ROOT),
                    str(db_path),
                    str(accounts_dir),
                    str(gateway_runtime),
                    duration_s,
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            ext_ro_proc = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    _EXTERNAL_RO_STRESS_SCRIPT,
                    str(db_path),
                    duration_s,
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )

            try:
                g_out, g_err = gateway_proc.communicate(timeout=30)
                r_out, r_err = ext_ro_proc.communicate(timeout=30)
            finally:
                stop_flag.write_text("stop", encoding="utf-8")
            w_out, w_err = worker_proc.communicate(timeout=30)

            sigbus_rc = -getattr(signal, "SIGBUS", 7)
            for label, proc, out, err in (
                ("worker", worker_proc, w_out, w_err),
                ("gateway", gateway_proc, g_out, g_err),
                ("external_ro", ext_ro_proc, r_out, r_err),
            ):
                self.assertNotEqual(
                    proc.returncode,
                    sigbus_rc,
                    f"{label} crashed with SIGBUS! stderr={err!r}",
                )
                self.assertEqual(
                    proc.returncode,
                    0,
                    f"{label} failed rc={proc.returncode} out={out!r} err={err!r}",
                )

            w_data = json.loads(w_out.strip().splitlines()[-1])
            g_data = json.loads(g_out.strip().splitlines()[-1])
            r_data = json.loads(r_out.strip().splitlines()[-1])
            self.assertEqual(w_data["errors"], [])
            self.assertEqual(g_data["errors"], [])
            self.assertEqual(r_data["errors"], [])
            self.assertGreaterEqual(w_data["counts"]["cleanup"], 10)
            self.assertGreaterEqual(g_data["counts"]["rw_reads"], 20)
            self.assertGreaterEqual(g_data["counts"]["heartbeats"], 30)
            self.assertGreaterEqual(r_data["ro_reads"], 50)


if __name__ == "__main__":
    unittest.main()
