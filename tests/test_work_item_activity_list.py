"""Read-only, independently scoped WorkItem activity listing tests."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import Mock

from src.session_ops.authority import (
    Principal,
    PrincipalRecord,
    SecureWorkItemStore,
    StaticPrincipalDirectory,
)
from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient
from src.session_ops.mcp_auth import AuthContext
from src.session_ops.mcp_events import MCPEventsStore
from src.session_ops.mcp_server import MCPToolService
from src.session_ops.work_items import GitHubIssueRef


class WorkItemActivityListTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.db = root / "session-ops.sqlite3"
        self.owner = Principal("tenant-a", "principal-a")
        self.other = Principal("tenant-a", "principal-b")
        self.store = SecureWorkItemStore(
            self.db,
            principal_directory=StaticPrincipalDirectory([
                PrincipalRecord("principal-a", "tenant-a"),
                PrincipalRecord("principal-b", "tenant-a"),
            ]),
        )
        self.store.initialize()
        self.events = MCPEventsStore(
            str(root / "events.sqlite3"),
            encryption_key=b"x" * 32,
        )
        self.client = ChatGPTDirectClient.__new__(ChatGPTDirectClient)
        self.client.database_path = root / "jobs.sqlite3"
        self.client._db_lock = __import__("threading").RLock()
        with self.client._connect() as db:
            db.execute("""
                CREATE TABLE chatgpt_jobs (
                    job_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    principal_id TEXT NOT NULL,
                    operation TEXT NOT NULL,
                    status TEXT NOT NULL,
                    conversation_id TEXT,
                    created_at TEXT NOT NULL,
                    started_at TEXT,
                    completed_at TEXT,
                    outcome_unknown INTEGER NOT NULL DEFAULT 0
                )
            """)
            db.execute("""
                CREATE INDEX idx_chatgpt_jobs_owner_created
                ON chatgpt_jobs(tenant_id, principal_id, created_at DESC, job_id DESC)
            """)
        self.service = MCPToolService(
            self.store, session_ops=self.client, events_store=self.events
        )

    def auth(self, principal=None, scopes=()):
        principal = principal or self.owner
        return AuthContext(
            principal, scopes, "issuer", principal.principal_id, "realm"
        )

    def create_item(self, principal=None, **kwargs):
        principal = principal or self.owner
        return self.store.create_work_item(
            principal, idempotency_key=str(uuid.uuid4()), **kwargs
        )

    def add_job(
        self, *, principal_id="principal-a", tenant_id="tenant-a",
        conversation_id="conversation-a", status="succeeded",
        age_days=0, outcome_unknown=0,
    ):
        from datetime import datetime, timedelta, timezone
        created = (
            datetime.now(timezone.utc) - timedelta(days=age_days)
        ).isoformat().replace("+00:00", "Z")
        job_id = "cgj_" + str(uuid.uuid4())
        with self.client._connect() as db:
            db.execute(
                """
                INSERT INTO chatgpt_jobs(
                    job_id, tenant_id, principal_id, operation, status,
                    conversation_id, created_at, outcome_unknown
                ) VALUES (?, ?, ?, 'session.send', ?, ?, ?, ?)
                """,
                (
                    job_id, tenant_id, principal_id, status,
                    conversation_id, created, outcome_unknown,
                ),
            )
        return job_id

    def call(self, scopes, arguments=None, principal=None):
        return self.service.dispatch(
            "work_item.activity.list", arguments or {},
            self.auth(principal, scopes),
        )

    def test_all_scopes_include_visible_work_items_and_local_jobs(self):
        item = self.create_item(
            issue_ref=GitHubIssueRef(
                "oahcom/chatgpt-session-ops",
                1,
                "https://github.com/oahcom/chatgpt-session-ops/issues/1",
            ),
            title="Activity",
            summary="Latest work",
        )
        self.events.register_github_pull_request(
            "oahcom/chatgpt-session-ops", 12, item.work_item_id
        )
        self.add_job(conversation_id="unlinked-conversation")
        self.add_job(conversation_id=None)
        scopes = (
            "session_ops.work_item.read",
            "session_ops.session.read",
            "session_ops.chatgpt.session.read",
        )
        result = self.call(scopes)
        self.assertTrue(result["ok"])
        data = result["data"]
        self.assertEqual(data["work_items"]["items"][0]["title"], "Activity")
        self.assertEqual(data["work_items"]["items"][0]["summary"], "Latest work")
        self.assertEqual(
            data["work_items"]["items"][0]["pr_bindings"][0][
                "pull_request_number"
            ],
            12,
        )
        self.assertTrue(data["sessions"]["available"])
        self.assertEqual(
            data["conversations"]["items"][0]["conversation_id"],
            "unlinked-conversation",
        )
        self.assertEqual(len(data["pending_conversation_jobs"]["items"]), 1)

    def test_pr_binding_limit_reports_omitted_rows(self):
        item = self.create_item()
        self.events.register_github_pull_request(
            "oahcom/chatgpt-session-ops", 12, item.work_item_id
        )
        self.events.register_github_pull_request(
            "oahcom/chatgpt-session-ops", 13, item.work_item_id
        )

        snapshot = self.events.list_work_item_pr_bindings(
            [item.work_item_id], max_rows=1
        )

        self.assertEqual(len(snapshot["bindings"][item.work_item_id]), 1)
        self.assertEqual(snapshot["omitted_count"], 1)

    def test_activity_truncated_when_pr_bindings_or_links_are_omitted(self):
        item = self.create_item()
        for omitted_field in ("pr_bindings", "links"):
            with self.subTest(omitted_field=omitted_field):
                work_snapshot = {
                    "items": [{"work_item_id": item.work_item_id}],
                    "links": [],
                    "assignments": [],
                    "omitted_count": 0,
                    "omitted_links": 1 if omitted_field == "links" else 0,
                    "omitted_assignments": 0,
                    "as_of": "2026-12-02T00:00:00Z",
                }
                self.store.list_activity = Mock(return_value=work_snapshot)
                self.events.list_work_item_pr_bindings = Mock(return_value={
                    "bindings": {item.work_item_id: []},
                    "omitted_count": 1 if omitted_field == "pr_bindings" else 0,
                })

                result = self.call((
                    "session_ops.work_item.read",
                    "session_ops.session.read",
                ))

                self.assertTrue(result["ok"])
                self.assertTrue(result["data"]["truncated"])
                self.assertEqual(
                    result["data"]["omitted_counts"][omitted_field], 1
                )

    def test_partial_scopes_report_unavailable_sections(self):
        result = self.call(("session_ops.work_item.read",))
        self.assertTrue(result["ok"])
        self.assertFalse(result["data"]["conversations"]["available"])
        self.assertEqual(
            result["data"]["conversations"]["reason"], "missing_scope"
        )
        self.assertEqual(
            result["data"]["conversations"]["required_scope"],
            "session_ops.chatgpt.session.read",
        )

    def test_zero_scopes_are_denied(self):
        result = self.call(())
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["code"], "PERMISSION_DENIED")

    def test_work_item_grant_does_not_expose_another_principals_jobs(self):
        item = self.create_item()
        self.store.grant(
            self.owner, item.work_item_id, "principal-b", "read",
            idempotency_key=str(uuid.uuid4()),
        )
        self.add_job(principal_id="principal-a")
        result = self.call(
            ("session_ops.work_item.read", "session_ops.chatgpt.session.read"),
            principal=self.other,
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["data"]["work_items"]["items"][0]["work_item_id"],
                         item.work_item_id)
        self.assertEqual(result["data"]["conversations"]["items"], [])

    def test_old_failed_outcome_unknown_job_is_included_and_unresolved(self):
        self.add_job(
            status="failed", age_days=14, outcome_unknown=1,
            conversation_id="uncertain",
        )
        result = self.client.list_activity_jobs(
            "tenant-a", "principal-a", recent_window_days=7
        )
        group = result["conversations"][0]
        self.assertEqual(group["total_job_count"], 1)
        self.assertEqual(group["unresolved_job_count"], 1)
        self.assertTrue(group["jobs"][0]["outcome_unknown"])

    def test_unresolved_job_is_retained_ahead_of_newer_terminal_jobs(self):
        for _ in range(3):
            self.add_job(status="succeeded", age_days=0)
        unresolved_job_id = self.add_job(
            status="failed", age_days=1, outcome_unknown=1,
        )

        result = self.client.list_activity_jobs(
            "tenant-a", "principal-a",
            max_jobs_per_conversation=2,
        )

        jobs = result["conversations"][0]["jobs"]
        self.assertEqual(len(jobs), 2)
        self.assertIn(unresolved_job_id, [job["job_id"] for job in jobs])
        unresolved = next(job for job in jobs if job["job_id"] == unresolved_job_id)
        self.assertTrue(unresolved["outcome_unknown"])

    def test_stale_hint_is_observation_only(self):
        job_id = self.add_job(status="running", age_days=1)
        result = self.client.list_activity_jobs("tenant-a", "principal-a")
        job = result["conversations"][0]["jobs"][0]
        self.assertTrue(job["stale_hint"])
        with self.client._connect() as db:
            status = db.execute(
                "SELECT status FROM chatgpt_jobs WHERE job_id=?", (job_id,)
            ).fetchone()["status"]
        self.assertEqual(status, "running")

    def test_truncation_and_omitted_counts_are_reported(self):
        for index in range(3):
            self.add_job(conversation_id="conversation-%d" % index)
        result = self.client.list_activity_jobs(
            "tenant-a", "principal-a",
            max_conversations=1, max_jobs_per_conversation=1,
        )
        self.assertTrue(result["truncated"])
        self.assertEqual(result["omitted_counts"]["conversations"], 2)
        self.assertEqual(
            sum(item["total_job_count"] for item in result["conversations"]), 1
        )
        self.assertEqual(result["omitted_counts"]["jobs"], 2)

    def test_activity_listing_never_calls_upstream_api(self):
        self.client._cli = Mock()
        self.client._cli.ChatGPTAPI.side_effect = AssertionError(
            "activity listing must not call upstream"
        )
        self.add_job()
        self.client.list_activity_jobs("tenant-a", "principal-a")
        self.client._cli.ChatGPTAPI.assert_not_called()


if __name__ == "__main__":
    unittest.main()
