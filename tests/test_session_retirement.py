"""Regression tests for immutable session retirement and rotation."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
import uuid
from pathlib import Path

from src.session_ops.authority import (
    AuthorityError,
    Principal,
    SecureWorkItemStore,
    SessionRetired,
)
from src.session_ops.session_retirement import SessionRetirementService


class SessionRetirementTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory(prefix="so-session-retirement-")
        self.db_path = Path(self.tempdir.name) / "work-items.sqlite3"
        self.store = SecureWorkItemStore(self.db_path)
        self.store.initialize()
        self.principal = Principal(tenant_id="tenant-a", principal_id="owner-a")
        self.service = SessionRetirementService(self.store)

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def _new_session_id(self) -> str:
        return str(uuid.uuid4())

    def _new_link(self, work_item_id: str, session_id: str | None = None):
        session_id = session_id or self._new_session_id()
        attempt_id = "att_" + str(uuid.uuid4())
        self.store._record_trusted_landing(
            session_id,
            match="confirmed",
            evidence_complete=True,
            work_item_id=work_item_id,
            attempt_id=attempt_id,
        )
        return self.store.link_session(
            self.principal,
            session_id,
            work_item_id,
            attempt_id,
        )

    def _retire(self, source_link, successor_link, idempotency_key=None):
        return self.service.retire_session(
            self.principal,
            source_link.session_id,
            expected_link_id=source_link.link_id,
            successor_session_id=successor_link.session_id,
            state_pack_id="state-pack-test",
            rotation_id=str(uuid.uuid4()),
            idempotency_key=idempotency_key,
        )

    def test_retired_session_rejected_by_link_api_and_database_trigger(self) -> None:
        item = self.store.create_work_item(self.principal)
        source = self._new_link(item.work_item_id)
        successor = self._new_link(item.work_item_id)

        self._retire(source, successor)

        attempt_id = "att_" + str(uuid.uuid4())
        self.store._record_trusted_landing(
            source.session_id,
            match="confirmed",
            evidence_complete=True,
            work_item_id=item.work_item_id,
            attempt_id=attempt_id,
        )
        with self.assertRaises(SessionRetired):
            self.store.link_session(
                self.principal,
                source.session_id,
                item.work_item_id,
                attempt_id,
            )

        conn = self.store._connect()
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    """
                    INSERT INTO session_links (
                        link_id, session_id, work_item_id, linked_at, unlinked_at
                    )
                    VALUES (?, ?, ?, ?, NULL)
                    """,
                    (
                        "sl_" + str(uuid.uuid4()),
                        source.session_id,
                        item.work_item_id,
                        "2026-01-01T00:00:00.000000Z",
                    ),
                )
        finally:
            conn.close()

    def test_retirement_row_cannot_be_updated_or_deleted(self) -> None:
        item = self.store.create_work_item(self.principal)
        source = self._new_link(item.work_item_id)
        successor = self._new_link(item.work_item_id)
        self._retire(source, successor)

        conn = self.store._connect()
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    """
                    UPDATE session_retirements
                    SET reason = 'manual'
                    WHERE session_id = ?
                    """,
                    (source.session_id,),
                )
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "DELETE FROM session_retirements WHERE session_id = ?",
                    (source.session_id,),
                )
        finally:
            conn.close()

    def test_deliverability_reports_active_retired_and_unknown(self) -> None:
        item = self.store.create_work_item(self.principal)
        active = self._new_link(item.work_item_id)
        successor = self._new_link(item.work_item_id)

        active_result = self.service.assert_session_deliverable(
            self.principal,
            active.session_id,
        )
        self.assertEqual(
            active_result,
            {
                "allowed": True,
                "session_id": active.session_id,
                "status": "active",
                "work_item_id": item.work_item_id,
                "error": None,
            },
        )

        self._retire(active, successor)
        retired_result = self.service.assert_session_deliverable(
            self.principal,
            active.session_id,
        )
        self.assertEqual(retired_result["allowed"], False)
        self.assertEqual(retired_result["status"], "retired")
        self.assertEqual(retired_result["error"], "SESSION_RETIRED")

        unknown_id = self._new_session_id()
        unknown_result = self.service.assert_session_deliverable(
            self.principal,
            unknown_id,
        )
        self.assertEqual(unknown_result["allowed"], False)
        self.assertEqual(unknown_result["status"], "unknown")
        self.assertEqual(
            unknown_result["error"],
            "SESSION_OWNERSHIP_UNKNOWN",
        )
        self.assertIsNone(unknown_result["work_item_id"])

    def test_successor_mismatch_rolls_back_retirement_and_unlink(self) -> None:
        first_item = self.store.create_work_item(self.principal)
        second_item = self.store.create_work_item(self.principal)
        source = self._new_link(first_item.work_item_id)
        wrong_successor = self._new_link(second_item.work_item_id)

        with self.assertRaises(AuthorityError):
            self.service.retire_session(
                self.principal,
                source.session_id,
                expected_link_id=source.link_id,
                successor_session_id=wrong_successor.session_id,
                state_pack_id="state-pack-test",
                rotation_id=str(uuid.uuid4()),
            )

        self.assertEqual(
            self.store.get_active_link(self.principal, source.session_id).link_id,
            source.link_id,
        )
        conn = self.store._connect()
        try:
            retirement = conn.execute(
                "SELECT 1 FROM session_retirements WHERE session_id = ?",
                (source.session_id,),
            ).fetchone()
            source_row = conn.execute(
                """
                SELECT unlinked_at
                FROM session_links
                WHERE session_id = ? AND link_id = ?
                """,
                (source.session_id, source.link_id),
            ).fetchone()
        finally:
            conn.close()

        self.assertIsNone(retirement)
        self.assertIsNone(source_row["unlinked_at"])

    def test_same_idempotency_key_replays_without_second_retirement(self) -> None:
        item = self.store.create_work_item(self.principal)
        source = self._new_link(item.work_item_id)
        successor = self._new_link(item.work_item_id)
        key = str(uuid.uuid4())
        rotation_id = str(uuid.uuid4())

        first = self.service.retire_session(
            self.principal,
            source.session_id,
            expected_link_id=source.link_id,
            successor_session_id=successor.session_id,
            state_pack_id="state-pack-test",
            rotation_id=rotation_id,
            idempotency_key=key,
        )
        second = self.service.retire_session(
            self.principal,
            source.session_id,
            expected_link_id=source.link_id,
            successor_session_id=successor.session_id,
            state_pack_id="state-pack-test",
            rotation_id=rotation_id,
            idempotency_key=key,
        )

        self.assertEqual(first, second)
        conn = self.store._connect()
        try:
            count = conn.execute(
                "SELECT COUNT(*) FROM session_retirements WHERE session_id = ?",
                (source.session_id,),
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 1)

        with self.assertRaises(SessionRetired):
            self.service.retire_session(
                self.principal,
                source.session_id,
                expected_link_id=source.link_id,
                successor_session_id=successor.session_id,
                state_pack_id="state-pack-test",
                rotation_id=str(uuid.uuid4()),
            )

    def test_get_active_link_returns_none_for_retired_source(self) -> None:
        item = self.store.create_work_item(self.principal)
        source = self._new_link(item.work_item_id)
        successor = self._new_link(item.work_item_id)

        self.assertIsNotNone(
            self.store.get_active_link(self.principal, source.session_id)
        )
        self._retire(source, successor)
        self.assertIsNone(
            self.store.get_active_link(self.principal, source.session_id)
        )


if __name__ == "__main__":
    unittest.main()
