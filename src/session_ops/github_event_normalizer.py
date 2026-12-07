"""Pure GitHub webhook normalization for the session-wakeup ingress contract.

This module deliberately does not write SQLite, create subscriptions, or send
session wakeups. Production ingress must call it only after receiving the raw
request body and must persist the returned identity in the event outbox.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from typing import Any, Callable, Mapping

_MATCH_COUNT_RE = re.compile(r"github_work_item_match_count:([0-9]+)")


class WebhookError(ValueError):
    """A GitHub webhook could not be safely normalized."""


class WebhookConflict(WebhookError):
    """A GitHub webhook collided with ambiguous or conflicting state."""


class WebhookIgnored(Exception):
    """A valid GitHub webhook is outside the target WorkItem routing scope."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def verify_signature(secret: bytes, body: bytes, signature_header: str) -> None:
    if not isinstance(secret, bytes) or not secret:
        raise WebhookError("webhook secret is required")
    if not isinstance(body, bytes):
        raise WebhookError("webhook body must be bytes")
    if (
        not isinstance(signature_header, str)
        or not signature_header.startswith("sha256=")
    ):
        raise WebhookError("missing or malformed X-Hub-Signature-256")

    supplied = signature_header[7:]
    if len(supplied) != 64:
        raise WebhookError("invalid webhook signature length")
    try:
        int(supplied, 16)
    except ValueError as exc:
        raise WebhookError("webhook signature is not hexadecimal") from exc

    expected = hmac.new(secret, body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, supplied.lower()):
        raise WebhookError("webhook signature mismatch")


def _required_text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise WebhookError(f"{field} is required")
    return value


def _required_positive_int(value: Any, field: str) -> int:
    if type(value) is not int or value <= 0:
        raise WebhookError(f"{field} must be a positive integer")
    return value


def _pull_request_identity(
    repository: Mapping[str, Any],
    pull_request: Mapping[str, Any],
) -> tuple[str, int]:
    repo = _required_text(repository.get("full_name"), "repository.full_name")
    number = _required_positive_int(
        pull_request.get("number"), "pull_request.number"
    )
    return repo, number


def _single_pull_request(
    values: Any,
    repository: Mapping[str, Any],
) -> Mapping[str, Any]:
    if not isinstance(values, list):
        raise WebhookError("pull_requests must be a list")
    if len(values) == 0:
        raise WebhookIgnored("no_pull_request")
    if len(values) != 1:
        raise WebhookError(
            "event must identify exactly one pull request for WorkItem routing"
        )
    pr = values[0]
    if not isinstance(pr, Mapping):
        raise WebhookError("pull request entry must be an object")
    _pull_request_identity(repository, pr)
    return pr


def _canonical_hash(identity: str) -> str:
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def normalize_github_webhook(
    event_name: str,
    payload: Mapping[str, Any],
    delivery_id: str,
    *,
    resolve_work_item: Callable[[str, int], str | None],
) -> dict[str, Any]:
    """Normalize one supported webhook; resolver must return one WorkItem ID.

    `delivery_id` is retained for audit. The durable idempotency key is based
    on the provider object identity, so redelivery and duplicate delivery
    attempts converge on the same event identity.
    """
    if not isinstance(payload, Mapping):
        raise WebhookError("webhook payload must be an object")
    delivery_id = _required_text(delivery_id, "X-GitHub-Delivery")
    if not callable(resolve_work_item):
        raise WebhookError("authoritative WorkItem resolver is required")

    if event_name not in {"check_suite", "check_run", "pull_request_review"}:
        raise WebhookError(f"unsupported GitHub webhook event: {event_name}")

    repository = payload.get("repository")
    if not isinstance(repository, Mapping):
        raise WebhookError("repository object is required")
    repository_name = _required_text(
        repository.get("full_name"), "repository.full_name"
    )
    action = _required_text(payload.get("action"), "action")

    provider_kind: str
    provider_id: int
    source_event_type: str
    normalized_event_type: str
    metadata: dict[str, Any]

    if event_name == "check_suite":
        suite = payload.get("check_suite")
        if not isinstance(suite, Mapping):
            raise WebhookError("check_suite object is required")
        provider_kind = "check_suite"
        provider_id = _required_positive_int(suite.get("id"), "check_suite.id")
        if action != "completed":
            raise WebhookIgnored("non_target_action")
        prs = suite.get("pull_requests")
        pr = _single_pull_request(prs, repository)
        source_event_type = "check_suite.completed"
        normalized_event_type = "pr.check_completed"
        metadata = {
            "head_sha": _required_text(suite.get("head_sha"), "check_suite.head_sha"),
            "conclusion": _required_text(
                suite.get("conclusion"), "check_suite.conclusion"
            ),
            "pull_request_number": pr["number"],
        }

    elif event_name == "check_run":
        check_run = payload.get("check_run")
        if not isinstance(check_run, Mapping):
            raise WebhookError("check_run object is required")
        provider_kind = "check_run"
        provider_id = _required_positive_int(check_run.get("id"), "check_run.id")
        if action != "completed":
            raise WebhookIgnored("non_target_action")
        prs = check_run.get("pull_requests")
        pr = _single_pull_request(prs, repository)
        source_event_type = "check_run.completed"
        normalized_event_type = "pr.check_completed"
        metadata = {
            "head_sha": _required_text(check_run.get("head_sha"), "check_run.head_sha"),
            "conclusion": _required_text(
                check_run.get("conclusion"), "check_run.conclusion"
            ),
            "pull_request_number": pr["number"],
            "check_run_name": _required_text(check_run.get("name"), "check_run.name"),
        }

    elif event_name == "pull_request_review":
        review = payload.get("review")
        pull_request = payload.get("pull_request")
        if not isinstance(review, Mapping) or not isinstance(pull_request, Mapping):
            raise WebhookError("review and pull_request objects are required")
        provider_kind = "pull_request_review"
        provider_id = _required_positive_int(review.get("id"), "review.id")
        _pull_request_identity(repository, pull_request)
        if action != "submitted":
            raise WebhookIgnored("non_target_action")
        source_event_type = "review.completed"
        normalized_event_type = "review.submitted"
        metadata = {
            "pull_request_number": pull_request["number"],
            "review_state": _required_text(review.get("state"), "review.state"),
            "commit_id": _required_text(review.get("commit_id"), "review.commit_id"),
        }

    pr_number = metadata["pull_request_number"]
    try:
        work_item_id = resolve_work_item(repository_name, pr_number)
    except ValueError as exc:
        match = _MATCH_COUNT_RE.fullmatch(str(exc))
        if match is not None:
            match_count = int(match.group(1))
            if match_count == 0:
                raise WebhookIgnored("unbound_pull_request") from exc
            if match_count > 1:
                raise WebhookConflict(str(exc)) from exc
        raise
    if work_item_id is None:
        raise WebhookIgnored("unbound_pull_request")
    work_item_id = _required_text(work_item_id, "resolved work_item_id")

    identity_action = "submitted" if provider_kind == "pull_request_review" else "completed"
    identity = f"github:{provider_kind}:{provider_id}:{identity_action}"
    return {
        "schema_version": 1,
        "delivery_id": delivery_id,
        "repository": repository_name,
        "pull_request_number": pr_number,
        "work_item_id": work_item_id,
        "source_event_type": source_event_type,
        "event_type": normalized_event_type,
        "provider_kind": provider_kind,
        "provider_id": provider_id,
        "idempotency_key": _canonical_hash(identity),
        "metadata": metadata,
    }


def parse_and_normalize_github_webhook(
    body: bytes,
    *,
    secret: bytes,
    signature_header: str,
    event_name: str,
    delivery_id: str,
    resolve_work_item: Callable[[str, int], str | None],
) -> dict[str, Any]:
    verify_signature(secret, body, signature_header)
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WebhookError("webhook body must be UTF-8 JSON") from exc
    if not isinstance(payload, dict):
        raise WebhookError("webhook JSON root must be an object")
    return normalize_github_webhook(
        event_name,
        payload,
        delivery_id,
        resolve_work_item=resolve_work_item,
    )
