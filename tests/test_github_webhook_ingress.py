import asyncio
import hashlib
import hmac
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import pytest

from src.session_ops.events_store.transport_types import EventStoreConflictError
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
            "invalid_delivery_id", "issues", "ignored", "unsupported_event"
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
        self.store.publish_github_event.side_effect = EventStoreConflictError(
            "integrity_conflict", "github_event_integrity_conflict"
        )
        status, _ = self.request()
        self.assertEqual(status, 409)

    def test_plain_value_error_not_promoted_to_409(self):
        self.store.publish_github_event.side_effect = ValueError(
            "github_event_integrity_conflict"
        )
        status, _ = self.request()
        self.assertEqual(status, 422)

def _mock_ingress(resolve_ret="work-item-7", resolve_err=None):
    store = mock.Mock()
    if resolve_err is not None:
        store.resolve_github_work_item.side_effect = resolve_err
    else:
        store.resolve_github_work_item.return_value = resolve_ret
    store.publish_github_event.return_value = True
    return store, GitHubWebhookIngress(store, SECRET)


def _post(ingress, *, event="check_suite", body=BODY, delivery="delivery-1", headers=None):
    sig = hmac.new(SECRET, body, hashlib.sha256).hexdigest()
    hdrs = [
        *(([(b"x-github-event", event.encode())] if event is not None else []) if headers is None else headers),
        (b"x-github-delivery", delivery.encode()),
        (b"x-hub-signature-256", b"sha256=" + sig.encode()),
    ]
    scope = {"type": "http", "method": "POST", "path": "/webhooks/github", "headers": hdrs}
    msgs = []

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(m):
        msgs.append(m)

    asyncio.run(ingress(scope, receive, send))
    start = next(m for m in msgs if m["type"] == "http.response.start")
    resp = json.loads(next(m for m in msgs if m["type"] == "http.response.body")["body"])
    return start["status"], resp


def _payload(data: dict) -> bytes:
    return json.dumps(data).encode()


_REPO = {"full_name": "oahcom/chatgpt-session-ops"}


@pytest.mark.parametrize(
    ("event_name", "raw_body", "reason"),
    [
        ("issues", BODY, "unsupported_event"),
        ("check_run", _payload({"action": "created", "repository": _REPO, "check_run": {"id": 201, "conclusion": None, "pull_requests": []}}), "non_target_action"),
        ("check_run", _payload({"action": "in_progress", "repository": _REPO, "check_run": {"id": 202, "conclusion": None, "pull_requests": []}}), "non_target_action"),
        ("check_suite", _payload({"action": "requested", "repository": _REPO, "check_suite": {"id": 203, "pull_requests": []}}), "non_target_action"),
        ("pull_request_review", _payload({"action": "edited", "repository": _REPO, "pull_request": {"number": 7}, "review": {"id": 204}}), "non_target_action"),
        ("check_run", _payload({"action": "completed", "repository": _REPO, "check_run": {"id": 301, "head_sha": "a" * 40, "conclusion": "success", "name": "ci", "pull_requests": []}}), "no_pull_request"),
        ("check_suite", _payload({"action": "completed", "repository": _REPO, "check_suite": {"id": 301, "head_sha": "a" * 40, "conclusion": "success", "name": "ci", "pull_requests": []}}), "no_pull_request"),
    ],
)
def test_202_ignored_webhooks(event_name, raw_body, reason):
    store, ingress = _mock_ingress()
    status, body = _post(ingress, event=event_name, body=raw_body)
    assert (status, body) == (202, {"status": "ignored", "reason": reason})
    store.publish_github_event.assert_not_called()
    store.audit_github_webhook.assert_called_once_with("invalid_delivery_id", event_name, "ignored", reason)


def test_409_ambiguous_work_item_match_count():
    store, ingress = _mock_ingress(resolve_err=ValueError("github_work_item_match_count:2"))
    status, body = _post(ingress)
    assert status == 409
    assert body["error"] == "webhook_rejected"
    store.audit_github_webhook.assert_called_once_with(
        "invalid_delivery_id", "check_suite", "rejected", "github_work_item_match_count:2"
    )


@pytest.mark.parametrize(
    ("raw_body", "resolve_ret", "resolve_err", "headers"),
    [
        (b"{not-json", "work-item-7", None, None),
        (b"[1,2,3]", "work-item-7", None, None),
        (_payload({"repository": {"full_name": "o/r"}}), "work-item-7", None, None),
        (_payload({"action": "created", "repository": {}}), "work-item-7", None, None),
        (_payload({"action": "completed", "repository": {"full_name": "o/r"}, "check_suite": {"id": 1, "pull_requests": "bad"}}), "work-item-7", None, None),
        (_payload({"action": "completed", "repository": {"full_name": "o/r"}, "check_suite": {"id": 1, "head_sha": "a" * 40, "conclusion": "success", "pull_requests": [{"number": 1}, {"number": 2}]}}), "work-item-7", None, None),
        (BODY, "   ", None, None),
        (BODY, None, None, None),
        (BODY, "work-item-7", ValueError("github_work_item_match_count:0"), None),
        (BODY, "work-item-7", None, []),
        (BODY, "work-item-7", None, [(b"x-github-event", b"   ")]),
    ],
)
def test_422_rejected_webhooks(raw_body, resolve_ret, resolve_err, headers):
    store, ingress = _mock_ingress(resolve_ret=resolve_ret, resolve_err=resolve_err)
    status, body = _post(ingress, body=raw_body, headers=headers)
    assert status == 422
    assert body["error"] == "webhook_rejected"
    store.publish_github_event.assert_not_called()
    store.audit_github_webhook.assert_called_once()
    assert store.audit_github_webhook.call_args.args[2] == "rejected"


def test_sqlite_store_audits_rejected_and_conflict():
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "events.sqlite3"
        ingress = GitHubWebhookIngress(MCPEventsStore(str(db_path), encryption_key=b"k" * 32), SECRET)
        assert _post(ingress, delivery="del-unbound") == (
            422,
            {"error": "webhook_rejected", "reason": "github_work_item_match_count:0"},
        )

        def _sql(stmts):
            with sqlite3.connect(db_path) as conn:
                for sql, params in stmts:
                    conn.execute(sql, params)
                conn.commit()

        _sql([
            ("DROP INDEX IF EXISTS ux_github_pr_binding_one_work_item", ()),
            ("INSERT INTO github_work_item_pr_bindings VALUES(?,?,?,?)", ("oahcom/ai-memory-adapter", 7, "wi_11111111-1111-4111-8111-111111111111", 1.0)),
            ("INSERT INTO github_work_item_pr_bindings VALUES(?,?,?,?)", ("oahcom/ai-memory-adapter", 7, "wi_22222222-2222-4222-8222-222222222222", 2.0)),
        ])
        assert _post(ingress, delivery="del-conflict")[0] == 409

        _sql([
            ("DELETE FROM github_work_item_pr_bindings", ()),
            ("INSERT INTO github_work_item_pr_bindings VALUES(?,?,?,?)", ("oahcom/ai-memory-adapter", 7, "wi_33333333-3333-4333-8333-333333333333", 3.0)),
        ])
        assert _post(ingress, delivery="del-owner-missing")[0] == 409

        _sql([("CREATE TABLE work_item_owners (work_item_id TEXT NOT NULL, tenant_id TEXT NOT NULL, owner_principal_id TEXT NOT NULL)", ())])
        assert _post(ingress, delivery="del-owner-row-missing")[0] == 409

        with sqlite3.connect(db_path) as conn:
            rows = conn.execute("SELECT delivery_id, event_name, outcome, reason FROM github_webhook_audit ORDER BY created_at").fetchall()
        assert rows == [
            ("invalid_delivery_id", "check_suite", "rejected", "github_work_item_match_count:0"),
            ("invalid_delivery_id", "check_suite", "rejected", "github_work_item_match_count:2"),
            ("invalid_delivery_id", "check_suite", "rejected", "WorkItem ownership authority is unavailable"),
            ("invalid_delivery_id", "check_suite", "rejected", "WorkItem owner is missing or ambiguous"),
        ]


def test_sqlite_audit_persists_only_sanitized_untrusted_headers():
    delivery_token = "ghs_token_style_delivery_sqlite_secret_123"
    event_token = "ghs_token_style_event_sqlite_secret_456"
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "audit-sanitization.sqlite3"
        store = MCPEventsStore(str(db_path), encryption_key=b"k" * 32)
        ingress = GitHubWebhookIngress(store, SECRET)

        async def send_request(*, event, delivery, signature):
            scope = {"type": "http", "method": "POST", "path": "/webhooks/github", "headers": [
                (b"x-github-event", event.encode()),
                (b"x-github-delivery", delivery.encode()),
                (b"x-hub-signature-256", signature.encode()),
            ]}
            sent = []
            async def receive():
                return {"type": "http.request", "body": BODY, "more_body": False}
            async def send(message):
                sent.append(message)
            await ingress(scope, receive, send)
            return next(m["status"] for m in sent if m["type"] == "http.response.start")

        # 401: both untrusted header values are token-like and must be masked.
        assert asyncio.run(send_request(
            event=event_token, delivery=delivery_token, signature="sha256=" + "f" * 64,
        )) == 401

        # 422: recognized event reaches payload validation; delivery remains masked.
        invalid_body = b"{not-json"
        signature_422 = "sha256=" + hmac.new(SECRET, invalid_body, hashlib.sha256).hexdigest()
        async def send_422():
            scope = {"type": "http", "method": "POST", "path": "/webhooks/github", "headers": [
                (b"x-github-event", b"check_suite"),
                (b"x-github-delivery", delivery_token.encode()),
                (b"x-hub-signature-256", signature_422.encode()),
            ]}
            sent = []
            async def receive():
                return {"type": "http.request", "body": invalid_body, "more_body": False}
            async def send(message):
                sent.append(message)
            await ingress(scope, receive, send)
            return next(m["status"] for m in sent if m["type"] == "http.response.start")
        assert asyncio.run(send_422()) == 422

        with sqlite3.connect(db_path) as conn:
            rows = conn.execute(
                "SELECT delivery_id,event_name,outcome,reason FROM github_webhook_audit ORDER BY created_at"
            ).fetchall()
        assert [row[:3] for row in rows] == [
            ("invalid_delivery_id", "unrecognized_event", "rejected"),
            ("invalid_delivery_id", "check_suite", "rejected"),
        ]
        assert rows[0][3] == "webhook signature mismatch"
        assert rows[1][3].startswith("Expecting property name")
        serialized = repr(rows)
        for token_marker in (delivery_token, event_token):
            assert token_marker not in serialized
        assert all(
            token_marker not in str(value)
            for row in rows
            for value in row
            for token_marker in (delivery_token, event_token)
        )


def test_rejected_webhooks_emit_sanitized_structured_warning(caplog):
    secret_marker = b"super-secret-body-token-xyz"
    raw_body = json.dumps({
        "action": "completed",
        "repository": {"full_name": "oahcom/ai-memory-adapter"},
        "check_suite": {
            "id": 101,
            "head_sha": "a" * 40,
            "conclusion": "success",
            "pull_requests": [{"number": 7}],
            "note": secret_marker.decode(),
        },
    }).encode()
    bad_delivery = "ghs_token_style_delivery_secret_123456789"
    bad_event = "ghs_token_style_event_secret_987654321"

    cases = [
        ("unbound", 422, "unbound_pull_request", raw_body, "check_suite", bad_delivery, None, ValueError("github_work_item_match_count:0"), None),
        ("missing_event", 422, "missing_event_header", raw_body, None, bad_delivery, [], None, None),        ("bad_json", 422, "invalid_json", b"{not-json", "check_suite", "del-json", None, None, None),
        ("bad_payload", 422, "invalid_payload", _payload({"repository": {"full_name": "o/r"}}), "check_suite", "del-bad", None, None, None),
        ("ambiguous", 409, "ambiguous_work_item", raw_body, "check_suite", "del-amb", None, EventStoreConflictError("ambiguous_work_item", "github_work_item_match_count:2"), None),
        ("ownership", 409, "ownership_conflict", raw_body, "check_suite", "del-own", None, None, EventStoreConflictError("ownership_conflict", "WorkItem owner is missing or ambiguous")),
        ("integrity", 409, "integrity_conflict", raw_body, "check_suite", "del-int", None, None, EventStoreConflictError("integrity_conflict", "github_event_integrity_conflict")),
    ]
    for _name, expected_status, expected_cat, body, evt, delivery, hdrs, res_err, pub_err in cases:
        caplog.clear()
        store, ingress = _mock_ingress(resolve_err=res_err)
        if pub_err is not None:
            store.publish_github_event.side_effect = pub_err
        with caplog.at_level("WARNING", logger="src.session_ops.github_webhook_ingress"):
            status, _ = _post(ingress, event=evt, body=body, delivery=delivery, headers=hdrs)
        assert status == expected_status
        assert len(caplog.records) == 1
        msg = caplog.records[0].getMessage()
        assert f"status={expected_status}" in msg
        assert f"category={expected_cat}" in msg
        assert "\n" not in msg and "\r" not in msg
        assert secret_marker.decode() not in msg
        assert SECRET.decode() not in msg
        if delivery == bad_delivery:
            assert "delivery_id=invalid_delivery_id" in msg
        assert bad_delivery not in msg
        assert bad_event not in msg
        if expected_status == 422 and delivery == bad_delivery:
            assert "event_name=check_suite" in msg or "event_name=missing" in msg

    # 401 signature rejection logs before audit and never leaks signature/secret.
    caplog.clear()
    store, ingress = _mock_ingress()
    store.audit_github_webhook.side_effect = RuntimeError("db unavailable")
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/webhooks/github",
        "headers": [
            (b"x-github-event", bad_event.encode()),
            (b"x-github-delivery", bad_delivery.encode()),
            (b"x-hub-signature-256", b"sha256=" + b"f" * 64),
        ],
    }
    async def receive():
        return {"type": "http.request", "body": raw_body, "more_body": False}
    async def send(_m):
        pass
    with caplog.at_level("WARNING", logger="src.session_ops.github_webhook_ingress"):
        with pytest.raises(RuntimeError, match="db unavailable"):
            asyncio.run(ingress(scope, receive, send))
    assert len(caplog.records) == 1
    msg = caplog.records[0].getMessage()
    assert "status=401 category=signature_rejected" in msg
    assert "event_name=unrecognized_event" in msg
    assert "delivery_id=invalid_delivery_id" in msg
    assert bad_event not in msg and bad_delivery not in msg
    assert "f" * 64 not in msg
    assert secret_marker.decode() not in msg

    # The logging allowlist must not control HTTP routing. Known but currently
    # unsupported GitHub events and future event names retain 202 ignored.
    for event_name in (
        "deployment_protection_rule",
        "deployment_review",
        "custom_property_values",
        "projects_v2_item",
        "projects_v2_status_update",
        "future_github_event_token_secret_123",
    ):
        caplog.clear()
        store, ingress = _mock_ingress()
        with caplog.at_level("WARNING", logger="src.session_ops.github_webhook_ingress"):
            status, response = _post(
                ingress,
                event=event_name,
                delivery=bad_delivery,
                body=BODY,
            )
        assert (status, response) == (
            202,
            {"status": "ignored", "reason": "unsupported_event"},
        )
        store.publish_github_event.assert_not_called()
        expected_event_name = (
            event_name
            if event_name in {
                "deployment_protection_rule",
                "deployment_review",
                "custom_property_values",
                "projects_v2_item",
                "projects_v2_status_update",
            }
            else "unrecognized_event"
        )
        store.audit_github_webhook.assert_called_once_with(
            "invalid_delivery_id",
            expected_event_name,
            "ignored",
            "unsupported_event",
        )
        assert caplog.records == []
        assert bad_delivery not in " ".join(r.getMessage() for r in caplog.records)
        assert event_name not in " ".join(r.getMessage() for r in caplog.records)


def test_events_store_has_no_reverse_import_of_webhook_normalizer():
    src_path = Path(__file__).resolve().parents[1] / "src" / "session_ops" / "events_store" / "github_bindings.py"
    text = src_path.read_text(encoding="utf-8")
    assert "github_event_normalizer" not in text


if __name__ == "__main__":
    unittest.main()
