import asyncio
import hashlib
import hmac
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from src.session_ops.github_webhook_ingress import GitHubWebhookIngress
from src.session_ops.mcp_events import MCPEventsStore


SECRET = b"test-secret"
BODY = json.dumps({
    "action": "completed",
    "repository": {"full_name": "oahcom/ai-memory-adapter"},
    "check_suite": {
        "id": 101,
        "head_sha": "a" * 40,
        "conclusion": "success",
        "pull_requests": [{"number": 7}],
    },
}).encode()


class GitHubWebhookIngressTests(unittest.TestCase):
    def setUp(self):
        self.store = mock.Mock()
        self.store.resolve_github_work_item.return_value = "work-item-7"
        self.store.publish_github_event.return_value = True
        self.ingress = GitHubWebhookIngress(self.store, SECRET)

    def request(self, *, method="POST", path="/webhooks/github",
                body=BODY, event="check_suite", delivery="delivery-1",
                secret=SECRET):
        signature = hmac.new(secret, body, hashlib.sha256).hexdigest()
        scope = {
            "type": "http",
            "method": method,
            "path": path,
            "headers": [
                (b"x-github-event", event.encode()),
                (b"x-github-delivery", delivery.encode()),
                (b"x-hub-signature-256", b"sha256=" + signature.encode()),
            ],
        }
        messages = []

        async def receive():
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(message):
            messages.append(message)

        asyncio.run(self.ingress(scope, receive, send))
        start = next(m for m in messages if m["type"] == "http.response.start")
        response = next(m for m in messages if m["type"] == "http.response.body")
        return start["status"], json.loads(response["body"])

    def test_404_wrong_path(self):
        status, _ = self.request(path="/wrong")
        self.assertEqual(status, 404)

    def test_405_wrong_method(self):
        status, _ = self.request(method="GET")
        self.assertEqual(status, 405)

    def test_401_invalid_signature(self):
        status, _ = self.request(secret=b"wrong-secret")
        self.assertEqual(status, 401)

    def test_401_empty_configured_secret(self):
        ingress = GitHubWebhookIngress(self.store, b"")
        original = self.ingress
        self.ingress = ingress
        try:
            status, _ = self.request()
            self.assertEqual(status, 401)
        finally:
            self.ingress = original

    def test_202_ignored_event(self):
        status, body = self.request(event="issues")
        self.assertEqual(
            (status, body),
            (202, {"status": "ignored", "reason": "unsupported_event"}),
        )
        self.store.publish_github_event.assert_not_called()
        self.store.audit_github_webhook.assert_called_once_with(
            "delivery-1", "issues", "ignored", "unsupported_event"
        )

    def test_202_accepted(self):
        status, body = self.request()
        self.assertEqual((status, body), (202, {"status": "accepted"}))
        self.store.resolve_github_work_item.assert_called_once_with(
            "oahcom/ai-memory-adapter", 7
        )
        self.store.publish_github_event.assert_called_once()

    def test_202_duplicate(self):
        self.store.publish_github_event.return_value = False
        status, body = self.request()
        self.assertEqual((status, body), (202, {"status": "duplicate"}))

    def test_409_integrity_conflict(self):
        self.store.publish_github_event.side_effect = ValueError(
            "github_event_integrity_conflict"
        )
        status, _ = self.request()
        self.assertEqual(status, 409)

    def test_202_unbound_pull_request_ignored(self):
        self.store.resolve_github_work_item.side_effect = ValueError(
            "github_work_item_match_count:0"
        )
        status, body = self.request()
        self.assertEqual(
            (status, body),
            (202, {"status": "ignored", "reason": "unbound_pull_request"}),
        )
        self.store.publish_github_event.assert_not_called()
        self.store.audit_github_webhook.assert_called_once_with(
            "delivery-1", "check_suite", "ignored", "unbound_pull_request"
        )

    def test_409_ambiguous_work_item_match_count(self):
        self.store.resolve_github_work_item.side_effect = ValueError(
            "github_work_item_match_count:2"
        )
        status, body = self.request()
        self.assertEqual(status, 409)
        self.assertEqual(body["error"], "webhook_rejected")
        self.store.audit_github_webhook.assert_called_once_with(
            "delivery-1", "check_suite", "rejected", "github_work_item_match_count:2"
        )

    def test_202_non_target_actions_ignored(self):
        cases = [
            (
                "check_run",
                {
                    "action": "created",
                    "repository": {"full_name": "oahcom/chatgpt-session-ops"},
                    "check_run": {"id": 201, "conclusion": None, "pull_requests": []},
                },
            ),
            (
                "check_run",
                {
                    "action": "in_progress",
                    "repository": {"full_name": "oahcom/chatgpt-session-ops"},
                    "check_run": {"id": 202, "conclusion": None, "pull_requests": []},
                },
            ),
            (
                "check_suite",
                {
                    "action": "requested",
                    "repository": {"full_name": "oahcom/chatgpt-session-ops"},
                    "check_suite": {"id": 203, "pull_requests": []},
                },
            ),
            (
                "pull_request_review",
                {
                    "action": "edited",
                    "repository": {"full_name": "oahcom/chatgpt-session-ops"},
                    "pull_request": {"number": 7},
                    "review": {"id": 204},
                },
            ),
        ]
        for event_name, payload in cases:
            with self.subTest(event=event_name, action=payload["action"]):
                self.store.reset_mock()
                status, body = self.request(
                    event=event_name,
                    body=json.dumps(payload).encode(),
                )
                self.assertEqual(
                    (status, body),
                    (202, {"status": "ignored", "reason": "non_target_action"}),
                )
                self.store.publish_github_event.assert_not_called()
                self.store.audit_github_webhook.assert_called_once_with(
                    "delivery-1", event_name, "ignored", "non_target_action"
                )

    def test_202_empty_pull_requests_ignored(self):
        for event_name, key in (("check_run", "check_run"), ("check_suite", "check_suite")):
            with self.subTest(event=event_name):
                self.store.reset_mock()
                payload = {
                    "action": "completed",
                    "repository": {"full_name": "oahcom/chatgpt-session-ops"},
                    key: {
                        "id": 301,
                        "head_sha": "a" * 40,
                        "conclusion": "success",
                        "name": "ci",
                        "pull_requests": [],
                    },
                }
                status, body = self.request(
                    event=event_name,
                    body=json.dumps(payload).encode(),
                )
                self.assertEqual(
                    (status, body),
                    (202, {"status": "ignored", "reason": "no_pull_request"}),
                )
                self.store.publish_github_event.assert_not_called()
                self.store.audit_github_webhook.assert_called_once_with(
                    "delivery-1", event_name, "ignored", "no_pull_request"
                )

    def test_422_malformed_payloads_rejected(self):
        cases = [
            ("invalid_json", b"{not-json"),
            ("non_object_json", b"[1,2,3]"),
            ("missing_action", json.dumps({"repository": {"full_name": "o/r"}}).encode()),
            (
                "missing_repo_name",
                json.dumps({"action": "created", "repository": {}}).encode(),
            ),
            (
                "non_list_pull_requests",
                json.dumps(
                    {
                        "action": "completed",
                        "repository": {"full_name": "o/r"},
                        "check_suite": {"id": 1, "pull_requests": "bad"},
                    }
                ).encode(),
            ),
            (
                "multiple_pull_requests",
                json.dumps(
                    {
                        "action": "completed",
                        "repository": {"full_name": "o/r"},
                        "check_suite": {
                            "id": 1,
                            "head_sha": "a" * 40,
                            "conclusion": "success",
                            "pull_requests": [{"number": 1}, {"number": 2}],
                        },
                    }
                ).encode(),
            ),
        ]
        for label, raw in cases:
            with self.subTest(case=label):
                self.store.reset_mock()
                status, body = self.request(body=raw)
                self.assertEqual(status, 422)
                self.assertEqual(body["error"], "webhook_rejected")
                self.store.publish_github_event.assert_not_called()

    def test_422_empty_string_resolver_return(self):
        self.store.resolve_github_work_item.return_value = "   "
        status, body = self.request()
        self.assertEqual(status, 422)
        self.assertEqual(body["error"], "webhook_rejected")

    def test_422_missing_or_blank_event_header(self):
        signature = hmac.new(SECRET, BODY, hashlib.sha256).hexdigest()
        for headers in (
            [
                (b"x-github-delivery", b"delivery-no-event"),
                (b"x-hub-signature-256", b"sha256=" + signature.encode()),
            ],
            [
                (b"x-github-event", b"   "),
                (b"x-github-delivery", b"delivery-blank-event"),
                (b"x-hub-signature-256", b"sha256=" + signature.encode()),
            ],
        ):
            with self.subTest(headers=headers):
                self.store.reset_mock()
                scope = {
                    "type": "http",
                    "method": "POST",
                    "path": "/webhooks/github",
                    "headers": headers,
                }
                messages = []

                async def receive():
                    return {"type": "http.request", "body": BODY, "more_body": False}

                async def send(message):
                    messages.append(message)

                asyncio.run(self.ingress(scope, receive, send))
                start = next(m for m in messages if m["type"] == "http.response.start")
                resp = json.loads(
                    next(m for m in messages if m["type"] == "http.response.body")["body"]
                )
                self.assertEqual(start["status"], 422)
                self.assertEqual(resp["error"], "webhook_rejected")
                self.store.publish_github_event.assert_not_called()
                self.store.audit_github_webhook.assert_called_once()
                self.assertEqual(self.store.audit_github_webhook.call_args.args[2], "rejected")

    def test_sqlite_store_audits_ignored_and_conflict(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "events.sqlite3"
            store = MCPEventsStore(str(db_path), encryption_key=b"k" * 32)
            ingress = GitHubWebhookIngress(store, SECRET)
            original = self.ingress
            self.ingress = ingress
            try:
                status, body = self.request(delivery="del-unbound")
                self.assertEqual(
                    (status, body),
                    (202, {"status": "ignored", "reason": "unbound_pull_request"}),
                )
                # Insert two legacy ambiguous bindings directly to verify 409
                with sqlite3.connect(db_path) as conn:
                    conn.execute(
                        "DROP INDEX IF EXISTS ux_github_pr_binding_one_work_item"
                    )
                    conn.execute(
                        "INSERT INTO github_work_item_pr_bindings VALUES(?,?,?,?)",
                        ("oahcom/ai-memory-adapter", 7, "wi_11111111-1111-4111-8111-111111111111", 1.0),
                    )
                    conn.execute(
                        "INSERT INTO github_work_item_pr_bindings VALUES(?,?,?,?)",
                        ("oahcom/ai-memory-adapter", 7, "wi_22222222-2222-4222-8222-222222222222", 2.0),
                    )
                    conn.commit()
                status2, _ = self.request(delivery="del-conflict")
                self.assertEqual(status2, 409)

                # Replace with a single binding whose WorkItem has no owner row -> 409
                with sqlite3.connect(db_path) as conn:
                    conn.execute("DELETE FROM github_work_item_pr_bindings")
                    conn.execute(
                        "INSERT INTO github_work_item_pr_bindings VALUES(?,?,?,?)",
                        ("oahcom/ai-memory-adapter", 7, "wi_33333333-3333-4333-8333-333333333333", 3.0),
                    )
                    conn.commit()
                status3, _ = self.request(delivery="del-owner-missing")
                self.assertEqual(status3, 409)

                with sqlite3.connect(db_path) as conn:
                    conn.execute(
                        "CREATE TABLE work_item_owners ("
                        "work_item_id TEXT NOT NULL, "
                        "tenant_id TEXT NOT NULL, "
                        "owner_principal_id TEXT NOT NULL)"
                    )
                    conn.commit()
                status4, _ = self.request(delivery="del-owner-row-missing")
                self.assertEqual(status4, 409)

                with sqlite3.connect(db_path) as conn:
                    rows = conn.execute(
                        "SELECT delivery_id, event_name, outcome, reason "
                        "FROM github_webhook_audit ORDER BY created_at"
                    ).fetchall()
                self.assertEqual(
                    rows,
                    [
                        ("del-unbound", "check_suite", "ignored", "unbound_pull_request"),
                        ("del-conflict", "check_suite", "rejected", "github_work_item_match_count:2"),
                        ("del-owner-missing", "check_suite", "rejected", "WorkItem ownership authority is unavailable"),
                        ("del-owner-row-missing", "check_suite", "rejected", "WorkItem owner is missing or ambiguous"),
                    ],
                )
            finally:
                self.ingress = original


if __name__ == "__main__":
    unittest.main()
