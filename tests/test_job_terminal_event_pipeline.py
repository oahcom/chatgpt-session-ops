import json
import logging
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src.session_ops.mcp_events import MCPEventsStore
from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient


class JobTerminalEventPipelineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.database = Path(self.tmp.name) / "events.sqlite3"
        self.events = MCPEventsStore(str(self.database), encryption_key=b"j" * 32)
        self.conn = self.events._connect()
        self.conn.execute("""CREATE TABLE chatgpt_jobs (
            job_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, principal_id TEXT NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('queued','running','succeeded','failed')),
            completed_at TEXT, error_json TEXT, outcome_unknown INTEGER NOT NULL DEFAULT 0,
            terminal_version INTEGER NOT NULL DEFAULT 0 CHECK(terminal_version >= 0)
        )""")
        self.conn.execute("BEGIN IMMEDIATE")
        self.events.install_job_terminal_event_triggers_in_transaction(self.conn)
        self.conn.executemany(
            "INSERT INTO chatgpt_jobs(job_id,tenant_id,principal_id,status) VALUES(?,?,?,'running')",
            [("job-success", "tenant", "owner"), ("job-failed", "tenant", "owner"),
             ("job-cancelled", "tenant", "owner"), ("job-rollback", "tenant", "owner"),
             ("job-insert-failure", "tenant", "owner"), ("job-failed-no-code", "tenant", "owner"),
             ("job-failed-null-code", "tenant", "owner"), ("job-failed-numeric-code", "tenant", "owner")],
        )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def events_for(self, job_id):
        return self.conn.execute(
            "SELECT event_id,event_key,name,data_json FROM event_outbox "
            "WHERE event_key LIKE ? ORDER BY event_key", (f"chatgpt.job.terminal:{job_id}:%",)
        ).fetchall()

    def transition(self, job_id, status, error=None):
        self.conn.execute("BEGIN IMMEDIATE")
        self.conn.execute(
            "UPDATE chatgpt_jobs SET status=?,completed_at='2026-11-30T00:00:00Z',error_json=? WHERE job_id=?",
            (status, json.dumps(error) if error else None, job_id),
        )
        self.conn.commit()

    def _insert_terminal_job(self, job_id, *, tenant="tenant", principal="owner",
                             status="succeeded", version=1, error=None):
        self.conn.execute(
            "INSERT INTO chatgpt_jobs(job_id,tenant_id,principal_id,status,terminal_version,error_json,completed_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (job_id, tenant, principal, status, version,
             json.dumps(error) if error is not None else None, "2026-11-30T00:00:00Z"),
        )
        self.conn.commit()

    def _subscribe_job(self):
        self.events.post_json = lambda _url, body, _headers: (
            200, json.dumps({"challenge": json.loads(body)["challenge"]}).encode(),
        )
        auth = SimpleNamespace(principal=SimpleNamespace(tenant_id="tenant", principal_id="owner"))
        delivery = {
            "mode": "webhook", "url": "https://events.example.test/job-events",
            "secret": "whsec_" + __import__("base64").b64encode(b"s" * 32).decode(),
        }
        with patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
            return self.events.subscribe(auth, {
                "name": "chatgpt.job.completed", "arguments": {}, "delivery": delivery,
            })

    def _publish(self, job_id, *, tenant="tenant", principal="owner", status="succeeded", version=1):
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            event_id = self.events.publish_job_terminal_in_transaction(
                self.conn, tenant_id=tenant, principal_id=principal, job_id=job_id,
                terminal_version=version, status=status,
                completed_at="2026-11-30T00:00:00Z", summary="verified",
                error_code="CANCELLED" if status == "cancelled" else None,
            )
            self.conn.commit()
            return event_id
        except BaseException:
            self.conn.rollback()
            raise

    def _assert_rejected_without_outbox_change(self, job_id, **kwargs):
        before = [tuple(row) for row in self.conn.execute(
            "SELECT event_id,event_key,tenant_id,principal_id,name,data_json,created_at "
            "FROM event_outbox ORDER BY rowid"
        )]
        with self.assertRaises(ValueError):
            self._publish(job_id, **kwargs)
        after = [tuple(row) for row in self.conn.execute(
            "SELECT event_id,event_key,tenant_id,principal_id,name,data_json,created_at "
            "FROM event_outbox ORDER BY rowid"
        )]
        self.assertEqual(after, before)
        self.assertIsNone(self.conn.execute(
            "SELECT 1 FROM event_outbox WHERE event_key LIKE ?",
            (f"chatgpt.job.terminal:{job_id}:%",),
        ).fetchone())

    def test_terminal_publisher_rejects_missing_job_without_outbox_write(self):
        self._assert_rejected_without_outbox_change("missing-job")

    def test_terminal_publisher_rejects_tenant_mismatch_without_outbox_write(self):
        self._insert_terminal_job("tenant-mismatch")
        self._assert_rejected_without_outbox_change("tenant-mismatch", tenant="other")

    def test_terminal_publisher_rejects_principal_mismatch_without_outbox_write(self):
        self._insert_terminal_job("principal-mismatch")
        self._assert_rejected_without_outbox_change("principal-mismatch", principal="other")

    def test_terminal_publisher_rejects_nonterminal_or_version_mismatch_without_outbox_write(self):
        self._insert_terminal_job("not-terminal", status="running", version=0)
        self._insert_terminal_job("wrong-version", status="succeeded", version=2)
        self._insert_terminal_job("missing-version", status="succeeded", version=0)
        self._assert_rejected_without_outbox_change("not-terminal")
        self._assert_rejected_without_outbox_change("wrong-version", version=1)
        self._assert_rejected_without_outbox_change("missing-version", version=1)

    def test_terminal_publisher_distinguishes_cancelled_from_ordinary_failed(self):
        self._insert_terminal_job("ordinary-failure", status="failed", error={"code": "REMOTE_ERROR"})
        self._insert_terminal_job("cancelled-valid", status="failed", error={"code": "CANCELLED"})
        self._assert_rejected_without_outbox_change("ordinary-failure", status="cancelled")
        self._assert_rejected_without_outbox_change("ordinary-failure", status="succeeded")
        self._assert_rejected_without_outbox_change("cancelled-valid", status="failed")
        with self.assertRaisesRegex(RuntimeError, "trigger-only"):
            self._publish("cancelled-valid", status="cancelled")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM event_outbox").fetchone()[0], 0)

    def test_terminal_publisher_accepts_all_valid_terminal_statuses_and_is_idempotent(self):
        self._insert_terminal_job("valid-success", status="succeeded")
        self._insert_terminal_job("valid-failure", status="failed", error={"code": "REMOTE_ERROR"})
        self._insert_terminal_job("valid-cancel", status="failed", error={"code": "CANCELLED"})
        for job_id, status in (("valid-success", "succeeded"),
                               ("valid-failure", "failed"),
                               ("valid-cancel", "cancelled")):
            with self.assertRaisesRegex(RuntimeError, "trigger-only"):
                self._publish(job_id, status=status)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM event_outbox").fetchone()[0], 0)

    def test_legacy_publisher_cannot_add_second_event_for_canonical_job_transition(self):
        self.transition("job-success", "succeeded")
        canonical = self.events_for("job-success")[0]["event_id"]
        self.conn.execute("BEGIN IMMEDIATE")
        with self.assertRaisesRegex(RuntimeError, "legacy Job completion publishing is disabled"):
            self.events.publish_job_completed_in_transaction(
                self.conn, tenant_id="tenant", principal_id="owner", job_id="canonical-only",
                summary="duplicate", event_id="evt_legacy_duplicate",
                completed_at="2026-11-30T00:00:00Z",
            )
        self.conn.rollback()
        rows = self.events_for("job-success")
        self.assertEqual([row["event_id"] for row in rows], [canonical])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM event_outbox WHERE event_key LIKE 'legacy:event:%'"
        ).fetchone()[0], 0)

    def test_job_commit_and_outbox_survive_dispatcher_notification_failure(self):
        client = ChatGPTDirectClient.__new__(ChatGPTDirectClient)
        client.events_store = SimpleNamespace(
            notify_dispatcher=lambda: (_ for _ in ()).throw(RuntimeError("wake failed"))
        )
        self.conn.execute("BEGIN IMMEDIATE")
        self.conn.execute(
            "UPDATE chatgpt_jobs SET status='failed',error_json=?,completed_at=? WHERE job_id=?",
            (json.dumps({"code": "REMOTE_ERROR"}), "2026-11-30T00:00:00Z", "job-success"),
        )
        self.conn.commit()
        with self.assertLogs("so-mcp.chatgpt-direct", level=logging.ERROR) as captured:
            client._notify_events_dispatcher()
        status = self.conn.execute(
            "SELECT status,terminal_version FROM chatgpt_jobs WHERE job_id='job-success'"
        ).fetchone()
        self.assertEqual((status["status"], status["terminal_version"]), ("failed", 1))
        self.assertEqual(len(self.events_for("job-success")), 1)
        self.assertTrue(any("dispatcher notification failed after committed Job transition" in line
                            for line in captured.output))

    def test_succeeded_emits_one_completed_event(self):
        self.transition("job-success", "succeeded")
        rows = self.events_for("job-success")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "chatgpt.job.completed")
        payload = json.loads(rows[0]["data_json"])
        self.assertEqual(payload["status"], "succeeded")
        self.assertEqual(payload["completed_at"], "2026-11-30T00:00:00Z")
        self.assertIs(payload["outcome_unknown"], False)
        self.assertNotIn("error_code", payload)

    def test_failed_emits_failed_not_completed(self):
        self.transition("job-failed", "failed", {"code": "REMOTE_ERROR"})
        rows = self.events_for("job-failed")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "chatgpt.job.failed")
        payload = json.loads(rows[0]["data_json"])
        self.assertEqual(payload["error_code"], "REMOTE_ERROR")
        self.assertEqual(payload["status"], "failed")

    def test_failed_without_authoritative_text_error_code_omits_optional_key(self):
        cases = (("job-failed-no-code", None), ("job-failed-null-code", {"code": None}),
                 ("job-failed-numeric-code", {"code": 17}))
        for job_id, error in cases:
            with self.subTest(job_id=job_id):
                self.transition(job_id, "failed", error)
                rows = self.events_for(job_id)
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["name"], "chatgpt.job.failed")
                payload = json.loads(rows[0]["data_json"])
                self.assertNotIn("error_code", payload)

    def test_cancelled_emits_distinct_cancelled_event_without_new_job_status(self):
        self.transition("job-cancelled", "failed", {"code": "CANCELLED"})
        rows = self.events_for("job-cancelled")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "chatgpt.job.cancelled")
        payload = json.loads(rows[0]["data_json"])
        self.assertEqual(payload["status"], "cancelled")
        self.assertEqual(payload["error_code"], "CANCELLED")
        status = self.conn.execute("SELECT status FROM chatgpt_jobs WHERE job_id='job-cancelled'").fetchone()[0]
        self.assertEqual(status, "failed")

    def test_trigger_payload_metadata_is_derived_from_persisted_job_row(self):
        self._insert_terminal_job("job-unknown-outcome", status="running", version=0)
        self.conn.execute(
            "UPDATE chatgpt_jobs SET outcome_unknown=1 WHERE job_id='job-unknown-outcome'"
        )
        self.conn.commit()
        self.transition("job-unknown-outcome", "failed", {"code": "OUTCOME_UNKNOWN"})
        row = self.events_for("job-unknown-outcome")[0]
        payload = json.loads(row["data_json"])
        self.assertEqual(row["name"], "chatgpt.job.failed")
        self.assertEqual(payload["error_code"], "OUTCOME_UNKNOWN")
        self.assertIs(payload["outcome_unknown"], True)
        self.assertEqual(payload["completed_at"], "2026-11-30T00:00:00Z")

    def test_repeated_terminal_observation_does_not_duplicate(self):
        self.transition("job-success", "succeeded")
        event_id = self.events_for("job-success")[0]["event_id"]
        self.transition("job-success", "succeeded")
        self.assertEqual(len(self.events_for("job-success")), 1)
        self.assertEqual(self.events_for("job-success")[0]["event_id"], event_id)

    def test_terminal_to_terminal_update_does_not_emit_another_event(self):
        self.transition("job-success", "failed", {"code": "FIRST"})
        self.conn.execute("UPDATE chatgpt_jobs SET status='succeeded' WHERE job_id='job-success'")
        self.conn.commit()
        rows = self.events_for("job-success")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "chatgpt.job.failed")
        self.assertEqual(self.conn.execute(
            "SELECT terminal_version FROM chatgpt_jobs WHERE job_id='job-success'"
        ).fetchone()[0], 1)

    def test_finalization_pending_recovery_emits_new_success_event_without_state_machine_rewrite(self):
        self.transition("job-success", "failed", {"code": "FINALIZATION_PENDING", "retryable": True})
        first = self.events_for("job-success")
        self.assertEqual(len(first), 1)
        self.conn.execute(
            "UPDATE chatgpt_jobs SET status='succeeded',error_json=NULL,completed_at='2026-11-30T00:00:01Z' "
            "WHERE job_id='job-success'"
        )
        self.conn.commit()
        rows = self.events_for("job-success")
        self.assertEqual([row["name"] for row in rows], ["chatgpt.job.failed", "chatgpt.job.completed"])
        self.assertEqual([json.loads(row["data_json"])["terminal_version"] for row in rows], [1, 2])
        self.assertEqual(json.loads(rows[1]["data_json"])["completed_at"], "2026-11-30T00:00:01Z")

    def test_ordinary_failed_job_does_not_receive_finalization_recovery_exception(self):
        self.transition("job-failed", "failed", {"code": "REMOTE_ERROR"})
        self.conn.execute(
            "UPDATE chatgpt_jobs SET status='succeeded',error_json=NULL WHERE job_id='job-failed'"
        )
        self.conn.commit()
        rows = self.events_for("job-failed")
        self.assertEqual([row["name"] for row in rows], ["chatgpt.job.failed"])
        self.assertEqual([json.loads(row["data_json"])["terminal_version"] for row in rows], [1])

    def test_terminal_transition_rollback_removes_event(self):
        self._subscribe_job()
        self.conn.execute("BEGIN IMMEDIATE")
        self.conn.execute("UPDATE chatgpt_jobs SET status='succeeded' WHERE job_id='job-rollback'")
        self.conn.rollback()
        self.assertEqual(self.conn.execute("SELECT status FROM chatgpt_jobs WHERE job_id='job-rollback'").fetchone()[0], "running")
        self.assertEqual(self.conn.execute("SELECT terminal_version FROM chatgpt_jobs WHERE job_id='job-rollback'").fetchone()[0], 0)
        self.assertEqual(self.events_for("job-rollback"), [])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM event_deliveries").fetchone()[0], 0)

    def test_event_insertion_failure_rolls_back_job_transition(self):
        self._subscribe_job()
        self.conn.execute("CREATE TRIGGER reject_job_terminal_event BEFORE INSERT ON event_outbox "
                          "WHEN NEW.event_key LIKE 'chatgpt.job.terminal:%' "
                          "BEGIN SELECT RAISE(ABORT,'injected event insertion failure'); END")
        self.conn.commit()
        self.conn.execute("BEGIN IMMEDIATE")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "injected event insertion failure"):
            self.conn.execute("UPDATE chatgpt_jobs SET status='succeeded' WHERE job_id='job-insert-failure'")
        self.conn.rollback()
        self.assertEqual(self.conn.execute("SELECT status FROM chatgpt_jobs WHERE job_id='job-insert-failure'").fetchone()[0], "running")
        self.assertEqual(self.conn.execute("SELECT terminal_version FROM chatgpt_jobs WHERE job_id='job-insert-failure'").fetchone()[0], 0)
        self.assertEqual(self.events_for("job-insert-failure"), [])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM event_deliveries").fetchone()[0], 0)

    def test_terminal_version_and_event_key_advance_for_distinct_transitions(self):
        self.transition("job-success", "failed", {"code": "FIRST"})
        self.conn.execute("UPDATE chatgpt_jobs SET status='queued' WHERE job_id='job-success'")
        self.conn.commit()
        self.conn.execute("UPDATE chatgpt_jobs SET status='running' WHERE job_id='job-success'")
        self.conn.commit()
        self.transition("job-success", "failed", {"code": "SECOND"})
        rows = self.events_for("job-success")
        self.assertEqual([row["event_key"] for row in rows], [
            "chatgpt.job.terminal:job-success:1", "chatgpt.job.terminal:job-success:2"
        ])
        self.assertEqual(self.conn.execute(
            "SELECT terminal_version FROM chatgpt_jobs WHERE job_id='job-success'"
        ).fetchone()[0], 2)


if __name__ == "__main__":
    unittest.main()
