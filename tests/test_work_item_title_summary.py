"""WorkItem descriptive title and summary coverage."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
import uuid
from pathlib import Path

from src.session_ops.authority import (
    AuthorityError,
    Principal,
    PrincipalRecord,
    SecureWorkItemStore,
    StaticPrincipalDirectory,
)
from src.session_ops.work_items import InvalidTransition, WorkItemStore


class WorkItemTitleSummaryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "work-items.sqlite3"
        self.principal = Principal("tenant-1", "owner-1")
        self.store = SecureWorkItemStore(
            self.db,
            principal_directory=StaticPrincipalDirectory(
                [PrincipalRecord("owner-1", "tenant-1")]
            ),
        )
        self.store.initialize()

    def create(self, **kwargs):
        return self.store.create_work_item(
            self.principal,
            idempotency_key=str(uuid.uuid4()),
            **kwargs,
        )

    def update(self, item, **kwargs):
        return self.store.set_status(
            self.principal,
            item.work_item_id,
            idempotency_key=str(uuid.uuid4()),
            **kwargs,
        )

    def test_create_with_and_without_metadata(self):
        item = self.create(title="  Build index  ", summary="  Search improvements ")
        self.assertEqual(item.title, "Build index")
        self.assertEqual(item.summary, "Search improvements")
        legacy = self.create()
        self.assertIsNone(legacy.title)
        self.assertIsNone(legacy.summary)
        self.assertEqual(
            self.store.get_work_item(self.principal, legacy.work_item_id),
            legacy,
        )

    def test_metadata_validation(self):
        for field, value in (
            ("title", "   "),
            ("title", "x" * 121),
            ("summary", "   "),
            ("summary", "x" * 501),
            ("title", 1),
            ("summary", []),
        ):
            with self.subTest(field=field, value=repr(value)):
                with self.assertRaises((TypeError, ValueError)):
                    self.create(**{field: value})

    def test_get_and_list_return_metadata(self):
        item = self.create(title="A title", summary="A summary")
        fetched = self.store.get_work_item(self.principal, item.work_item_id)
        self.assertEqual((fetched.title, fetched.summary), ("A title", "A summary"))
        listed = self.store.list_work_items(self.principal, page_size=20)
        self.assertIn(item, list(listed))

    def test_update_metadata_without_status_change(self):
        item = self.create(title="Before", summary="Old")
        updated = self.update(item, title=" After ", summary=" New ")
        self.assertEqual(updated.status, item.status)
        self.assertEqual((updated.title, updated.summary), ("After", "New"))
        self.assertNotEqual(updated.updated_at, item.updated_at)

    def test_update_metadata_with_status_change(self):
        item = self.create(title="Before")
        updated = self.update(item, status="paused", title="Paused work")
        self.assertEqual(updated.status, "paused")
        self.assertEqual(updated.title, "Paused work")

    def test_update_optimistic_concurrency_conflict(self):
        item = self.create(title="Before")
        self.update(item, title="First update")
        with self.assertRaises(AuthorityError):
            self.store.set_status(
                self.principal,
                item.work_item_id,
                title="Stale update",
                expected_updated_at=item.updated_at,
                idempotency_key=str(uuid.uuid4()),
            )

    def test_terminal_work_item_rejects_metadata_update(self):
        item = self.create(title="Before")
        self.store.finish_work_item(
            self.principal,
            item.work_item_id,
            "completed",
            idempotency_key=str(uuid.uuid4()),
        )
        with self.assertRaises(InvalidTransition):
            self.store.set_status(
                self.principal,
                item.work_item_id,
                title="Too late",
                idempotency_key=str(uuid.uuid4()),
            )

    def test_legacy_database_migration_adds_nullable_columns(self):
        legacy_db = Path(self.tmp.name) / "legacy.sqlite3"
        conn = sqlite3.connect(legacy_db)
        try:
            conn.execute(
                """
                CREATE TABLE work_items (
                    work_item_id TEXT PRIMARY KEY NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "INSERT INTO work_items VALUES (?, ?, ?, ?)",
                ("wi_00000000-0000-4000-8000-000000000000",
                 "active", "created", "updated"),
            )
            conn.commit()
        finally:
            conn.close()

        WorkItemStore(legacy_db).initialize()
        conn = sqlite3.connect(legacy_db)
        try:
            columns = {
                row[1] for row in conn.execute("PRAGMA table_info(work_items)")
            }
            self.assertIn("title", columns)
            self.assertIn("summary", columns)
            row = conn.execute(
                "SELECT title, summary FROM work_items"
            ).fetchone()
            self.assertEqual(row, (None, None))
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
