"""Concurrency and migration-race regression tests for ensure_schema."""

import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

from src.session_ops.reconciliation import ensure_schema


class _FetchAllResult:
    """Minimal cursor-compatible result for intercepted PRAGMA statements."""

    def __init__(self, rows):
        self._rows = list(rows)

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def __iter__(self):
        return iter(self._rows)


class _AlterFaultConnection:
    """Delegate to a real connection while injecting one ALTER/PRAGMA fault."""

    def __init__(self, connection, alter_error):
        self._connection = connection
        self._alter_error = alter_error
        self._hide_column_once = True

    def execute(self, sql, parameters=()):
        normalized = " ".join(sql.split()).lower()

        if (
            self._hide_column_once
            and normalized.startswith("pragma table_info")
        ):
            self._hide_column_once = False
            rows = self._connection.execute(sql, parameters).fetchall()
            rows = [
                row for row in rows
                if row["name"] != "scan_state_json"
            ]
            return _FetchAllResult(rows)

        if (
            normalized.startswith("alter table")
            and "add column" in normalized
            and "scan_state_json" in normalized
        ):
            raise self._alter_error

        return self._connection.execute(sql, parameters)

    def __getattr__(self, name):
        return getattr(self._connection, name)


class ReconciliationSchemaConcurrencyTests(unittest.TestCase):

    def test_two_connections_concurrently_ensure_schema(self):
        """Two independent connections can safely initialize the schema."""
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "reconciliation.sqlite3"
            barrier = threading.Barrier(2)
            errors = []
            completed = []

            def initialize_schema():
                connection = None
                try:
                    connection = sqlite3.connect(
                        db_path,
                        timeout=10,
                        isolation_level=None,
                    )
                    connection.row_factory = sqlite3.Row
                    barrier.wait(timeout=5)
                    ensure_schema(connection)
                    completed.append(True)
                except Exception as exc:
                    errors.append(exc)
                finally:
                    if connection is not None:
                        connection.close()

            threads = [
                threading.Thread(target=initialize_schema),
                threading.Thread(target=initialize_schema),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=15)

            self.assertTrue(
                all(not thread.is_alive() for thread in threads),
                "schema initialization threads did not finish",
            )
            self.assertEqual(errors, [])
            self.assertEqual(len(completed), 2)

            check = sqlite3.connect(db_path)
            try:
                columns = {
                    row[1]
                    for row in check.execute(
                        "PRAGMA table_info(chatgpt_job_reconciliations)"
                    ).fetchall()
                }
                self.assertIn("scan_state_json", columns)
            finally:
                check.close()

    def test_ensure_schema_duplicate_column_is_idempotent(self):
        """A duplicate-column race is accepted only after verifying the column."""
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "reconciliation.sqlite3"
            connection = sqlite3.connect(
                db_path,
                timeout=10,
                isolation_level=None,
            )
            connection.row_factory = sqlite3.Row
            try:
                ensure_schema(connection)

                wrapped = _AlterFaultConnection(
                    connection,
                    sqlite3.OperationalError(
                        "duplicate column name: scan_state_json"
                    ),
                )
                ensure_schema(wrapped)

                self.assertFalse(connection.in_transaction)
                columns = {
                    row["name"]
                    for row in connection.execute(
                        "PRAGMA table_info(chatgpt_job_reconciliations)"
                    ).fetchall()
                }
                self.assertIn("scan_state_json", columns)
            finally:
                connection.close()

    def test_ensure_schema_propagates_non_duplicate_alter_error(self):
        """Non-duplicate migration failures propagate and roll back."""
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "reconciliation.sqlite3"
            connection = sqlite3.connect(
                db_path,
                timeout=10,
                isolation_level=None,
            )
            connection.row_factory = sqlite3.Row
            try:
                ensure_schema(connection)

                wrapped = _AlterFaultConnection(
                    connection,
                    sqlite3.OperationalError("disk I/O error"),
                )
                with self.assertRaisesRegex(
                    sqlite3.OperationalError,
                    "disk I/O error",
                ):
                    ensure_schema(wrapped)

                self.assertFalse(connection.in_transaction)
            finally:
                connection.close()


if __name__ == "__main__":
    unittest.main()
