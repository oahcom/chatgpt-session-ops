"""Behavioral regression tests for Round 8 scope-violation guard."""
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
WORK_ITEM_ID = "wi_" + str(uuid.uuid4())
REQUEST_SESSION_ID = "session-B"
ENTRY_SESSION_ID = "session-A"


class Round8FixTests(unittest.TestCase):
    def _snapshot(self):
        return CapabilityAuthoritySnapshot(
            principal_id="realm:worker",
            tenant_id="tenant-a",
            work_item_id=WORK_ITEM_ID,
            session_id=REQUEST_SESSION_ID,
            scope="read",
            session_link_active=True,
            pre_link_session_create=False,
        )

    def _entry(self, *, work_item_id=WORK_ITEM_ID):
        return {
            "memory_id": "mem-round8",
            "work_item_id": work_item_id,
            "session_id": ENTRY_SESSION_ID,
            "content": "cross-session memory",
            "provenance": {"source_type": "execution_result"},
            "created_at": "2026-12-04T00:00:00Z",
            "score": 0.99,
        }

    def _retrieve(
        self,
        *,
        capability_enabled,
        cross_session,
        entry=None,
    ):
        client = MemoryAdapterClient(
            ["fake-adapter"],
            contract_version="0.2",
            capability_key=KEY if capability_enabled else None,
        )
        requests = []
        entry = self._entry() if entry is None else entry

        def fake_run(command, request_bytes, *args, **kwargs):
            request = json.loads(bytes(request_bytes).decode("utf-8"))
            requests.append(request)

            response = {
                "contract_version": request["contract_version"],
                "request_id": request["request_id"],
                "ok": True,
                "result": {"entries": [entry]},
            }
            return (
                0,
                bytearray((json.dumps(response) + "\n").encode("utf-8")),
                bytearray(),
                False,
                False,
                False,
            )

        kwargs = {
            "work_item_id": WORK_ITEM_ID,
            "session_id": REQUEST_SESSION_ID,
            "query": "cross-session memory",
            "cross_session": cross_session,
        }

        if capability_enabled:
            kwargs["capability_snapshot"] = self._snapshot()

        with patch.object(
            memory_adapter_client,
            "_run_bounded_process",
            side_effect=fake_run,
        ):
            result = client.retrieve(**kwargs)

        return result, requests

    def test_capability_enabled_without_cross_session_rejects_foreign_session(self):
        client = MemoryAdapterClient(
            ["fake-adapter"],
            contract_version="0.2",
            capability_key=KEY,
        )

        entry = self._entry()
        requests = []

        def fake_run(command, request_bytes, *args, **kwargs):
            request = json.loads(bytes(request_bytes).decode("utf-8"))
            requests.append(request)
            response = {
                "contract_version": request["contract_version"],
                "request_id": request["request_id"],
                "ok": True,
                "result": {"entries": [entry]},
            }
            return (
                0,
                bytearray((json.dumps(response) + "\n").encode("utf-8")),
                bytearray(),
                False,
                False,
                False,
            )

        with patch.object(
            memory_adapter_client,
            "_run_bounded_process",
            side_effect=fake_run,
        ):
            with self.assertRaises(MemoryAdapterError) as caught:
                client.retrieve(
                    work_item_id=WORK_ITEM_ID,
                    session_id=REQUEST_SESSION_ID,
                    query="cross-session memory",
                    capability_snapshot=self._snapshot(),
                    cross_session=False,
                )

        self.assertEqual(caught.exception.code, "SCOPE_VIOLATION")
        self.assertNotIn(
            "cross_session",
            requests[0]["payload"],
        )

    def test_capability_enabled_with_cross_session_allows_foreign_session(self):
        result, requests = self._retrieve(
            capability_enabled=True,
            cross_session=True,
        )

        self.assertEqual(len(result.entries), 1)
        self.assertEqual(result.entries[0].session_id, ENTRY_SESSION_ID)
        self.assertIs(
            requests[0]["payload"]["cross_session"],
            True,
        )

    def test_cross_session_still_rejects_wrong_work_item(self):
        wrong_work_item_id = "wi_" + str(uuid.uuid4())

        with self.assertRaises(MemoryAdapterError) as caught:
            self._retrieve(
                capability_enabled=True,
                cross_session=True,
                entry=self._entry(
                    work_item_id=wrong_work_item_id,
                ),
            )

        self.assertEqual(caught.exception.code, "SCOPE_VIOLATION")

    def test_capability_disabled_with_cross_session_sends_wire_flag_and_allows_foreign_session(self):
        result, requests = self._retrieve(
            capability_enabled=False,
            cross_session=True,
        )

        self.assertEqual(len(result.entries), 1)
        self.assertEqual(result.entries[0].session_id, ENTRY_SESSION_ID)
        self.assertIs(
            requests[0]["payload"]["cross_session"],
            True,
        )
        self.assertNotIn("capability", requests[0])

    def test_capability_disabled_without_cross_session_rejects_foreign_session(self):
        with self.assertRaises(MemoryAdapterError) as caught:
            self._retrieve(
                capability_enabled=False,
                cross_session=False,
            )

        self.assertEqual(caught.exception.code, "SCOPE_VIOLATION")


if __name__ == "__main__":
    unittest.main()
