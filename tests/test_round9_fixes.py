from __future__ import annotations

import json
import unittest
import uuid
from unittest.mock import patch

from src.session_ops import memory_adapter_client
from src.session_ops.capability import CapabilityAuthoritySnapshot
from src.session_ops.memory_adapter_client import (
    MemoryAdapterClient,
    MemoryAdapterError,
)


KEY = bytes(range(32))
WORK_ITEM_ID = f"wi_{uuid.UUID('12345678-1234-4234-8234-123456789abc')}"
SESSION_ID = "session-round9-authorized"
FOREIGN_SESSION_ID = "session-round9-foreign"


class TestRound9EffectiveSessionScope(unittest.TestCase):
    def setUp(self) -> None:
        self.snapshot = CapabilityAuthoritySnapshot(
            principal_id="realm:worker",
            tenant_id="tenant-a",
            work_item_id=WORK_ITEM_ID,
            session_id=SESSION_ID,
            scope="read",
            session_link_active=True,
            pre_link_session_create=False,
        )
        self.client = MemoryAdapterClient(
            ["fake-adapter"],
            contract_version="0.2",
            capability_key=KEY,
        )
        self.requests: list[dict] = []

    @staticmethod
    def make_entry(
        *,
        work_item_id: str = WORK_ITEM_ID,
        session_id: str = SESSION_ID,
    ) -> dict:
        return {
            "memory_id": "mem-round9",
            "work_item_id": work_item_id,
            "session_id": session_id,
            "content": "round9 regression test memory",
            "provenance": {"source_type": "execution_result"},
            "created_at": "2026-12-04T00:00:00Z",
            "score": 0.95,
        }

    def fake_run(self, entry: dict):
        def run(command, request_bytes, *args, **kwargs):
            request = json.loads(
                bytes(request_bytes).decode("utf-8")
            )
            self.requests.append(request)

            response = {
                "contract_version": request["contract_version"],
                "request_id": request["request_id"],
                "ok": True,
                "result": {"entries": [entry]},
            }

            return (
                0,
                bytearray(
                    (json.dumps(response) + "\n").encode("utf-8")
                ),
                bytearray(),
                False,
                False,
                False,
            )

        return run

    def retrieve(
        self,
        *,
        cross_session: bool = False,
    ):
        return self.client.retrieve(
            work_item_id=WORK_ITEM_ID,
            query="round9 regression query",
            session_id=None,
            capability_snapshot=self.snapshot,
            cross_session=cross_session,
        )

    def assert_wire_session(self) -> None:
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(
            self.requests[0]["operation"],
            "retrieve",
        )
        self.assertEqual(
            self.requests[0]["payload"]["session_id"],
            SESSION_ID,
        )

    def test_rejects_foreign_session_using_effective_session_scope(
        self,
    ) -> None:
        entry = self.make_entry(
            session_id=FOREIGN_SESSION_ID,
        )

        with patch.object(
            memory_adapter_client,
            "_run_bounded_process",
            side_effect=self.fake_run(entry),
        ):
            with self.assertRaises(MemoryAdapterError) as context:
                self.retrieve(cross_session=False)

        self.assertEqual(
            context.exception.code,
            "SCOPE_VIOLATION",
        )
        self.assert_wire_session()

    def test_accepts_entry_matching_effective_session_scope(self) -> None:
        entry = self.make_entry(
            session_id=SESSION_ID,
        )

        with patch.object(
            memory_adapter_client,
            "_run_bounded_process",
            side_effect=self.fake_run(entry),
        ):
            result = self.retrieve(cross_session=False)

        self.assertEqual(len(result.entries), 1)
        self.assertEqual(
            result.entries[0].memory_id,
            "mem-round9",
        )
        self.assertEqual(
            result.entries[0].session_id,
            SESSION_ID,
        )
        self.assertEqual(
            result.entries[0].work_item_id,
            WORK_ITEM_ID,
        )
        self.assert_wire_session()

    def test_cross_session_allows_foreign_session_but_rejects_wrong_work_item(
        self,
    ) -> None:
        foreign_session_entry = self.make_entry(
            session_id=FOREIGN_SESSION_ID,
        )

        with patch.object(
            memory_adapter_client,
            "_run_bounded_process",
            side_effect=self.fake_run(foreign_session_entry),
        ):
            result = self.retrieve(cross_session=True)

        self.assertEqual(len(result.entries), 1)
        self.assertEqual(
            result.entries[0].session_id,
            FOREIGN_SESSION_ID,
        )
        self.assertEqual(
            result.entries[0].work_item_id,
            WORK_ITEM_ID,
        )
        self.assert_wire_session()

        wrong_work_item_entry = self.make_entry(
            work_item_id=(
                f"wi_{uuid.UUID('87654321-4321-4321-8321-123456789abc')}"
            ),
            session_id=FOREIGN_SESSION_ID,
        )

        self.requests.clear()

        with patch.object(
            memory_adapter_client,
            "_run_bounded_process",
            side_effect=self.fake_run(wrong_work_item_entry),
        ):
            with self.assertRaises(MemoryAdapterError) as context:
                self.retrieve(cross_session=True)

        self.assertEqual(
            context.exception.code,
            "SCOPE_VIOLATION",
        )
        self.assert_wire_session()


if __name__ == "__main__":
    unittest.main()
