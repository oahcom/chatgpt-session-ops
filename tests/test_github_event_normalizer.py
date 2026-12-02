from __future__ import annotations

import hashlib
import hmac
import json
import unittest

from src.session_ops.github_event_normalizer import (
    WebhookError,
    normalize_github_webhook,
    parse_and_normalize_github_webhook,
    verify_signature,
)


REPO = {"full_name": "oahcom/ai-memory-adapter"}


def resolver(repository: str, number: int) -> str:
    if repository == "oahcom/ai-memory-adapter" and number == 129:
        return "AID-2026-129"
    raise LookupError("no authoritative WorkItem mapping")


class GitHubWebhookNormalizerTests(unittest.TestCase):
    def test_check_suite_completed(self) -> None:
        result = normalize_github_webhook(
            "check_suite",
            {
                "action": "completed",
                "repository": REPO,
                "check_suite": {
                    "id": 501,
                    "head_sha": "a" * 40,
                    "conclusion": "success",
                    "pull_requests": [{"number": 129}],
                },
            },
            "delivery-check-suite-1",
            resolve_work_item=resolver,
        )
        self.assertEqual(result["event_type"], "pr.check_completed")
        self.assertEqual(result["source_event_type"], "check_suite.completed")
        self.assertEqual(result["work_item_id"], "AID-2026-129")
        self.assertEqual(
            result["idempotency_key"],
            hashlib.sha256(
                b"github:check_suite:501:completed"
            ).hexdigest(),
        )

    def test_check_run_completed(self) -> None:
        result = normalize_github_webhook(
            "check_run",
            {
                "action": "completed",
                "repository": REPO,
                "check_run": {
                    "id": 502,
                    "head_sha": "b" * 40,
                    "conclusion": "failure",
                    "name": "test",
                    "pull_requests": [{"number": 129}],
                },
            },
            "delivery-check-run-1",
            resolve_work_item=resolver,
        )
        self.assertEqual(result["event_type"], "pr.check_completed")
        self.assertEqual(result["provider_kind"], "check_run")
        self.assertEqual(result["source_event_type"], "check_run.completed")
        self.assertEqual(result["provider_id"], 502)

    def test_review_submitted(self) -> None:
        result = normalize_github_webhook(
            "pull_request_review",
            {
                "action": "submitted",
                "repository": REPO,
                "pull_request": {"number": 129},
                "review": {
                    "id": 700,
                    "state": "approved",
                    "commit_id": "c" * 40,
                },
            },
            "delivery-review-1",
            resolve_work_item=resolver,
        )
        self.assertEqual(result["event_type"], "review.submitted")
        self.assertEqual(result["source_event_type"], "review.completed")
        self.assertEqual(result["provider_id"], 700)

    def test_hmac_signature(self) -> None:
        secret = b"test-webhook-secret"
        body = b'{"action":"completed"}'
        signature = hmac.new(secret, body, hashlib.sha256).hexdigest()
        verify_signature(secret, body, "sha256=" + signature)

    def test_bad_hmac_rejected(self) -> None:
        with self.assertRaises(WebhookError):
            verify_signature(b"secret", b"{}", "sha256=" + ("0" * 64))

    def test_unmapped_work_item_rejected(self) -> None:
        payload = {
            "action": "completed",
            "repository": REPO,
            "check_suite": {
                "id": 501,
                "head_sha": "a" * 40,
                "conclusion": "success",
                "pull_requests": [{"number": 130}],
            },
        }
        with self.assertRaises(LookupError):
            normalize_github_webhook(
                "check_suite",
                payload,
                "delivery-unmapped",
                resolve_work_item=resolver,
            )

    def test_multiple_pull_requests_rejected(self) -> None:
        payload = {
            "action": "completed",
            "repository": REPO,
            "check_suite": {
                "id": 501,
                "head_sha": "a" * 40,
                "conclusion": "success",
                "pull_requests": [{"number": 129}, {"number": 130}],
            },
        }
        with self.assertRaises(WebhookError):
            normalize_github_webhook(
                "check_suite",
                payload,
                "delivery-ambiguous",
                resolve_work_item=resolver,
            )

    def test_non_terminal_action_rejected(self) -> None:
        with self.assertRaises(WebhookError):
            normalize_github_webhook(
                "check_suite",
                {
                    "action": "requested",
                    "repository": REPO,
                    "check_suite": {"id": 501},
                },
                "delivery-requested",
                resolve_work_item=resolver,
            )

    def test_parse_verify_and_normalize(self) -> None:
        secret = b"webhook-secret"
        payload = {
            "action": "submitted",
            "repository": REPO,
            "pull_request": {"number": 129},
            "review": {
                "id": 701,
                "state": "commented",
                "commit_id": "d" * 40,
            },
        }
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        signature = hmac.new(secret, body, hashlib.sha256).hexdigest()
        result = parse_and_normalize_github_webhook(
            body,
            secret=secret,
            signature_header="sha256=" + signature,
            event_name="pull_request_review",
            delivery_id="delivery-parse-1",
            resolve_work_item=resolver,
        )
        self.assertEqual(result["event_type"], "review.submitted")

    def test_unsupported_event_rejected(self) -> None:
        with self.assertRaises(WebhookError):
            normalize_github_webhook(
                "issues",
                {},
                "delivery-unsupported",
                resolve_work_item=resolver,
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
