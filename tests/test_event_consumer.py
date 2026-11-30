import json
import shutil
import sqlite3
import tempfile
import unittest
import uuid
from pathlib import Path

from src.session_ops.event_consumer import (
    DEFAULT_CONSUMER_ID,
    RECEIPT_TABLE,
    consume,
    make_idempotency_key,
)


class EventConsumerTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(self.temp_dir, ignore_errors=True))
        self.conn = sqlite3.connect(self.temp_dir / "consumer.sqlite3")
        self.conn.isolation_level = None
        self.conn.row_factory = sqlite3.Row
        self.addCleanup(self.conn.close)
        self.conn.executescript(
            """
            CREATE TABLE work_items (
                work_item_id TEXT PRIMARY KEY,
                status TEXT NOT NULL
            );
            CREATE TABLE work_item_owners (
                work_item_id TEXT NOT NULL,
                tenant_id TEXT NOT NULL,
                owner_principal_id TEXT NOT NULL
            );
            CREATE TABLE session_links (
                link_id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                work_item_id TEXT NOT NULL,
                linked_at TEXT NOT NULL,
                unlinked_at TEXT
            );
            CREATE TABLE chatgpt_session_owners (
                conversation_id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL,
                principal_id TEXT NOT NULL
            );
            CREATE TABLE event_outbox (
                event_id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL,
                principal_id TEXT NOT NULL,
                name TEXT NOT NULL,
                data_json TEXT NOT NULL
            );
            """
        )

    def _add_work_item(self, *, active_links=1, owner_principal_id="principal-1"):
        work_item_id = "wi_" + "a" * 36
        self.conn.execute(
            "INSERT INTO work_items(work_item_id, status) VALUES (?, 'completed')",
            (work_item_id,),
        )
        self.conn.execute(
            """
            INSERT INTO work_item_owners(work_item_id, tenant_id, owner_principal_id)
            VALUES (?, ?, ?)
            """,
            (work_item_id, "tenant-1", owner_principal_id),
        )
        for index in range(active_links):
            session_id = f"session-{index + 1}"
            self.conn.execute(
                """
                INSERT INTO session_links(
                    link_id, session_id, work_item_id, linked_at, unlinked_at
                ) VALUES (?, ?, ?, '2026-01-01T00:00:00Z', NULL)
                """,
                (f"link-{index + 1}", session_id, work_item_id),
            )
            self.conn.execute(
                """
                INSERT INTO chatgpt_session_owners(
                    conversation_id, tenant_id, principal_id
                ) VALUES (?, ?, ?)
                """,
                (session_id, "tenant-1", "principal-1"),
            )

    def _event(
        self,
        *,
        event_id="event-1",
        name="chatgpt.work_item.completed",
        tenant_id="tenant-1",
        principal_id="principal-1",
    ):
        return {
            "event_id": event_id,
            "tenant_id": tenant_id,
            "principal_id": principal_id,
            "name": name,
            "data_json": json.dumps({"work_item_id": "wi_" + "a" * 36}),
        }

    @staticmethod
    def _fake_enqueue(calls):
        def enqueue_locked(conn, **kwargs):
            calls.append((conn, kwargs))
            return {"job_id": f"job-{len(calls)}"}

        return enqueue_locked

    def _receipt(self, event_id="event-1"):
        return self.conn.execute(
            f"""
            SELECT event_id, consumer_id, tenant_id, principal_id,
                   state, idempotency_key, job_id, detail
            FROM {RECEIPT_TABLE}
            WHERE event_id = ? AND consumer_id = ?
            """,
            (event_id, DEFAULT_CONSUMER_ID),
        ).fetchone()

    def test_non_whitelisted_event_is_skipped_without_enqueue(self):
        calls = []
        self.conn.execute("BEGIN")
        receipt = consume(
            self.conn,
            event=self._event(name="chatgpt.work_item.cancelled"),
            enqueue_locked=self._fake_enqueue(calls),
        )
        self.assertEqual(receipt["state"], "skipped")
        self.assertEqual(calls, [])
        self.assertIsNotNone(self._receipt())

    def test_valid_event_enqueues_once_and_persists_receipt(self):
        calls = []
        self._add_work_item()
        self.conn.execute("BEGIN")
        receipt = consume(
            self.conn, event=self._event(), enqueue_locked=self._fake_enqueue(calls)
        )
        self.assertEqual(receipt["state"], "enqueued")
        self.assertEqual(receipt["job_id"], "job-1")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1]["operation"], "session.send")
        self.assertTrue(calls[0][1]["arguments"]["prompt"])
        self.assertEqual(self._receipt()["state"], "enqueued")

    def test_duplicate_event_returns_original_receipt_without_second_enqueue(self):
        calls = []
        self._add_work_item()
        self.conn.execute("BEGIN")
        first = consume(
            self.conn, event=self._event(), enqueue_locked=self._fake_enqueue(calls)
        )
        second = consume(
            self.conn, event=self._event(), enqueue_locked=self._fake_enqueue(calls)
        )
        self.assertEqual(first, second)
        self.assertEqual(len(calls), 1)

    def test_zero_active_links_are_skipped(self):
        calls = []
        self._add_work_item(active_links=0)
        self.conn.execute("BEGIN")
        receipt = consume(
            self.conn, event=self._event(), enqueue_locked=self._fake_enqueue(calls)
        )
        self.assertEqual(receipt["state"], "skipped")
        self.assertEqual(calls, [])

    def test_two_active_links_are_skipped(self):
        calls = []
        self._add_work_item(active_links=2)
        self.conn.execute("BEGIN")
        receipt = consume(
            self.conn, event=self._event(), enqueue_locked=self._fake_enqueue(calls)
        )
        self.assertEqual(receipt["state"], "skipped")
        self.assertEqual(calls, [])

    def test_work_item_owned_by_another_principal_is_failed(self):
        calls = []
        self._add_work_item(owner_principal_id="different-principal")
        self.conn.execute("BEGIN")
        receipt = consume(
            self.conn, event=self._event(), enqueue_locked=self._fake_enqueue(calls)
        )
        self.assertEqual(receipt["state"], "failed")
        self.assertEqual(calls, [])

    def test_sqlite_busy_from_enqueue_is_retryable(self):
        def busy_enqueue(_conn, **_kwargs):
            raise sqlite3.OperationalError("database is locked")

        self._add_work_item()
        self.conn.execute("BEGIN")
        receipt = consume(self.conn, event=self._event(), enqueue_locked=busy_enqueue)
        self.assertEqual(receipt["state"], "retryable")
        self.assertEqual(self._receipt()["state"], "retryable")

    def test_idempotency_key_is_deterministic_uuid_v4(self):
        first = make_idempotency_key("event-1", DEFAULT_CONSUMER_ID)
        second = make_idempotency_key("event-1", DEFAULT_CONSUMER_ID)
        self.assertEqual(first, second)
        self.assertEqual(uuid.UUID(first).version, 4)
        self.assertEqual(str(uuid.UUID(first)), first)

    def test_consumer_does_not_commit_caller_transaction(self):
        class CommitRecordingConnection:
            def __init__(self, inner):
                self.inner = inner
                self.commit_calls = 0

            @property
            def in_transaction(self):
                return self.inner.in_transaction

            def execute(self, *args, **kwargs):
                return self.inner.execute(*args, **kwargs)

            def commit(self):
                self.commit_calls += 1
                return self.inner.commit()

        inner = self.conn
        wrapped = CommitRecordingConnection(inner)
        calls = []
        inner.execute(
            "INSERT INTO work_items(work_item_id, status) VALUES (?, 'completed')",
            ("wi_" + "a" * 36,),
        )
        inner.execute(
            """
            INSERT INTO work_item_owners(work_item_id, tenant_id, owner_principal_id)
            VALUES (?, ?, ?)
            """,
            ("wi_" + "a" * 36, "tenant-1", "principal-1"),
        )
        inner.execute(
            """
            INSERT INTO session_links(
                link_id, session_id, work_item_id, linked_at, unlinked_at
            ) VALUES ('link-1', 'session-1', ?, '2026-01-01T00:00:00Z', NULL)
            """,
            ("wi_" + "a" * 36,),
        )
        inner.execute(
            """
            INSERT INTO chatgpt_session_owners(
                conversation_id, tenant_id, principal_id
            ) VALUES ('session-1', 'tenant-1', 'principal-1')
            """
        )
        inner.execute("BEGIN")
        receipt = consume(
            wrapped, event=self._event(), enqueue_locked=self._fake_enqueue(calls)
        )
        self.assertEqual(receipt["state"], "enqueued")
        self.assertEqual(wrapped.commit_calls, 0)
        self.assertTrue(inner.in_transaction)


if __name__ == "__main__":
    unittest.main()
