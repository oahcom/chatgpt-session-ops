"""Regression tests for capability snapshots used by memory harvest persistence."""

import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from src.session_ops.capability import CapabilityAuthoritySnapshot
from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient


class HarvestCapabilitySnapshotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "harvest.sqlite3"

        self.work_item_id = "wi-test-001"
        self.session_id = "session-test-001"
        self.job_id = "job-test-001"
        self.tenant_id = "tenant-test"
        self.principal_id = "principal-test"

        # Avoid starting workers, loading the CLI, or acquiring process locks.
        self.client = ChatGPTDirectClient.__new__(ChatGPTDirectClient)
        self.client.database_path = self.db_path
        self.client.memory_adapter_command = ["fake-ma"]
        self.client.memory_capability_key = b"test-capability-key"
        self.client.memory_capability_signer = None
        self.client.memory_capability_enabled = True
        self.client._db_lock = threading.RLock()

        with self.client._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE work_item_owners (
                    work_item_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    owner_principal_id TEXT NOT NULL
                );

                CREATE TABLE session_links (
                    link_id TEXT PRIMARY KEY,
                    work_item_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    linked_at TEXT NOT NULL,
                    unlinked_at TEXT
                );

                CREATE TABLE chatgpt_session_owners (
                    conversation_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    principal_id TEXT NOT NULL
                );

                CREATE TABLE chatgpt_jobs (
                    job_id TEXT PRIMARY KEY
                );

                CREATE TABLE chatgpt_memory_harvests (
                    job_id TEXT PRIMARY KEY,
                    work_item_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL UNIQUE,
                    payload_digest TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    memory_id TEXT,
                    request_id TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )

        self._insert_valid_ownership()

    def tearDown(self):
        self.tmp.cleanup()

    def _insert_valid_ownership(self):
        with self.client._connect() as conn:
            conn.execute(
                "INSERT INTO work_item_owners VALUES (?, ?, ?)",
                (self.work_item_id, self.tenant_id, self.principal_id),
            )
            conn.execute(
                "INSERT INTO session_links VALUES (?, ?, ?, ?, NULL)",
                (
                    "link-test-001",
                    self.work_item_id,
                    self.session_id,
                    "2026-12-03T00:00:00Z",
                ),
            )
            conn.execute(
                "INSERT INTO chatgpt_session_owners VALUES (?, ?, ?)",
                (self.session_id, self.tenant_id, self.principal_id),
            )

    def _make_fake_memory_client(self):
        fake = Mock()
        fake.capability_enabled = True
        fake.store.return_value = SimpleNamespace(memory_id="memory-test-001")
        return fake

    def _assert_valid_snapshot(self, snapshot):
        self.assertIsInstance(snapshot, CapabilityAuthoritySnapshot)
        self.assertEqual(snapshot.principal_id, self.principal_id)
        self.assertEqual(snapshot.tenant_id, self.tenant_id)
        self.assertEqual(snapshot.work_item_id, self.work_item_id)
        self.assertEqual(snapshot.session_id, self.session_id)
        self.assertEqual(snapshot.scope, "write")
        self.assertIs(snapshot.session_link_active, True)

    def _insert_unknown_harvest(self):
        payload = {
            "work_item_id": self.work_item_id,
            "session_id": self.session_id,
            "content": "Harvested assistant response",
            "provenance": {
                "source_type": "execution_result",
                "source_id": self.job_id,
                "captured_at": "2026-12-03T00:00:00Z",
            },
            "metadata": {
                "job_id": self.job_id,
                "reply_source": "assistant_harvest",
            },
        }

        with self.client._connect() as conn:
            conn.execute(
                "INSERT INTO chatgpt_jobs VALUES (?)",
                (self.job_id,),
            )
            conn.execute(
                """
                INSERT INTO chatgpt_memory_harvests (
                    job_id, work_item_id, session_id,
                    idempotency_key, payload_digest, payload_json,
                    status, memory_id, request_id, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'OUTCOME_UNKNOWN', NULL, ?, ?)
                """,
                (
                    self.job_id,
                    self.work_item_id,
                    self.session_id,
                    "harvest-key-001",
                    "test-digest",
                    json.dumps(payload),
                    "harvest-key-001",
                    "2026-12-03T00:00:00Z",
                ),
            )

    def _harvest_status(self):
        with self.client._connect() as conn:
            row = conn.execute(
                "SELECT status, memory_id FROM chatgpt_memory_harvests WHERE job_id=?",
                (self.job_id,),
            ).fetchone()
        return row["status"], row["memory_id"]

    @patch("src.session_ops.memory_adapter_client.build_memory_adapter_client")
    def test_persist_harvest_memory_passes_verified_capability_snapshot(
        self, build_client
    ):
        fake = self._make_fake_memory_client()
        build_client.return_value = fake

        with self.client._connect() as conn:
            conn.execute(
                "INSERT INTO chatgpt_jobs VALUES (?)",
                (self.job_id,),
            )

        row = {
            "job_id": self.job_id,
            "operation": "session.send",
            "arguments_json": json.dumps(
                {"work_item_id": self.work_item_id}
            ),
            "conversation_id": self.session_id,
            "tenant_id": self.tenant_id,
            "principal_id": self.principal_id,
            "completed_at": "2026-12-03T00:00:00Z",
        }

        self.client._persist_harvest_memory(
            row,
            "Harvested assistant response",
        )

        fake.store.assert_called_once()
        kwargs = fake.store.call_args.kwargs

        self._assert_valid_snapshot(kwargs["capability_snapshot"])

        status, memory_id = self._harvest_status()
        self.assertEqual(status, "PERSISTED")
        self.assertEqual(memory_id, "memory-test-001")

    @patch("src.session_ops.memory_adapter_client.build_memory_adapter_client")
    def test_reconcile_memory_harvests_passes_verified_capability_snapshot(
        self, build_client
    ):
        fake = self._make_fake_memory_client()
        build_client.return_value = fake

        self._insert_unknown_harvest()

        changed = self.client.reconcile_memory_harvests()

        self.assertEqual(changed, 1)
        fake.store.assert_called_once()

        kwargs = fake.store.call_args.kwargs
        self._assert_valid_snapshot(kwargs["capability_snapshot"])

        status, memory_id = self._harvest_status()
        self.assertEqual(status, "PERSISTED")
        self.assertEqual(memory_id, "memory-test-001")

    @patch("src.session_ops.memory_adapter_client.build_memory_adapter_client")
    def test_reconcile_memory_harvests_fails_closed_when_link_unlinked(
        self, build_client
    ):
        fake = self._make_fake_memory_client()
        build_client.return_value = fake

        self._insert_unknown_harvest()

        with self.client._connect() as conn:
            conn.execute(
                """
                UPDATE session_links
                SET unlinked_at = ?
                WHERE session_id = ? AND work_item_id = ?
                """,
                (
                    "2026-12-03T01:00:00Z",
                    self.session_id,
                    self.work_item_id,
                ),
            )

        changed = self.client.reconcile_memory_harvests()

        self.assertEqual(changed, 0)
        fake.store.assert_not_called()

        status, memory_id = self._harvest_status()
        self.assertEqual(status, "OUTCOME_UNKNOWN")
        self.assertIsNone(memory_id)


    @patch("src.session_ops.memory_adapter_client.build_memory_adapter_client")
    def test_reconcile_memory_harvests_fails_closed_when_multiple_active_links_exist(
        self, build_client
    ):
        fake = self._make_fake_memory_client()
        build_client.return_value = fake

        self._insert_unknown_harvest()

        with self.client._connect() as conn:
            conn.execute(
                "INSERT INTO work_item_owners VALUES (?, ?, ?)",
                ("wi-test-002", "tenant-other", "principal-other"),
            )
            conn.execute(
                "INSERT INTO session_links VALUES (?, ?, ?, ?, NULL)",
                (
                    "link-test-002",
                    "wi-test-002",
                    self.session_id,
                    "2026-12-03T00:01:00Z",
                ),
            )

        changed = self.client.reconcile_memory_harvests()

        self.assertEqual(changed, 0)
        fake.store.assert_not_called()

        status, memory_id = self._harvest_status()
        self.assertEqual(status, "OUTCOME_UNKNOWN")
        self.assertIsNone(memory_id)

if __name__ == "__main__":
    unittest.main()
