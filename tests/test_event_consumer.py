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
    ReceiptIdentityMismatch,
    ConsumerIdentity,
    _save_receipt,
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

    def test_payload_outbox_identity_mismatch_rejected(self):
        calls = []
        self._add_work_item()
        event = self._event()
        event["data_json"] = json.dumps({
            "work_item_id": "wi_" + "a" * 36,
            "tenant_id": "tenant-victim",
            "principal_id": "principal-victim",
        })
        self.conn.execute("BEGIN")
        receipt = consume(self.conn, event=event, enqueue_locked=self._fake_enqueue(calls))
        self.assertEqual(receipt["state"], "enqueued")
        self.assertEqual(calls[0][1]["arguments"]["conversation_id"], "session-1")
        self.assertEqual(len(calls), 1)

    def test_non_completed_work_item_is_terminal(self):
        calls = []
        self._add_work_item()
        self.conn.execute("UPDATE work_items SET status='in_progress'")
        self.conn.execute("BEGIN")
        receipt = consume(self.conn, event=self._event(), enqueue_locked=self._fake_enqueue(calls))
        self.assertEqual(receipt["state"], "failed")
        self.assertIn("incomplete", receipt["detail"])
        self.assertEqual(calls, [])

    def test_receipt_identity_is_immutable_on_redelivery(self):
        calls = []
        self.conn.execute("BEGIN")
        first = consume(
            self.conn, event=self._event(name="unsupported"),
            enqueue_locked=self._fake_enqueue(calls),
        )
        changed = self._event(name="unsupported", tenant_id="tenant-other", principal_id="principal-other")
        with self.assertRaises(ReceiptIdentityMismatch):
            consume(self.conn, event=changed, enqueue_locked=self._fake_enqueue(calls))
        row = self._receipt()
        self.assertEqual(row["tenant_id"], "tenant-1")
        self.assertEqual(row["principal_id"], "principal-1")
        self.assertEqual(first["state"], "skipped")
        self.assertEqual(calls, [])

    def test_event_job_correlation_is_immutable(self):
        calls = []
        self._add_work_item()
        self.conn.execute("BEGIN")
        receipt = consume(
            self.conn, event=self._event(), enqueue_locked=self._fake_enqueue(calls)
        )
        identity = ConsumerIdentity("tenant-1", "principal-1")
        with self.assertRaises(ReceiptIdentityMismatch):
            _save_receipt(
                self.conn,
                event_id="event-1",
                identity=identity,
                state="enqueued",
                idempotency_key=receipt["idempotency_key"],
                job_id="job-substituted",
            )
        with self.assertRaises(ReceiptIdentityMismatch):
            _save_receipt(
                self.conn,
                event_id="event-1",
                identity=identity,
                state="enqueued",
                idempotency_key="different-idempotency-key",
                job_id=receipt["job_id"],
            )
        persisted = self._receipt()
        self.assertEqual(persisted["job_id"], receipt["job_id"])
        self.assertEqual(persisted["idempotency_key"], receipt["idempotency_key"])
        self.assertEqual(len(calls), 1)

    def test_caught_busy_failure_cleans_new_prompt_file(self):
        self._add_work_item()
        prompt = self.temp_dir / "new-prompt.txt"
        created = []
        def enqueue(_conn, **_kwargs):
            prompt.write_text("temporary", encoding="utf-8")
            created.append(str(prompt))
            raise sqlite3.OperationalError("database is locked")
        def cleanup(conn, paths):
            for path in paths:
                if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='chatgpt_jobs'").fetchone():
                    referenced = conn.execute("SELECT 1 FROM chatgpt_jobs WHERE prompt_path=?", (path,)).fetchone()
                    if referenced:
                        continue
                Path(path).unlink(missing_ok=True)
        self.conn.execute("BEGIN")
        receipt = consume(
            self.conn, event=self._event(), enqueue_locked=enqueue,
            created_prompt_paths=created, cleanup_prompt_paths=cleanup,
            clock=lambda: 100.0,
        )
        self.assertEqual(receipt["state"], "retryable")
        self.assertFalse(prompt.exists())
        self.assertEqual(receipt["attempt_count"], 1)
        self.assertEqual(receipt["next_attempt_at"], 105.0)

    def test_queue_full_retries_after_capacity_recovers(self):
        self._add_work_item()
        now = [100.0]
        calls = []
        class QueueFull(Exception):
            code = "RESOURCE_EXHAUSTED"
            retryable = False
            message = "ChatGPT job queue is full; retry after capacity is available"
        def enqueue(_conn, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                raise QueueFull()
            return {"job_id": "job-recovered"}
        self.conn.execute("BEGIN")
        first = consume(self.conn, event=self._event(), enqueue_locked=enqueue, clock=lambda: now[0])
        self.assertEqual(first["state"], "retryable")
        self.assertEqual(first["detail"].split(":", 1)[0], "RESOURCE_EXHAUSTED")
        now[0] = first["next_attempt_at"] + 0.1
        second = consume(self.conn, event=self._event(), enqueue_locked=enqueue, clock=lambda: now[0])
        self.assertEqual(second["state"], "enqueued")
        self.assertEqual(second["job_id"], "job-recovered")
        self.assertEqual(len(calls), 2)

    def test_uncertain_session_send_duplicate_keeps_correlation(self):
        self._add_work_item()
        self.conn.executescript("""
            CREATE TABLE chatgpt_jobs(job_id TEXT PRIMARY KEY,status TEXT NOT NULL,outcome_unknown INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE chatgpt_session_send_attempts(job_id TEXT PRIMARY KEY,state TEXT NOT NULL);
        """)
        calls = []
        def enqueue(conn, **kwargs):
            calls.append(kwargs)
            conn.execute("INSERT INTO chatgpt_jobs VALUES('job-uncertain','running',0)")
            return {"job_id": "job-uncertain"}
        self.conn.execute("BEGIN")
        first = consume(self.conn, event=self._event(), enqueue_locked=enqueue)
        self.conn.execute("INSERT INTO chatgpt_session_send_attempts VALUES('job-uncertain','OUTCOME_UNKNOWN')")
        self.conn.execute("UPDATE chatgpt_jobs SET status='failed',outcome_unknown=1 WHERE job_id='job-uncertain'")
        second = consume(self.conn, event=self._event(), enqueue_locked=enqueue)
        self.assertEqual(first["job_id"], second["job_id"])
        self.assertIn("RECONCILIATION_BLOCKED", second["detail"])
        self.assertEqual(len(calls), 1)

    def test_dispatch_armed_running_event_duplicate_requires_reconciliation(self):
        self._add_work_item()
        self.conn.executescript("""
            CREATE TABLE chatgpt_jobs(job_id TEXT PRIMARY KEY,status TEXT NOT NULL,outcome_unknown INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE chatgpt_session_send_attempts(job_id TEXT PRIMARY KEY,state TEXT NOT NULL);
        """)
        calls = []
        def enqueue(conn, **kwargs):
            calls.append(kwargs)
            conn.execute("INSERT INTO chatgpt_jobs VALUES('job-armed','running',0)")
            conn.execute("INSERT INTO chatgpt_session_send_attempts VALUES('job-armed','DISPATCH_ARMED')")
            return {"job_id": "job-armed"}
        self.conn.execute("BEGIN")
        first = consume(self.conn, event=self._event(), enqueue_locked=enqueue)
        second = consume(self.conn, event=self._event(), enqueue_locked=enqueue)
        self.assertEqual(first["job_id"], "job-armed")
        self.assertEqual(second["job_id"], "job-armed")
        self.assertIn("RECONCILIATION_BLOCKED", second["detail"])
        self.assertEqual(len(calls), 1)

    def test_linked_session_owner_mismatch_fails_closed(self):
        calls = []
        self._add_work_item()
        self.conn.execute(
            "UPDATE chatgpt_session_owners SET principal_id='principal-other' WHERE conversation_id='session-1'"
        )
        self.conn.execute("BEGIN")
        receipt = consume(self.conn, event=self._event(), enqueue_locked=self._fake_enqueue(calls))
        self.assertEqual(receipt["state"], "failed")
        self.assertIn("session ownership", receipt["detail"])
        self.assertEqual(calls, [])

    def test_concurrent_active_link_change_cannot_race_admission(self):
        self._add_work_item()
        other = sqlite3.connect(self.temp_dir / "consumer.sqlite3", timeout=0)
        self.addCleanup(other.close)
        self.conn.execute("BEGIN IMMEDIATE")
        seen = []
        def enqueue(_conn, **kwargs):
            seen.append(kwargs["arguments"]["conversation_id"])
            with self.assertRaises(sqlite3.OperationalError):
                other.execute("UPDATE session_links SET unlinked_at='now' WHERE work_item_id=?", ("wi_" + "a" * 36,))
            return {"job_id": "job-locked-link"}
        receipt = consume(self.conn, event=self._event(), enqueue_locked=enqueue)
        self.assertEqual(receipt["state"], "enqueued")
        self.assertEqual(seen, ["session-1"])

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
