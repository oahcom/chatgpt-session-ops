import json
import logging
import os
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from scripts import run_mcp_server
from src.session_ops import authority, chatgpt_direct_client, mcp_server
from src.session_ops.memory_adapter_client import (
    MemoryAdapterError,
    StoredMemory,
)


class Round3FixTests(unittest.TestCase):
    def test_run_worker_stop_exception_does_not_raise_name_error_and_stops_remaining_tasks(self):
        class FakeStore:
            database_path = ":memory:"

            def initialize(self):
                pass

            def connection_factory(self):
                return None

        class FakeSessionOps:
            def __init__(self):
                self.stopped = False

            def start(self):
                pass

            def stop(self):
                self.stopped = True

        class FakeSweeper:
            def __init__(self, *args, **kwargs):
                self.stopped = False

            def start(self):
                pass

            def stop(self):
                self.stopped = True
                raise TimeoutError("shutdown timed out")

        stop_event = threading.Event()
        stop_event.set()
        session_ops = FakeSessionOps()

        with (
            patch.object(run_mcp_server, "SecureWorkItemStore", return_value=FakeStore()),
            patch.object(run_mcp_server, "ChatGPTDirectClient", FakeSessionOps),
            patch.object(run_mcp_server, "ExecutionReconcileSweeper", FakeSweeper),
            patch("signal.signal"),
            patch.dict(os.environ, {
                run_mcp_server.EVENTS_KEY_FILE_ENV: "",
                run_mcp_server.EVENTS_DB_ENV: "",
            }),
            self.assertLogs("so-mcp", level=logging.ERROR),
        ):
            result = run_mcp_server.run_worker(
                {"role": "worker", "database_path": ":memory:"},
                stop_event=stop_event,
                session_ops=session_ops,
            )

        self.assertTrue(result)
        self.assertTrue(session_ops.stopped)

    def _make_client(self, directory, rows=()):
        db_path = Path(directory) / "harvests.sqlite3"
        conn = sqlite3.connect(db_path)
        conn.execute("""
            CREATE TABLE chatgpt_memory_harvests (
                job_id TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                work_item_id TEXT NOT NULL,
                session_id TEXT NOT NULL,
                idempotency_key TEXT NOT NULL,
                payload_digest TEXT NOT NULL,
                memory_id TEXT
            )
        """)
        provenance = {
            "source_type": "conversation",
            "source_id": "source-1",
            "captured_at": "2026-01-01T00:00:00Z",
        }
        for job_id in rows:
            conn.execute(
                """
                INSERT INTO chatgpt_memory_harvests
                (job_id, status, updated_at, payload_json, work_item_id,
                 session_id, idempotency_key, payload_digest)
                VALUES (?, 'OUTCOME_UNKNOWN', ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    "2000-01-01T00:00:00Z",
                    json.dumps({
                        "content": "test memory",
                        "provenance": provenance,
                        "metadata": {},
                    }),
                    "work-item-" + job_id,
                    "session-" + job_id,
                    "key-" + job_id,
                    "digest-" + job_id,
                ),
            )
        conn.commit()
        conn.close()

        client = chatgpt_direct_client.ChatGPTDirectClient.__new__(
            chatgpt_direct_client.ChatGPTDirectClient
        )
        client.memory_adapter_command = ["fake-adapter"]
        client.memory_capability_enabled = False
        client.memory_capability_key = None
        client.memory_capability_signer = None
        client._closed = False
        client._db_lock = threading.RLock()
        def connect():
            conn = sqlite3.connect(db_path)
            conn.row_factory = sqlite3.Row
            return conn

        client._connect = connect
        return client, db_path

    def test_reconcile_memory_harvests_empty_short_circuits_without_building_client(self):
        with tempfile.TemporaryDirectory() as directory:
            client, _ = self._make_client(directory)

            with patch(
                "src.session_ops.memory_adapter_client.build_memory_adapter_client"
            ) as build:
                self.assertEqual(client.reconcile_memory_harvests(), 0)

            build.assert_not_called()

    def test_reconcile_memory_harvests_non_retryable_transitions_to_failed_and_retryable_bumps_updated_at(self):
        with tempfile.TemporaryDirectory() as directory:
            client, db_path = self._make_client(
                directory, ["job_nonretry", "job_retry"]
            )

            class FakeAdapter:
                capability_enabled = False

                def store(self, **kwargs):
                    if kwargs["idempotency_key"] == "key-job_nonretry":
                        raise MemoryAdapterError(
                            "VALIDATION_ERROR", None, "bad"
                        )
                    raise MemoryAdapterError(
                        "ADAPTER_TIMEOUT", None, "slow"
                    )

            with patch(
                "src.session_ops.memory_adapter_client.build_memory_adapter_client",
                return_value=FakeAdapter(),
            ):
                changed = client.reconcile_memory_harvests()

            self.assertEqual(changed, 1)

            with sqlite3.connect(db_path) as conn:
                results = {
                    row[0]: (row[1], row[2])
                    for row in conn.execute(
                        "SELECT job_id, status, updated_at "
                        "FROM chatgpt_memory_harvests"
                    )
                }

            self.assertEqual(results["job_nonretry"][0], "FAILED")
            self.assertEqual(results["job_retry"][0], "OUTCOME_UNKNOWN")
            self.assertNotEqual(
                results["job_retry"][1],
                "2000-01-01T00:00:00Z",
            )

    def test_reconcile_memory_harvests_respects_closed_and_max_duration_budget(self):
        with tempfile.TemporaryDirectory() as directory:
            client, _ = self._make_client(
                directory, ["job-1", "job-2", "job-3"]
            )

            class FakeAdapter:
                capability_enabled = False

                def __init__(self):
                    self.calls = 0

                def store(self, **kwargs):
                    self.calls += 1
                    return StoredMemory(
                        memory_id="memory-1",
                        work_item_id=kwargs["work_item_id"],
                        session_id=kwargs["session_id"],
                    )

            adapter = FakeAdapter()

            with patch(
                "src.session_ops.memory_adapter_client.build_memory_adapter_client",
                return_value=adapter,
            ):
                client._closed = True
                self.assertEqual(client.reconcile_memory_harvests(), 0)
                self.assertEqual(adapter.calls, 0)

                client._closed = False
                self.assertEqual(
                    client.reconcile_memory_harvests(
                        max_duration_seconds=0.0
                    ),
                    0,
                )
                self.assertEqual(adapter.calls, 0)

    def test_mcp_tool_service_explicit_capability_disabled_and_key_file_support(self):
        key = bytes(range(32))
        store = object()

        with tempfile.TemporaryDirectory() as directory:
            key_file = Path(directory) / "capability.key"
            key_file.write_text(key.hex(), encoding="utf-8")
            if os.name == "posix":
                os.chmod(key_file, 0o600)

            with patch.dict(os.environ, {
                "SO_MCP_MEMORY_CAPABILITY_ENABLED": "true",
                "SO_MCP_MEMORY_CAPABILITY_KEY": key.hex(),
                "SO_MCP_MEMORY_CAPABILITY_KEY_FILE": str(key_file),
            }):
                disabled = mcp_server.MCPToolService(
                    store,
                    memory_capability_enabled=False,
                )

            self.assertIs(disabled.memory_capability_enabled, False)
            self.assertIsNone(disabled.memory_capability_key)
            self.assertIsNone(disabled.memory_capability_signer)

            with patch.dict(os.environ, {
                "SO_MCP_MEMORY_CAPABILITY_ENABLED": "true",
                "SO_MCP_MEMORY_CAPABILITY_KEY": "",
                "SO_MCP_MEMORY_CAPABILITY_KEY_FILE": str(key_file),
            }):
                enabled = mcp_server.MCPToolService(
                    store,
                    memory_capability_enabled=True,
                )

            self.assertIs(enabled.memory_capability_enabled, True)
            self.assertEqual(enabled.memory_capability_key, key)

    def test_authority_db_timeout_aligned_with_busy_timeout(self):
        self.assertEqual(authority.DB_TIMEOUT_SECONDS, 10.0)


if __name__ == "__main__":
    unittest.main()
