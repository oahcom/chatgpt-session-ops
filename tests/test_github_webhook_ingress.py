import asyncio
import hashlib
import hmac
import json
import unittest
from unittest import mock

from src.session_ops.github_webhook_ingress import GitHubWebhookIngress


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
        self.assertEqual((status, body), (202, {"status": "ignored"}))
        self.store.publish_github_event.assert_not_called()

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

    def test_422_zero_matches(self):
        self.store.resolve_github_work_item.side_effect = ValueError(
            "github_work_item_match_count:0"
        )
        status, _ = self.request()
        self.assertEqual(status, 422)


if __name__ == "__main__":
    unittest.main()
