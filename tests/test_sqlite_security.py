from __future__ import annotations

import os
import sqlite3
import stat
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from src.session_ops.sqlite_security import (
    prepare_private_sqlite_path,
    secure_sqlite_artifacts,
)
from src.session_ops.work_items import WorkItemStore
from src.session_ops.mcp_events import MCPEventsStore
from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient


class PrivateSQLiteTests(unittest.TestCase):
    def _mode(self, path: Path) -> int:
        return stat.S_IMODE(path.lstat().st_mode)

    def test_fresh_wal_database_and_sidecars_are_private_under_umask_0022(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "nested" / "authority.sqlite3"
            previous_umask = os.umask(0o022)
            try:
                store = WorkItemStore(database)
                store.initialize()
                connection = store._connect()
                try:
                    connection.execute("CREATE TABLE IF NOT EXISTS permission_probe (id INTEGER)")
                    connection.execute("INSERT INTO permission_probe VALUES (1)")
                    connection.commit()
                    self.assertEqual(self._mode(database.parent), 0o700)
                    self.assertEqual(self._mode(database), 0o600)
                    for suffix in ("-wal", "-shm"):
                        sidecar = Path(str(database) + suffix)
                        self.assertTrue(sidecar.exists(), suffix)
                        self.assertEqual(self._mode(sidecar), 0o600, suffix)
                finally:
                    connection.close()
            finally:
                os.umask(previous_umask)

    def test_direct_client_wal_sidecars_are_private_under_umask_0022(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            os.chmod(root, 0o700)
            accounts = root / "accounts"
            accounts.mkdir(mode=0o700)
            database = root / "direct" / "jobs.sqlite3"
            previous_umask = os.umask(0o022)
            client = None
            try:
                client = ChatGPTDirectClient(
                    database,
                    repository_root=Path(__file__).resolve().parents[1],
                    accounts_dir=accounts,
                    runtime_dir=root / "runtime",
                )
                holder = client._connect()
                try:
                    # Keep a read transaction open while a second connection
                    # writes so SQLite retains WAL/SHM files for mode checks.
                    holder.execute("BEGIN")
                    holder.execute("SELECT count(*) FROM chatgpt_jobs").fetchone()
                    with client._connect() as connection:
                        connection.execute(
                            "CREATE TABLE IF NOT EXISTS permission_probe (id INTEGER)"
                        )
                        connection.execute("INSERT INTO permission_probe VALUES (1)")
                    self.assertEqual(self._mode(database.parent), 0o700)
                    self.assertEqual(self._mode(database), 0o600)
                    for suffix in ("-wal", "-shm"):
                        sidecar = Path(str(database) + suffix)
                        self.assertTrue(sidecar.exists(), suffix)
                        self.assertEqual(self._mode(sidecar), 0o600, suffix)
                finally:
                    holder.close()
            finally:
                if client is not None:
                    client.stop()
                os.umask(previous_umask)

    def test_events_wal_sidecars_are_private_after_commit_under_umask_0022(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "events" / "events.sqlite3"
            previous_umask = os.umask(0o022)
            try:
                store = MCPEventsStore(str(database), encryption_key=b"k" * 32)
                holder = store._connect()
                try:
                    holder.execute("BEGIN")
                    holder.execute("SELECT count(*) FROM event_key_metadata").fetchone()
                    with store._db() as connection:
                        connection.execute(
                            "CREATE TABLE IF NOT EXISTS permission_probe (id INTEGER)"
                        )
                        connection.execute("INSERT INTO permission_probe VALUES (1)")
                    self.assertEqual(self._mode(database.parent), 0o700)
                    self.assertEqual(self._mode(database), 0o600)
                    for suffix in ("-wal", "-shm"):
                        sidecar = Path(str(database) + suffix)
                        self.assertTrue(sidecar.exists(), suffix)
                        self.assertEqual(self._mode(sidecar), 0o600, suffix)
                finally:
                    holder.close()
            finally:
                os.umask(previous_umask)

    def test_existing_database_is_tightened_but_symlink_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            os.chmod(root, 0o700)
            database = root / "authority.sqlite3"
            database.write_bytes(b"not opened or interpreted by permission helper")
            os.chmod(database, 0o644)
            prepare_private_sqlite_path(database)
            self.assertEqual(self._mode(database), 0o600)

            target = root / "target.sqlite3"
            target.write_bytes(b"unchanged")
            link = root / "linked.sqlite3"
            link.symlink_to(target)
            with self.assertRaisesRegex(PermissionError, "must not contain symlinks"):
                prepare_private_sqlite_path(link)
            self.assertEqual(target.read_bytes(), b"unchanged")

    def test_store_entry_points_reject_database_symlinks_before_open(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            os.chmod(root, 0o700)
            target = root / "target.sqlite3"
            target.write_bytes(b"untouched")
            os.chmod(target, 0o600)
            alias = root / "alias.sqlite3"
            alias.symlink_to(target)

            with self.assertRaisesRegex(PermissionError, "must not contain symlinks"):
                WorkItemStore(alias).initialize()
            with self.assertRaisesRegex(PermissionError, "must not contain symlinks"):
                MCPEventsStore(str(alias), encryption_key=b"k" * 32)
            with self.assertRaisesRegex(PermissionError, "must not contain symlinks"):
                ChatGPTDirectClient(
                    alias,
                    repository_root=root,
                    accounts_dir=root / "accounts",
                    runtime_dir=root / "runtime",
                )
            self.assertEqual(target.read_bytes(), b"untouched")

    def test_symlinked_parent_directory_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            os.chmod(root, 0o700)
            real_parent = root / "private"
            real_parent.mkdir(mode=0o700)
            alias_parent = root / "alias"
            alias_parent.symlink_to(real_parent, target_is_directory=True)
            with self.assertRaisesRegex(PermissionError, "must not contain symlinks"):
                prepare_private_sqlite_path(alias_parent / "authority.sqlite3")
            self.assertFalse((real_parent / "authority.sqlite3").exists())

    def test_group_or_world_accessible_database_directory_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "shared"
            root.mkdir(mode=0o755)
            os.chmod(root, 0o755)
            with self.assertRaisesRegex(PermissionError, "mode 0700"):
                prepare_private_sqlite_path(root / "authority.sqlite3")
            self.assertFalse((root / "authority.sqlite3").exists())

    def test_sidecar_removed_during_permission_tightening_is_tolerated(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            os.chmod(root, 0o700)
            database = root / "authority.sqlite3"
            sidecar = Path(str(database) + "-shm")
            database.write_bytes(b"database")
            sidecar.write_bytes(b"transient sidecar")
            original_chmod = os.chmod

            def chmod_then_remove(path, mode, *, follow_symlinks=True):
                original_chmod(path, mode, follow_symlinks=follow_symlinks)
                if Path(path) == sidecar:
                    sidecar.unlink()

            with mock.patch("src.session_ops.sqlite_security.os.chmod", side_effect=chmod_then_remove):
                secure_sqlite_artifacts(database)

            self.assertEqual(self._mode(database), 0o600)
            self.assertFalse(sidecar.exists())

    def test_backup_artifact_is_tightened_without_reading_database_content(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            os.chmod(root, 0o700)
            backup = root / "authority.backup.sqlite3"
            previous_umask = os.umask(0o022)
            try:
                connection = sqlite3.connect(str(backup))
                connection.close()
                self.assertEqual(self._mode(backup), 0o644)
                secure_sqlite_artifacts(backup)
                self.assertEqual(self._mode(backup), 0o600)
            finally:
                os.umask(previous_umask)


if __name__ == "__main__":
    unittest.main()
