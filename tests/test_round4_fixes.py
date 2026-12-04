from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from src.session_ops import authority, chatgpt_direct_client, mcp_server
from src.session_ops import memory_adapter_client
from src.session_ops.memory_adapter_client import (
    MemoryAdapterError,
    StoredMemory,
)


class Round4FixTests(unittest.TestCase):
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
                memory_id TEXT,
                request_id TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE session_links (
                session_id TEXT NOT NULL,
                work_item_id TEXT NOT NULL,
                unlinked_at TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE work_item_owners (
                work_item_id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL,
                owner_principal_id TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE chatgpt_session_owners (
                conversation_id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL,
                principal_id TEXT NOT NULL
            )
        """)
        provenance = {
            "source_type": "conversation",
            "source_id": "source-1",
            "captured_at": "2026-01-01T00:00:00Z",
        }
        for job_id, updated_at in rows:
            conn.execute(
                """
                INSERT INTO chatgpt_memory_harvests
                (job_id, status, updated_at, payload_json, work_item_id,
                 session_id, idempotency_key, payload_digest, request_id)
                VALUES (?, 'OUTCOME_UNKNOWN', ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    updated_at,
                    json.dumps({
                        "content": "test memory",
                        "provenance": provenance,
                        "metadata": {},
                    }),
                    "work-item-" + job_id,
                    "session-" + job_id,
                    "key-" + job_id,
                    "digest-" + job_id,
                    "key-" + job_id,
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

    def test_mcp_tool_service_env_false_with_staged_key_file_stays_disabled_matching_worker(self):
        key = bytes(range(32))
        store = object()

        with tempfile.TemporaryDirectory() as directory:
            key_file = Path(directory) / "capability.key"
            key_file.write_text(key.hex(), encoding="utf-8")

            with patch.dict(os.environ, {
                "SO_MCP_MEMORY_CAPABILITY_ENABLED": "false",
                "SO_MCP_MEMORY_CAPABILITY_KEY": "",
                "SO_MCP_MEMORY_CAPABILITY_KEY_FILE": str(key_file),
            }):
                service = mcp_server.MCPToolService(store)

            self.assertIs(service.memory_capability_enabled, False)
            self.assertIsNone(service.memory_capability_key)
            self.assertIsNone(service.memory_capability_signer)

    def test_mcp_server_db_deadline_not_less_than_authority_timeout(self):
        self.assertGreaterEqual(
            mcp_server.DB_DEADLINE_SECONDS,
            authority.DB_TIMEOUT_SECONDS,
        )
        self.assertEqual(mcp_server.DB_DEADLINE_SECONDS, 10.0)

    def test_reconcile_memory_harvests_min_age_skips_fresh_inflight_rows_and_clamps_timeout(self):
        fresh_ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        stale_ts = "2000-01-01T00:00:00Z"

        with tempfile.TemporaryDirectory() as directory:
            client, db_path = self._make_client(
                directory,
                [("job-stale", stale_ts), ("job-fresh", fresh_ts)],
            )

            class FakeAdapter:
                capability_enabled = False

                def __init__(self):
                    self.timeout_seconds = 5.0
                    self.calls = []

                def store(self, **kwargs):
                    self.calls.append(
                        (kwargs["idempotency_key"], self.timeout_seconds)
                    )
                    return StoredMemory(
                        memory_id="mem-stale",
                        work_item_id=kwargs["work_item_id"],
                        session_id=kwargs["session_id"],
                    )

            adapter = FakeAdapter()

            with patch(
                "src.session_ops.memory_adapter_client.build_memory_adapter_client",
                return_value=adapter,
            ):
                changed = client.reconcile_memory_harvests(
                    limit=5,
                    max_duration_seconds=1.2,
                    per_item_timeout_seconds=5.0,
                    min_age_seconds=25.0,
                )

            self.assertEqual(changed, 1)
            self.assertEqual(len(adapter.calls), 1)
            seen_key, seen_timeout = adapter.calls[0]
            self.assertEqual(seen_key, "key-job-stale")
            self.assertGreaterEqual(seen_timeout, 0.1)
            self.assertLessEqual(seen_timeout, 1.2)
            self.assertLess(seen_timeout, 5.0)

            with sqlite3.connect(db_path) as conn:
                rows = {
                    row[0]: (row[1], row[2])
                    for row in conn.execute(
                        "SELECT job_id, status, memory_id FROM chatgpt_memory_harvests"
                    )
                }
            self.assertEqual(rows["job-stale"], ("PERSISTED", "mem-stale"))
            self.assertEqual(rows["job-fresh"], ("OUTCOME_UNKNOWN", None))

    def test_persist_harvest_memory_does_not_clobber_persisted_row(self):
        with tempfile.TemporaryDirectory() as directory:
            client, db_path = self._make_client(directory)
            with sqlite3.connect(db_path) as conn:
                conn.execute(
                    "INSERT INTO work_item_owners (work_item_id, tenant_id, owner_principal_id) VALUES (?, ?, ?)",
                    ("wi-1", "tenant-1", "principal-1"),
                )
                conn.execute(
                    "INSERT INTO session_links (session_id, work_item_id, unlinked_at) VALUES (?, ?, NULL)",
                    ("conv-1", "wi-1"),
                )
                conn.execute(
                    "INSERT INTO chatgpt_session_owners (conversation_id, tenant_id, principal_id) VALUES (?, ?, ?)",
                    ("conv-1", "tenant-1", "principal-1"),
                )
                conn.commit()

            class RacingAdapter:
                capability_enabled = False

                def store(self, **kwargs):
                    with sqlite3.connect(db_path) as conn:
                        conn.execute(
                            "UPDATE chatgpt_memory_harvests "
                            "SET status='PERSISTED', memory_id='mem-reconciled', updated_at=? "
                            "WHERE job_id=?",
                            ("2026-01-01T00:00:05Z", "job-race"),
                        )
                        conn.commit()
                    raise MemoryAdapterError(
                        "ADAPTER_TIMEOUT", None, "simulated timeout"
                    )

            row = {
                "job_id": "job-race",
                "operation": "session.send",
                "arguments_json": json.dumps({"work_item_id": "wi-1"}),
                "conversation_id": "conv-1",
                "tenant_id": "tenant-1",
                "principal_id": "principal-1",
                "completed_at": "2026-01-01T00:00:00Z",
            }

            with patch(
                "src.session_ops.memory_adapter_client.build_memory_adapter_client",
                return_value=RacingAdapter(),
            ):
                client._persist_harvest_memory(
                    row,
                    "assistant reply",
                    captured_at="2026-01-01T00:00:00Z",
                )

            with sqlite3.connect(db_path) as conn:
                status, memory_id = conn.execute(
                    "SELECT status, memory_id FROM chatgpt_memory_harvests WHERE job_id=?",
                    ("job-race",),
                ).fetchone()
            self.assertEqual(status, "PERSISTED")
            self.assertEqual(memory_id, "mem-reconciled")


def _sqlite_client(tmp_path):
    db_path = Path(tmp_path) / "harvests.sqlite3"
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
            memory_id TEXT,
            request_id TEXT
        )
    """)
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


def test_reconcile_memory_harvests_breaks_when_remaining_budget_below_100ms(
    tmp_path, monkeypatch
):
    client, db_path = _sqlite_client(tmp_path)
    provenance = {
        "source_type": "conversation",
        "source_id": "source-1",
        "captured_at": "2026-01-01T00:00:00Z",
    }
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO chatgpt_memory_harvests
            (job_id, status, updated_at, payload_json, work_item_id,
             session_id, idempotency_key, payload_digest, request_id)
            VALUES (?, 'OUTCOME_UNKNOWN', ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "job-stale-budget",
                "2000-01-01T00:00:00Z",
                json.dumps({
                    "content": "test memory",
                    "provenance": provenance,
                    "metadata": {},
                }),
                "work-item-budget",
                "session-budget",
                "key-budget",
                "digest-budget",
                "key-budget",
            ),
        )
        conn.commit()

    class FakeAdapter:
        capability_enabled = False

        def __init__(self):
            self.timeout_seconds = 5.0
            self.sent = []

        def store(self, **kwargs):
            self.sent.append(kwargs)
            return StoredMemory(
                memory_id="mem-should-not-run",
                work_item_id=kwargs["work_item_id"],
                session_id=kwargs["session_id"],
            )

    adapter = FakeAdapter()
    monkeypatch.setattr(
        memory_adapter_client,
        "build_memory_adapter_client",
        lambda *args, **kwargs: adapter,
    )

    changed = client.reconcile_memory_harvests(
        min_age_seconds=25.0,
        max_duration_seconds=0.05,
        per_item_timeout_seconds=5.0,
    )
    assert changed == 0
    assert adapter.sent == []


if __name__ == "__main__":
    unittest.main()
