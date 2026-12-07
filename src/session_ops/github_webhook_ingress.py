"""Authenticated GitHub webhook ASGI ingress; independent of MCP dispatcher startup."""
from __future__ import annotations

import json
from typing import Any

from src.session_ops.github_event_normalizer import (
    WebhookConflict,
    WebhookError,
    WebhookIgnored,
    normalize_github_webhook,
    verify_signature,
)

MAX_GITHUB_WEBHOOK_BYTES = 256 * 1024
SUPPORTED_EVENTS = {"check_suite", "check_run", "pull_request_review"}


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

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope.get("type") != "http" or scope.get("path") != self.path:
            await self._respond(send, 404, {"error": "not_found"})
            return
        if scope.get("method") != "POST":
            await self._respond(send, 405, {"error": "method_not_allowed"})
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", ())}
        body = bytearray()
        while True:
            message = await receive()
            if message.get("type") == "http.disconnect":
                return
            if message.get("type") != "http.request":
                continue
            body.extend(message.get("body", b""))
            if len(body) > MAX_GITHUB_WEBHOOK_BYTES:
                await self._respond(send, 413, {"error": "payload_too_large"})
                return
            if not message.get("more_body", False):
                break
        delivery_id = headers.get("x-github-delivery")
        event_name = headers.get("x-github-event")
        try:
            # This is deliberately the first content-dependent operation.
            verify_signature(self.secret, bytes(body), headers.get("x-hub-signature-256", ""))
        except WebhookError as exc:
            self.events_store.audit_github_webhook(delivery_id, event_name, "rejected", str(exc))
            await self._respond(send, 401, {"error": "signature_rejected"})
            return
        if not isinstance(event_name, str) or not event_name.strip():
            reason = "X-GitHub-Event is required"
            self.events_store.audit_github_webhook(delivery_id, event_name, "rejected", reason)
            await self._respond(send, 422, {"error": "webhook_rejected", "reason": reason})
            return
        if event_name not in SUPPORTED_EVENTS:
            self.events_store.audit_github_webhook(delivery_id, event_name, "ignored", "unsupported_event")
            await self._respond(send, 202, {"status": "ignored", "reason": "unsupported_event"})
            return
        try:
            payload = json.loads(bytes(body).decode("utf-8"))
            if not isinstance(payload, dict):
                raise WebhookError("webhook JSON root must be an object")
            normalized = normalize_github_webhook(
                event_name, payload, delivery_id or "",
                resolve_work_item=self.events_store.resolve_github_work_item,
            )
            created = self.events_store.publish_github_event(normalized)
        except WebhookIgnored as exc:
            self.events_store.audit_github_webhook(delivery_id, event_name, "ignored", exc.reason)
            await self._respond(send, 202, {"status": "ignored", "reason": exc.reason})
            return
        except WebhookConflict as exc:
            reason = str(exc)
            self.events_store.audit_github_webhook(delivery_id, event_name, "rejected", reason)
            await self._respond(send, 409, {"error": "webhook_rejected", "reason": reason[:160]})
            return
        except (WebhookError, ValueError, UnicodeError, json.JSONDecodeError) as exc:
            reason = str(exc)
            self.events_store.audit_github_webhook(delivery_id, event_name, "rejected", reason)
            status = 409 if "integrity_conflict" in reason else 422
            await self._respond(send, status, {"error": "webhook_rejected", "reason": reason[:160]})
            return
        self.events_store.audit_github_webhook(delivery_id, event_name, "accepted", "published" if created else "idempotent_replay")
        await self._respond(send, 202, {"status": "accepted" if created else "duplicate"})
