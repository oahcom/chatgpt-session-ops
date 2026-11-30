"""Regression tests for the session rotation coordinator."""

from __future__ import annotations

import sqlite3
import tempfile
import threading
import unittest
import uuid
from pathlib import Path
from typing import Any, Dict

from src.session_ops.authority import (
    AuthorityError,
    Principal,
    SecureWorkItemStore,
)
from src.session_ops.session_retirement import (
    RotationInProgress,
    SessionRetirementService,
)
from src.session_ops.session_rotation import SessionRotationCoordinator


class SessionRotationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory(prefix="so-session-rotation-")
        self.db_path = Path(self.tempdir.name) / "work-items.sqlite3"
        self.store = SecureWorkItemStore(self.db_path)
        self.store.initialize()
        self.principal = Principal(
            tenant_id="tenant-a",
            principal_id="owner-a",
        )
        self.retirement = SessionRetirementService(self.store)
        self.coordinator = SessionRotationCoordinator(
            self.store,
            send_new=self._fake_send_new,
        )
        self.send_count = 0

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    @staticmethod
    def _session_id() -> str:
        return str(uuid.uuid4())

    def _new_link(self, work_item_id: str):
        session_id = self._session_id()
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

    def _fake_send_new(
        self,
        account: str,
        work_item_id: str,
        prompt_path: str,
    ) -> Dict[str, Any]:
        self.send_count += 1
        successor = self._new_link(work_item_id)
        return {
            "result": "ok",
            "status": 200,
            "work_item_id": work_item_id,
            "link": {
                "link_id": successor.link_id,
                "session_id": successor.session_id,
            },
        }

    def _rotate(
        self,
        work_item_id: str,
        source_session_id: str,
        *,
        prompt: str = "handoff",
        idempotency_key: str | None = None,
    ) -> Dict[str, Any]:
        handoff_path = Path(self.tempdir.name) / "handoff.txt"
        return self.coordinator.rotate(
            self.principal,
            work_item_id=work_item_id,
            source_session_id=source_session_id,
            state_pack_id="state-pack-test",
            state_pack_hash="a" * 64,
            handoff_prompt=prompt,
            handoff_file=str(handoff_path),
            account="acct1",
            idempotency_key=idempotency_key or str(uuid.uuid4()),
        )

    def _rotation_row(self, source_session_id: str):
        conn = self.store._connect()
        try:
            return conn.execute(
                """
                SELECT *
                FROM session_rotation_runs
                WHERE source_session_id = ?
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (source_session_id,),
            ).fetchone()
        finally:
            conn.close()

    def test_successful_rotation_retires_source_and_records_audit(self) -> None:
        item = self.store.create_work_item(self.principal)
        source = self._new_link(item.work_item_id)

        result = self._rotate(
            item.work_item_id,
            source.session_id,
        )

        self.assertEqual(result["status"], "COMPLETED")
        self.assertIsNotNone(result["successor_session_id"])
        self.assertIsNotNone(result["link_id"])
        self.assertIsNone(
            self.store.get_active_link(self.principal, source.session_id)
        )

        conn = self.store._connect()
        try:
            retirement = conn.execute(
                """
                SELECT successor_session_id, rotation_id
                FROM session_retirements
                WHERE session_id = ?
                """,
                (source.session_id,),
            ).fetchone()
            source_link = conn.execute(
                """
                SELECT unlinked_at
                FROM session_links
                WHERE session_id = ?
                """,
                (source.session_id,),
            ).fetchone()
            audit = conn.execute(
                """
                SELECT COUNT(*)
                FROM authority_audit_events
                WHERE action = 'session.rotate_retire'
                  AND session_id = ?
                """,
                (source.session_id,),
            ).fetchone()[0]
        finally:
            conn.close()

        self.assertIsNotNone(retirement)
        self.assertEqual(
            retirement["successor_session_id"],
            result["successor_session_id"],
        )
        self.assertEqual(
            retirement["rotation_id"],
            result["rotation_id"],
        )
        self.assertIsNotNone(source_link["unlinked_at"])
        self.assertEqual(audit, 1)

    def test_oversized_handoff_is_rejected_before_creating_a_run(self) -> None:
        item = self.store.create_work_item(self.principal)
        source = self._new_link(item.work_item_id)

        with self.assertRaises(AuthorityError) as raised:
            self._rotate(
                item.work_item_id,
                source.session_id,
                prompt="x" * 2049,
            )

        self.assertEqual(
            raised.exception.error_code,
            "ROTATION_HANDOFF_TOO_LARGE",
        )
        self.assertEqual(self.send_count, 0)
        self.assertIsNotNone(
            self.store.get_active_link(self.principal, source.session_id)
        )

        conn = self.store._connect()
        try:
            count = conn.execute(
                """
                SELECT COUNT(*)
                FROM session_rotation_runs
                WHERE source_session_id = ?
                """,
                (source.session_id,),
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 0)

    def test_send_failure_marks_run_failed_and_preserves_source(self) -> None:
        item = self.store.create_work_item(self.principal)
        source = self._new_link(item.work_item_id)

        def failed_send(
            account: str,
            work_item_id: str,
            prompt_path: str,
        ) -> Dict[str, Any]:
            self.send_count += 1
            return {
                "result": "error",
                "status": 1,
                "work_item_id": work_item_id,
                "link": None,
                "link_error": "send failed",
            }

        coordinator = SessionRotationCoordinator(
            self.store,
            send_new=failed_send,
        )
        handoff_path = Path(self.tempdir.name) / "failed-handoff.txt"

        with self.assertRaises(AuthorityError):
            coordinator.rotate(
                self.principal,
                work_item_id=item.work_item_id,
                source_session_id=source.session_id,
                state_pack_id="state-pack-test",
                state_pack_hash="a" * 64,
                handoff_prompt="handoff",
                handoff_file=str(handoff_path),
                account="acct1",
                idempotency_key=str(uuid.uuid4()),
            )

        row = self._rotation_row(source.session_id)
        self.assertIsNotNone(row)
        self.assertEqual(row["status"], "FAILED")
        self.assertEqual(self.send_count, 1)
        active = self.store.get_active_link(
            self.principal,
            source.session_id,
        )
        self.assertIsNotNone(active)
        self.assertEqual(active.link_id, source.link_id)

        conn = self.store._connect()
        try:
            retirement_count = conn.execute(
                """
                SELECT COUNT(*)
                FROM session_retirements
                WHERE session_id = ?
                """,
                (source.session_id,),
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(retirement_count, 0)

    def test_same_idempotency_key_replays_without_second_send(self) -> None:
        item = self.store.create_work_item(self.principal)
        source = self._new_link(item.work_item_id)
        key = str(uuid.uuid4())

        first = self._rotate(
            item.work_item_id,
            source.session_id,
            idempotency_key=key,
        )
        second = self._rotate(
            item.work_item_id,
            source.session_id,
            idempotency_key=key,
        )

        self.assertEqual(first, second)
        self.assertEqual(self.send_count, 1)

    def test_concurrent_rotation_for_same_work_item_is_rejected(self) -> None:
        item = self.store.create_work_item(self.principal)
        source = self._new_link(item.work_item_id)
        entered_send = threading.Event()
        release_send = threading.Event()
        first_errors = []

        def blocking_send(
            account: str,
            work_item_id: str,
            prompt_path: str,
        ) -> Dict[str, Any]:
            entered_send.set()
            if not release_send.wait(timeout=10):
                raise RuntimeError("test send timed out")
            return self._fake_send_new(account, work_item_id, prompt_path)

        coordinator = SessionRotationCoordinator(
            self.store,
            send_new=blocking_send,
        )

        def first_rotation() -> None:
            try:
                coordinator.rotate(
                    self.principal,
                    work_item_id=item.work_item_id,
                    source_session_id=source.session_id,
                    state_pack_id="state-pack-test",
                    state_pack_hash="a" * 64,
                    handoff_prompt="handoff",
                    handoff_file=str(
                        Path(self.tempdir.name) / "concurrent-handoff.txt"
                    ),
                    account="acct1",
                    idempotency_key=str(uuid.uuid4()),
                )
            except BaseException as exc:
                first_errors.append(exc)

        worker = threading.Thread(target=first_rotation)
        worker.start()
        self.assertTrue(entered_send.wait(timeout=10))

        with self.assertRaises(RotationInProgress):
            coordinator.rotate(
                self.principal,
                work_item_id=item.work_item_id,
                source_session_id=source.session_id,
                state_pack_id="state-pack-test",
                state_pack_hash="a" * 64,
                handoff_prompt="handoff",
                handoff_file=str(
                    Path(self.tempdir.name) / "second-handoff.txt"
                ),
                account="acct1",
                idempotency_key=str(uuid.uuid4()),
            )

        release_send.set()
        worker.join(timeout=10)
        self.assertFalse(worker.is_alive())
        self.assertEqual(first_errors, [])


if __name__ == "__main__":
    unittest.main()
