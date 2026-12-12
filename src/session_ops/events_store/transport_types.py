from __future__ import annotations
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
import weakref
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.exceptions import InvalidTag
from src.session_ops.authority import (
    AuthorityError,
    InvalidTransition,
    NotAuthorized,
    UnconfirmedSession,
    validate_conversation_id,
)
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping
from src.session_ops.sqlite_security import prepare_private_sqlite_path, secure_sqlite_artifacts
from src.session_ops.mcp_auth import (
    _PinnedHTTPSHandler,
    _resolve_validated_address,
)
from src.session_ops.event_consumer import (
    DEFAULT_CONSUMER_ID, RECEIPT_TABLE, consume, ensure_receipt_schema,
)

import sys
import urllib
import urllib.request

from src.session_ops.mcp_auth import (
    _PinnedHTTPSHandler,
    _resolve_validated_address,
)

MAX_EVENT_BYTES = 256 * 1024
MAX_CALLBACK_RESPONSE_BYTES = 4096
DEFAULT_TTL_SECONDS = 7 * 24 * 60 * 60
MAX_TTL_SECONDS = 90 * 24 * 60 * 60
MAX_DELIVERY_ATTEMPTS = 5
EVENT_SCHEMA_VERSION = 8
DELIVERY_LEASE_SECONDS = 30

SESSION_WAKEUP_PREPARED = "prepared"
SESSION_WAKEUP_SENDING = "sending"
SESSION_WAKEUP_ACCEPTED = "accepted"
SESSION_WAKEUP_DELIVERED = "delivered"
SESSION_WAKEUP_UNCERTAIN = "uncertain"
SESSION_WAKEUP_DEAD = "dead"

SESSION_FAILURE_STATUS = {
    "AUTH_INVALID": 401,
    "SESSION_NOT_FOUND": 404,
    "RATE_LIMIT": 429,
    "TIMEOUT": 599,
    "CONTENT_TOO_LARGE": 413,
    "CHAIN_DEPTH_EXCEEDED": 460,
    "QUOTA_EXHAUSTED": 461,
}
_KEY_CHECK_CONTEXT = b"chatgpt-session-ops:mcp-events:encryption-key-check:v1"
_DELIVERY_LOCKS_GUARD = threading.Lock()
_DELIVERY_LOCKS: weakref.WeakValueDictionary[str, Any] = weakref.WeakValueDictionary()


class _DeliveryBarrier:
    """Shared-reader delivery barrier; unsubscribe waits for all in-flight callbacks."""

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._readers = 0
        self._writer = False
        self._waiting_writers = 0

    @contextmanager
    def delivery(self):
        with self._condition:
            while self._writer or self._waiting_writers:
                self._condition.wait()
            self._readers += 1
        try:
            yield
        finally:
            with self._condition:
                self._readers -= 1
                if self._readers == 0:
                    self._condition.notify_all()

    @contextmanager
    def unsubscribe(self):
        with self._condition:
            self._waiting_writers += 1
            try:
                while self._writer or self._readers:
                    self._condition.wait()
                self._writer = True
            finally:
                self._waiting_writers -= 1
        try:
            yield
        finally:
            with self._condition:
                self._writer = False
                self._condition.notify_all()


def _delivery_lock_for_database(database: str) -> _DeliveryBarrier:
    """Return one shared delivery/unsubscribe barrier for this database."""
    key = os.path.realpath(os.path.abspath(database))
    with _DELIVERY_LOCKS_GUARD:
        lock = _DELIVERY_LOCKS.get(key)
        if lock is None:
            lock = _DeliveryBarrier()
            _DELIVERY_LOCKS[key] = lock
        return lock


class CallbackEndpointError(Exception):
    """A callback could not be verified; mapped to MCP CallbackEndpointError."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
def _encode_events_cursor(payload: Mapping[str, Any]) -> str:
    raw = _canonical_json(payload).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_events_cursor(value: str) -> dict[str, Any]:
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= 2048
        or re.fullmatch(r"[A-Za-z0-9_-]+", value) is None
    ):
        raise ValueError("events cursor is malformed")
    try:
        raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("events cursor is malformed") from exc
    if not isinstance(payload, dict) or _canonical_json(payload).encode("utf-8") != raw:
        raise ValueError("events cursor is not canonical")
    return payload


class EventStoreError(Exception):
    """An event-store error carrying a stable MCP error code."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


class EventStoreConflictError(EventStoreError, ValueError):
    """A storage-layer conflict carrying a bounded diagnostic category."""

    def __init__(self, category: str, message: str) -> None:
        self.category = category
        super().__init__("CONFLICT", message)


def assert_terminal_version_monotonic(
    previous: int,
    current: int,
    *,
    job_id: str,
) -> None:
    """Require the next observed terminal version to be exactly previous + 1."""
    if (
        isinstance(previous, bool)
        or not isinstance(previous, int)
        or previous < 0
        or isinstance(current, bool)
        or not isinstance(current, int)
        or current < 1
        or not isinstance(job_id, str)
        or not job_id
    ):
        raise ValueError("terminal version inputs are malformed")
    if current <= previous:
        raise EventStoreError(
            "TERMINAL_VERSION_REGRESSION",
            "Job %s terminal_version did not advance" % job_id,
        )
    if current != previous + 1:
        raise EventStoreError(
            "TERMINAL_VERSION_GAP",
            "Job %s terminal_version has a gap" % job_id,
        )


def _secret_key(secret: str) -> bytes:
    if not isinstance(secret, str) or not secret.startswith("whsec_"):
        raise ValueError("delivery.secret must use the whsec_ prefix")
    encoded = secret[6:]
    try:
        key = base64.b64decode(encoded, validate=True)
    except (ValueError, base64.binascii.Error) as exc:
        raise ValueError("delivery.secret is not valid base64") from exc
    if not 24 <= len(key) <= 64:
        raise ValueError("delivery.secret must decode to 24..64 bytes")
    return key


def _signed_headers(
    subscription_id: str,
    secret: str,
    event_id: str,
    body: bytes,
    *,
    previous_secret: str | None = None,
) -> dict[str, str]:
    timestamp = str(int(time.time()))
    signed = event_id.encode("utf-8") + b"." + timestamp.encode("ascii") + b"." + body
    signatures = [base64.b64encode(hmac.digest(_secret_key(secret), signed, "sha256")).decode("ascii")]
    if previous_secret is not None:
        signatures.append(base64.b64encode(hmac.digest(_secret_key(previous_secret), signed, "sha256")).decode("ascii"))
    return {
        "Content-Type": "application/json",
        "webhook-id": event_id,
        "webhook-timestamp": timestamp,
        "webhook-signature": " ".join("v1," + item for item in signatures),
        "X-MCP-Subscription-Id": subscription_id,
    }


def _facade_attr(name, default):
    """Resolve monkeypatchable symbols from the legacy mcp_events facade."""
    import sys

    facade = sys.modules.get("src.session_ops.mcp_events")
    if facade is None:
        return default
    return getattr(facade, name, default)


def _close_http_error_quietly(exc: urllib.error.HTTPError) -> None:
    try:
        exc.close()
    except Exception:
        # Preserve the HTTP status/body result if transport cleanup
        # itself fails; the response has already been consumed.
        pass


def _read_http_error_response(exc: urllib.error.HTTPError) -> tuple[int, bytes]:
    # HTTPError is the response object for 3xx/4xx/5xx; no redirect is followed.
    try:
        return int(exc.code), exc.read(MAX_CALLBACK_RESPONSE_BYTES + 1)
    finally:
        _close_http_error_quietly(exc)


def _post_public_https(
    url: str,
    body: bytes,
    headers: Mapping[str, str],
    timeout: float = 5.0,
) -> tuple[int, bytes]:
    """POST to a pinned public HTTPS address within one end-to-end deadline."""
    deadline = time.monotonic() + timeout
    pinned_ip = _facade_attr("_resolve_validated_address", _resolve_validated_address)(
        url, "MCP Events callback", deadline=deadline
    )
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("callback request exceeded its total deadline")
    request_headers = dict(headers)
    if not any(key.lower() == "user-agent" for key in request_headers):
        request_headers["User-Agent"] = "chatgpt-session-ops-events/0.1"
    request = urllib.request.Request(
        url, data=body, headers=request_headers, method="POST"
    )

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, response_headers, newurl):
            return None

    pinned_handler = _facade_attr("_PinnedHTTPSHandler", _PinnedHTTPSHandler)(pinned_ip, deadline=deadline)
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        NoRedirect(),
        pinned_handler,
    )
    try:
        with opener.open(request, timeout=remaining) as response:
            if response.geturl() != url:
                raise OSError("callback redirect is forbidden")
            return int(response.status), response.read(MAX_CALLBACK_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        return _read_http_error_response(exc)
    finally:
        pinned_handler.cancel_deadlines()

def build_event_request_models() -> tuple[type, type, type]:
    """Create SDK request models lazily so the core package stays SDK-optional."""
    from pydantic import BaseModel, ConfigDict, Field
    from mcp.types import RequestParams
    class Delivery(BaseModel):
        model_config = ConfigDict(extra="forbid")
        mode: str
        url: str
        secret: str | None = None

    class EventsListParams(RequestParams):
        model_config = ConfigDict(extra="forbid")
        cursor: str | None = None

    class EventsSubscribeParams(RequestParams):
        model_config = ConfigDict(extra="forbid", populate_by_name=True)
        name: str
        arguments: dict[str, Any] = Field(default_factory=dict)
        delivery: Delivery
        cursor: str | None = None
        ttl_ms: int | None = Field(default=None, alias="ttlMs", ge=60000, le=MAX_TTL_SECONDS * 1000)

    class EventsUnsubscribeParams(RequestParams):
        model_config = ConfigDict(extra="forbid")
        name: str
        arguments: dict[str, Any] = Field(default_factory=dict)
        delivery: Delivery

    return EventsListParams, EventsSubscribeParams, EventsUnsubscribeParams
