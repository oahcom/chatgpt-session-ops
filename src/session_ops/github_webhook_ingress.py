"""Authenticated GitHub webhook ASGI ingress; independent of MCP dispatcher startup."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
from typing import Any

from src.session_ops.events_store.transport_types import EventStoreConflictError
from src.session_ops.github_event_normalizer import (
    WebhookConflict,
    WebhookError,
    WebhookIgnored,
    normalize_github_webhook,
    verify_signature,
)

logger = logging.getLogger(__name__)
MAX_GITHUB_WEBHOOK_BYTES = 256 * 1024
SUPPORTED_EVENTS = {"check_suite", "check_run", "pull_request_review"}
KNOWN_GITHUB_EVENTS = frozenset({
    "branch_protection_rule", "check_run", "check_suite", "code_scanning_alert",
    "commit_comment", "create", "delete", "dependabot_alert", "deploy_key",
    "deployment", "deployment_protection_rule", "deployment_review", "deployment_status",
    "discussion", "discussion_comment", "custom_property_values",
    "fork", "github_app_authorization", "gollum", "installation",
    "installation_repositories", "issue_comment", "issues", "label",
    "marketplace_purchase", "member", "membership", "merge_group", "milestone",
    "org_block", "organization", "package", "page_build", "ping", "project",
    "project_card", "project_column", "projects_v2_item", "projects_v2_status_update",
    "public", "pull_request",
    "pull_request_review", "pull_request_review_comment", "pull_request_review_thread",
    "push", "registry_package", "release", "repository", "repository_advisory",
    "repository_dispatch", "repository_import", "repository_vulnerability_alert",
    "secret_scanning_alert", "secret_scanning_alert_location", "security_advisory",
    "sponsorship", "star", "status", "team", "team_add", "watch",
    "workflow_dispatch", "workflow_job", "workflow_run",
})
_DELIVERY_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\Z"
)
_ALLOWED_CONFLICT_CATEGORIES = frozenset({
    "ambiguous_work_item",
    "ownership_conflict",
    "integrity_conflict",
})


def _safe_log_delivery_id(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        return "missing"
    return value if _DELIVERY_UUID_RE.fullmatch(value) else "invalid_delivery_id"


def _safe_log_event_name(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        return "missing"
    return value if value in KNOWN_GITHUB_EVENTS else "unrecognized_event"


def _safe_audit_header(value: Any, sanitized: str) -> str | None:
    return None if value is None or (isinstance(value, str) and not value.strip()) else sanitized


def _classify_422_category(exc: Exception) -> str:
    if isinstance(exc, (UnicodeError, json.JSONDecodeError)):
        return "invalid_json"
    if isinstance(exc, ValueError) and str(exc) == "github_work_item_match_count:0":
        return "unbound_pull_request"
    return "invalid_payload"


class GitHubWebhookIngress:
    """ASGI endpoint for signed GitHub webhooks."""

    def __init__(self, events_store: Any, secret: bytes, *, path: str = "/webhooks/github") -> None:
        self.events_store = events_store
        self.secret = secret
        self.path = path
        if not isinstance(secret, bytes) or not secret:
            # Keep construction possible for deployment wiring, but fail closed
            # on every request until an explicit secret is configured.
            self.secret = b""

    async def _respond(self, send: Any, status: int, body: dict[str, Any]) -> None:
        raw = json.dumps(body, separators=(",", ":")).encode("utf-8")
        await send({"type": "http.response.start", "status": status, "headers": [
            (b"content-type", b"application/json"), (b"content-length", str(len(raw)).encode("ascii")),
            (b"cache-control", b"no-store"),
        ]})
        await send({"type": "http.response.body", "body": raw})

    @staticmethod
    def _log_rejected(
        *, status: int, category: str, event_name: Any, delivery_id: Any
    ) -> None:
        logger.warning(
            "github_webhook_rejected status=%d category=%s event_name=%s delivery_id=%s",
            status,
            category,
            _safe_log_event_name(event_name),
            _safe_log_delivery_id(delivery_id),
        )

    @staticmethod
    def _is_sqlite_lock_error(exc: BaseException) -> bool:
        if not isinstance(exc, sqlite3.OperationalError):
            return False
        msg = str(exc).lower()
        return "locked" in msg or "busy" in msg

    async def _audit_webhook(
        self, delivery_id: Any, event_name: Any, outcome: str, reason: str
    ) -> None:
        safe_delivery = _safe_audit_header(delivery_id, _safe_log_delivery_id(delivery_id))
        safe_event = _safe_audit_header(event_name, _safe_log_event_name(event_name))
        try:
            await asyncio.to_thread(
                self.events_store.audit_github_webhook,
                safe_delivery,
                safe_event,
                outcome,
                reason,
            )
        except sqlite3.OperationalError as exc:
            if not self._is_sqlite_lock_error(exc):
                raise
            logger.warning(
                "github_webhook_audit_deferred outcome=%s event_name=%s delivery_id=%s error=%s",
                outcome,
                _safe_log_event_name(event_name),
                _safe_log_delivery_id(delivery_id),
                exc,
            )

    def _normalize_and_publish(
        self, event_name: str, payload: dict[str, Any], delivery_id: str
    ) -> bool:
        normalized = normalize_github_webhook(
            event_name,
            payload,
            delivery_id,
            resolve_work_item=self.events_store.resolve_github_work_item,
        )
        return self.events_store.publish_github_event(normalized)

    async def _read_request_body(self, receive: Any, send: Any) -> bytes | None:
        body = bytearray()
        while True:
            message = await receive()
            if message.get("type") == "http.disconnect":
                return None
            if message.get("type") != "http.request":
                continue
            body.extend(message.get("body", b""))
            if len(body) > MAX_GITHUB_WEBHOOK_BYTES:
                await self._respond(send, 413, {"error": "payload_too_large"})
                return None
            if not message.get("more_body", False):
                return bytes(body)

    async def _process_signed_webhook(
        self, delivery_id: Any, event_name: str, raw_body: bytes, send: Any
    ) -> None:
        try:
            payload = json.loads(raw_body.decode("utf-8"))
            if not isinstance(payload, dict):
                raise WebhookError("webhook JSON root must be an object")
            created = await asyncio.to_thread(
                self._normalize_and_publish, event_name, payload, delivery_id or ""
            )
        except sqlite3.OperationalError as exc:
            if not self._is_sqlite_lock_error(exc):
                raise
            logger.warning(
                "github_webhook_storage_busy event_name=%s delivery_id=%s error=%s",
                _safe_log_event_name(event_name),
                _safe_log_delivery_id(delivery_id),
                exc,
            )
            await self._respond(send, 503, {"error": "temporarily_unavailable"})
            return
        except WebhookIgnored as exc:
            await self._audit_webhook(delivery_id, event_name, "ignored", exc.reason)
            await self._respond(send, 202, {"status": "ignored", "reason": exc.reason})
            return
        except (EventStoreConflictError, WebhookConflict) as exc:
            reason = str(exc)
            raw_category = (
                exc.category
                if isinstance(exc, EventStoreConflictError)
                else "ambiguous_work_item"
            )
            category = (
                raw_category
                if raw_category in _ALLOWED_CONFLICT_CATEGORIES
                else "integrity_conflict"
            )
            self._log_rejected(
                status=409,
                category=category,
                event_name=event_name,
                delivery_id=delivery_id,
            )
            await self._audit_webhook(delivery_id, event_name, "rejected", reason)
            await self._respond(send, 409, {"error": "webhook_rejected", "reason": reason[:160]})
            return
        except (WebhookError, ValueError, UnicodeError, json.JSONDecodeError) as exc:
            reason = str(exc)
            self._log_rejected(
                status=422,
                category=_classify_422_category(exc),
                event_name=event_name,
                delivery_id=delivery_id,
            )
            await self._audit_webhook(delivery_id, event_name, "rejected", reason)
            await self._respond(send, 422, {"error": "webhook_rejected", "reason": reason[:160]})
            return
        await self._audit_webhook(
            delivery_id,
            event_name,
            "accepted",
            "published" if created else "idempotent_replay",
        )
        await self._respond(send, 202, {"status": "accepted" if created else "duplicate"})

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope.get("type") != "http" or scope.get("path") != self.path:
            await self._respond(send, 404, {"error": "not_found"})
            return
        if scope.get("method") != "POST":
            await self._respond(send, 405, {"error": "method_not_allowed"})
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", ())}
        raw_body = await self._read_request_body(receive, send)
        if raw_body is None:
            return
        delivery_id = headers.get("x-github-delivery")
        event_name = headers.get("x-github-event")
        try:
            # This is deliberately the first content-dependent operation.
            verify_signature(self.secret, raw_body, headers.get("x-hub-signature-256", ""))
        except WebhookError as exc:
            self._log_rejected(
                status=401,
                category="signature_rejected",
                event_name=event_name,
                delivery_id=delivery_id,
            )
            await self._audit_webhook(delivery_id, event_name, "rejected", str(exc))
            await self._respond(send, 401, {"error": "signature_rejected"})
            return
        if not isinstance(event_name, str) or not event_name.strip():
            reason = "X-GitHub-Event is required"
            self._log_rejected(
                status=422,
                category="missing_event_header",
                event_name=event_name,
                delivery_id=delivery_id,
            )
            await self._audit_webhook(delivery_id, event_name, "rejected", reason)
            await self._respond(send, 422, {"error": "webhook_rejected", "reason": reason})
            return
        if event_name not in SUPPORTED_EVENTS:
            await self._audit_webhook(delivery_id, event_name, "ignored", "unsupported_event")
            await self._respond(send, 202, {"status": "ignored", "reason": "unsupported_event"})
            return
        await self._process_signed_webhook(delivery_id, event_name, raw_body, send)
