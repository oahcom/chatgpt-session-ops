import asyncio
import hashlib
import hmac
import json
import tempfile
import unittest
from pathlib import Path

from scripts.run_mcp_server import (
    DeploymentASGI,
    _load_github_webhook_secret,
)
from src.session_ops.github_webhook_ingress import GitHubWebhookIngress


SECRET = b"test-secret"
MAX_BODY_SIZE = 256 * 1024


class FakeEventsStore:
    def __init__(self):
        self.audit_calls = []

    def audit_github_webhook(self, *args):
        self.audit_calls.append(args)


class GitHubWebhookMountTests(unittest.TestCase):
    def setUp(self):
        self.events_store = FakeEventsStore()
        self.inner_calls = []

        async def inner(scope, receive, send):
            self.inner_calls.append(scope)
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"content-type", b"text/plain")],
                }
            )
            await send(
                {
                    "type": "http.response.body",
                    "body": b"inner",
                }
            )

        self.inner = inner
        self.ingress = GitHubWebhookIngress(
            self.events_store,
            SECRET,
        )
        self.app = DeploymentASGI(
            inner,
            issuer="https://issuer.example",
            audience="https://example.test/so-mcp",
            github_webhook_ingress=self.ingress,
        )

    @staticmethod
    def signature(body):
        digest = hmac.new(
            SECRET,
            body,
            hashlib.sha256,
        ).hexdigest()
        return f"sha256={digest}".encode()

    @staticmethod
    def make_scope(path="/webhooks/github", method="POST", headers=None):
        return {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method,
            "scheme": "https",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "root_path": "",
            "headers": list((headers or {}).items()),
            "server": ("example.test", 443),
            "client": ("127.0.0.1", 12345),
        }

    @staticmethod
    def make_receive(chunks):
        messages = [
            {
                "type": "http.request",
                "body": chunk,
                "more_body": index < len(chunks) - 1,
            }
            for index, chunk in enumerate(chunks)
        ]

        if not messages:
            messages = [
                {
                    "type": "http.request",
                    "body": b"",
                    "more_body": False,
                }
            ]

        async def receive():
            if messages:
                return messages.pop(0)
            return {"type": "http.disconnect"}

        return receive

    def run_request(self, path="/webhooks/github", method="POST",
                    body=b"", headers=None, chunks=None):
        messages = []

        async def send(message):
            messages.append(message)

        if chunks is None:
            chunks = [body]

        scope = self.make_scope(
            path=path,
            method=method,
            headers=headers,
        )

        asyncio.run(
            self.app(
                scope,
                self.make_receive(chunks),
                send,
            )
        )

        status = next(
            message["status"]
            for message in messages
            if message["type"] == "http.response.start"
        )
        response_body = b"".join(
            message.get("body", b"")
            for message in messages
            if message["type"] == "http.response.body"
        )

        return status, response_body

    def test_missing_hmac_returns_401(self):
        status, _ = self.run_request(
            body=b'{"zen":"hello"}',
            headers={
                b"content-type": b"application/json",
                b"content-length": b"15",
            },
        )

        self.assertEqual(status, 401)
        self.assertEqual(self.inner_calls, [])
        self.assertEqual(
            self.events_store.audit_calls,
            [(None, None, "rejected", "missing or malformed X-Hub-Signature-256")],
        )

    def test_invalid_hmac_returns_401(self):
        body = b'{"zen":"hello"}'

        status, _ = self.run_request(
            body=body,
            headers={
                b"content-type": b"application/json",
                b"x-hub-signature-256": b"sha256=" + b"0" * 64,
            },
        )

        self.assertEqual(status, 401)
        self.assertEqual(self.inner_calls, [])
        self.assertEqual(
            self.events_store.audit_calls,
            [(None, None, "rejected", "webhook signature mismatch")],
        )

    def test_signed_ping_returns_202_ignored(self):
        body = json.dumps(
            {"zen": "Keep it logically awesome."}
        ).encode()

        status, response_body = self.run_request(
            body=body,
            headers={
                b"content-type": b"application/json",
                b"x-hub-signature-256": self.signature(body),
                b"x-github-event": b"ping",
                b"x-github-delivery": b"delivery-1",
            },
        )

        self.assertEqual(status, 202)
        self.assertEqual(
            json.loads(response_body),
            {"status": "ignored", "reason": "unsupported_event"},
        )
        self.assertEqual(self.inner_calls, [])

    def test_get_webhook_returns_405(self):
        status, _ = self.run_request(
            method="GET",
        )

        self.assertEqual(status, 405)
        self.assertEqual(self.inner_calls, [])

    def test_oversized_chunked_body_returns_413(self):
        body = b"x" * (MAX_BODY_SIZE + 1)
        first = body[:100 * 1024]
        second = body[100 * 1024:200 * 1024]
        third = body[200 * 1024:]

        status, _ = self.run_request(
            body=body,
            chunks=[first, second, third],
            headers={
                b"content-type": b"application/json",
                b"x-hub-signature-256": self.signature(body),
            },
        )

        self.assertEqual(status, 413)
        self.assertEqual(self.inner_calls, [])

    def test_so_mcp_path_reaches_inner(self):
        status, response_body = self.run_request(
            path="/so-mcp",
            method="POST",
            body=b"",
        )

        self.assertEqual(status, 200)
        self.assertEqual(response_body, b"inner")
        self.assertEqual(len(self.inner_calls), 1)
        self.assertEqual(
            self.inner_calls[0]["path"],
            "/so-mcp",
        )

    def test_webhook_trailing_slash_reaches_inner(self):
        status, response_body = self.run_request(
            path="/webhooks/github/",
            method="POST",
            body=b"",
        )

        self.assertEqual(status, 200)
        self.assertEqual(response_body, b"inner")
        self.assertEqual(len(self.inner_calls), 1)
        self.assertEqual(
            self.inner_calls[0]["path"],
            "/webhooks/github/",
        )

    def test_missing_secret_file_raises_runtime_error(self):
        with tempfile.TemporaryDirectory() as directory:
            missing_file = str(
                Path(directory) / "missing-secret"
            )

            with self.assertRaisesRegex(
                RuntimeError,
                "Failed to read SO_MCP_GITHUB_WEBHOOK_SECRET_FILE",
            ):
                _load_github_webhook_secret(missing_file)

    def test_empty_and_whitespace_secret_files_raise_runtime_error(self):
        with tempfile.TemporaryDirectory() as directory:
            for name, contents in (
                ("empty", b""),
                ("whitespace", b" \t\r\n "),
            ):
                with self.subTest(name=name):
                    secret_file = Path(directory) / name
                    secret_file.write_bytes(contents)

                    with self.assertRaisesRegex(
                        RuntimeError,
                        "SO_MCP_GITHUB_WEBHOOK_SECRET_FILE must not be empty",
                    ):
                        _load_github_webhook_secret(str(secret_file))

    def test_valid_secret_file_returns_stripped_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            secret_file = Path(directory) / "secret"
            secret_file.write_bytes(
                b" \tgithub-webhook-secret\r\n "
            )

            self.assertEqual(
                _load_github_webhook_secret(str(secret_file)),
                b"github-webhook-secret",
            )


if __name__ == "__main__":
    unittest.main()
