import asyncio
import hashlib
import hmac
import json
import unittest

from scripts.run_mcp_server import DeploymentASGI
from src.session_ops.github_webhook_ingress import GitHubWebhookIngress


SECRET = b"test-secret"


class FakeEventsStore:
    def audit_github_webhook(self, *args):
        pass


class GitHubWebhookMountTests(unittest.TestCase):
    def setUp(self):
        self.app = DeploymentASGI(
            lambda *args: None,
            issuer="https://issuer.example",
            audience="https://example.test/so-mcp",
            github_webhook_ingress=GitHubWebhookIngress(
                FakeEventsStore(), SECRET
            ),
        )

    def request(self, signature=True):
        body = b"{}"
        headers = [
            (b"x-github-event", b"ping"),
            (b"x-github-delivery", b"delivery-1"),
        ]
        if signature:
            digest = hmac.new(SECRET, body, hashlib.sha256).hexdigest()
            headers.append(
                (b"x-hub-signature-256", b"sha256=" + digest.encode())
            )
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/webhooks/github",
            "headers": headers,
        }
        messages = []

        async def receive():
            return {
                "type": "http.request",
                "body": body,
                "more_body": False,
            }

        async def send(message):
            messages.append(message)

        async def invoke():
            await self.app(scope, receive, send)

        asyncio.run(invoke())
        start = next(m for m in messages if m["type"] == "http.response.start")
        response = next(m for m in messages if m["type"] == "http.response.body")
        return start["status"], json.loads(response["body"])

    def test_unsigned_request_is_rejected(self):
        status, _ = self.request(signature=False)
        self.assertEqual(status, 401)

    def test_signed_ping_is_ignored(self):
        status, body = self.request()
        self.assertEqual(status, 202)
        self.assertEqual(body, {"status": "ignored"})


if __name__ == "__main__":
    unittest.main()
