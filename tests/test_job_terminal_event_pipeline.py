import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from src.session_ops.mcp_events import MCPEventsStore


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
             ("job-insert-failure", "tenant", "owner")],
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

    def test_succeeded_emits_one_completed_event(self):
        self.transition("job-success", "succeeded")
        rows = self.events_for("job-success")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "chatgpt.job.completed")
        self.assertEqual(json.loads(rows[0]["data_json"])["status"], "succeeded")

    def test_failed_emits_failed_not_completed(self):
        self.transition("job-failed", "failed", {"code": "REMOTE_ERROR"})
        rows = self.events_for("job-failed")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "chatgpt.job.failed")

    def test_cancelled_emits_distinct_cancelled_event_without_new_job_status(self):
        self.transition("job-cancelled", "failed", {"code": "CANCELLED"})
        rows = self.events_for("job-cancelled")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "chatgpt.job.cancelled")
        self.assertEqual(json.loads(rows[0]["data_json"])["status"], "cancelled")
        status = self.conn.execute("SELECT status FROM chatgpt_jobs WHERE job_id='job-cancelled'").fetchone()[0]
        self.assertEqual(status, "failed")

    def test_repeated_terminal_observation_does_not_duplicate(self):
        self.transition("job-success", "succeeded")
        self.transition("job-success", "succeeded")
        self.assertEqual(len(self.events_for("job-success")), 1)

    def test_terminal_transition_rollback_removes_event(self):
        self.conn.execute("BEGIN IMMEDIATE")
        self.conn.execute("UPDATE chatgpt_jobs SET status='succeeded' WHERE job_id='job-rollback'")
        self.conn.rollback()
        self.assertEqual(self.conn.execute("SELECT status FROM chatgpt_jobs WHERE job_id='job-rollback'").fetchone()[0], "running")
        self.assertEqual(self.events_for("job-rollback"), [])

    def test_event_insertion_failure_rolls_back_job_transition(self):
        self.conn.execute("CREATE TRIGGER reject_job_terminal_event BEFORE INSERT ON event_outbox "
                          "WHEN NEW.event_key LIKE 'chatgpt.job.terminal:%' "
                          "BEGIN SELECT RAISE(ABORT,'injected event insertion failure'); END")
        self.conn.commit()
        self.conn.execute("BEGIN IMMEDIATE")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "injected event insertion failure"):
            self.conn.execute("UPDATE chatgpt_jobs SET status='succeeded' WHERE job_id='job-insert-failure'")
        self.conn.rollback()
        self.assertEqual(self.conn.execute("SELECT status FROM chatgpt_jobs WHERE job_id='job-insert-failure'").fetchone()[0], "running")
        self.assertEqual(self.events_for("job-insert-failure"), [])

    def test_terminal_version_and_event_key_advance_for_distinct_transitions(self):
        self.transition("job-success", "failed", {"code": "FIRST"})
        self.transition("job-success", "succeeded")
        rows = self.events_for("job-success")
        self.assertEqual([row["event_key"] for row in rows], [
            "chatgpt.job.terminal:job-success:1", "chatgpt.job.terminal:job-success:2"
        ])
        self.assertEqual(self.conn.execute(
            "SELECT terminal_version FROM chatgpt_jobs WHERE job_id='job-success'"
        ).fetchone()[0], 2)


if __name__ == "__main__":
    unittest.main()
