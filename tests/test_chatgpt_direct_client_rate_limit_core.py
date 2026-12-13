from __future__ import annotations

import json
import os
from pathlib import Path
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src.session_ops.chatgpt_direct_client import (
    _ACTIVE_DIRECT_CLIENTS,
    ChatGPTDirectClient,
    SessionOpsError,
)


@pytest.fixture(autouse=True)
def _stop_direct_clients_after_each_test():
    yield
    for client in list(_ACTIVE_DIRECT_CLIENTS):
        if hasattr(getattr(client, "_executor", None), "shutdown"):
            client.stop()
        else:
            client._closed = True
            client._release_process_lock()
            client._release_process_cli_owner()
            _ACTIVE_DIRECT_CLIENTS.discard(client)


def make_client(tmp_path):
    tmp_path.mkdir(parents=True, exist_ok=True)
    os.chmod(tmp_path, 0o700)
    accounts = tmp_path / "accounts"
    for account in ("acct1", "acct2", "acct4"):
        root = accounts / account
        root.mkdir(parents=True)
        (root / "cookies.json").write_text(
            json.dumps([{"name": "session", "value": "test-cookie", "domain": ".chatgpt.com"}]),
            encoding="utf-8",
        )
        (root / "access_token.txt").write_text("test-token", encoding="utf-8")
    client = ChatGPTDirectClient(
        tmp_path / "mcp.sqlite3",
        repository_root=Path(__file__).resolve().parents[1],
        accounts_dir=accounts,
        runtime_dir=tmp_path / "runtime",
    )
    with client._connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO chatgpt_account_health VALUES(?,?,?,?)",
            ("acct4", "operator_disabled", "disabled in test", "2026-01-01T00:00:00Z"),
        )
    return client


def test_explicit_create_uses_cli_strict_pin_and_work_item_context(tmp_path):
    client = make_client(tmp_path)
    previous = {"last": {"conv_id": "old"}}
    conversation_id = "12345678-1234-4234-8234-123456789abd"
    def fake_create(*args, **kwargs):
        assert client._cli.ROTATION_PRIMARY == ("acct1", "acct2")
        assert kwargs["account"] == "acct2"
        kwargs["result_out"].update({
            "terminal_cause": "SUCCESS", "conversation_id": conversation_id,
            "account": "acct2", "outcomes": {"acct2": 200},
        })
        return 3

    with patch.object(client._cli, "load_rotation", return_value=previous), patch.object(
        client._cli, "create_chat_rotating", side_effect=fake_create
    ) as create, patch.object(
        client, "_reconcile_session_create",
        return_value={"conversation_id": "new-conversation", "account": "acct2", "receipt_durable": True},
    ) as reconcile:
        result = client._run_operation({
            "operation": "session.create",
            "requested_account": "acct2",
            "prompt_path": str(tmp_path / "prompt.txt"),
            "tenant_id": "tenant",
            "principal_id": "principal",
            "job_id": "job-1",
        })
    assert result["conversation_id"] == "new-conversation"
    assert result["account"] == "acct2"
    reconcile.assert_called_once_with(
        {"operation": "session.create", "requested_account": "acct2", "prompt_path": str(tmp_path / "prompt.txt"),
         "tenant_id": "tenant", "principal_id": "principal", "job_id": "job-1"},
        conversation_id=conversation_id,
    )
    kwargs = create.call_args.kwargs
    assert kwargs["account"] == "acct2"
    assert kwargs["work_item_context"]["job_id"] == "job-1"
    assert client._cli.ROTATION_PRIMARY is None


def test_auto_create_all_429_returns_known_rate_limit_failure(tmp_path):
    client = make_client(tmp_path)
    previous = {"last": {"conv_id": "old"}}
    def fail_all_429(*args, **kwargs):
        kwargs["result_out"].update({
            "terminal_cause": "ANON_FALLBACK_BLOCKED",
            "outcomes": {"acct1": 429, "acct2": 429},
        })
        return 1
    with patch.object(client._cli, "load_rotation", return_value=previous), patch.object(
        client._cli, "create_chat_rotating", side_effect=fail_all_429
    ) as create:
        try:
            client._run_operation({
                "operation": "session.create",
                "requested_account": "auto",
                "prompt_path": str(tmp_path / "prompt.txt"),
                "tenant_id": "tenant",
                "principal_id": "principal",
                "job_id": "job-auto-429",
            })
        except SessionOpsError as exc:
            assert exc.code == "RESOURCE_EXHAUSTED"
            assert "all eligible ChatGPT accounts" in str(exc)
        else:
            raise AssertionError("all-account 429 was incorrectly reported as an unknown outcome")
    assert create.call_args.kwargs["account"] is None
    assert create.call_args.kwargs["work_item_context"]["job_id"] == "job-auto-429"


def test_explicit_create_429_returns_known_rate_limit_failure_after_cooldown(tmp_path):
    client = make_client(tmp_path)
    previous = {"last": {"conv_id": "old"}}
    def fail_pinned_429(*args, **kwargs):
        kwargs["result_out"].update({
            "terminal_cause": "ANON_FALLBACK_BLOCKED", "outcomes": {"acct2": 429},
        })
        return 1
    with patch.object(client._cli, "load_rotation", return_value=previous), patch.object(
        client._cli, "create_chat_rotating", side_effect=fail_pinned_429
    ) as create:
        try:
            client._run_operation({
                "operation": "session.create",
                "requested_account": "acct2",
                "prompt_path": str(tmp_path / "prompt.txt"),
                "tenant_id": "tenant",
                "principal_id": "principal",
                "job_id": "job-2",
            })
        except SessionOpsError as exc:
            assert exc.code == "RESOURCE_EXHAUSTED"
        else:
            raise AssertionError("explicit-account 429 was not surfaced as a known rate-limit failure")
    assert create.call_args.kwargs["account"] == "acct2"
    assert create.call_args.kwargs["work_item_context"]["job_id"] == "job-2"


def test_explicit_create_requirements_503_is_dependency_unavailable_not_unknown(tmp_path):
    client = make_client(tmp_path)
    previous = {"last": {"conv_id": "old"}}
    def fail_pinned_503(*args, **kwargs):
        kwargs["result_out"].update({
            "terminal_cause": "ANON_FALLBACK_BLOCKED", "outcomes": {"acct2": 503},
        })
        return 1
    with patch.object(client._cli, "load_rotation", return_value=previous), patch.object(
        client._cli, "create_chat_rotating", side_effect=fail_pinned_503
    ):
        try:
            client._run_operation({
                "operation": "session.create",
                "requested_account": "acct2",
                "prompt_path": str(tmp_path / "prompt.txt"),
                "tenant_id": "tenant",
                "principal_id": "principal",
                "job_id": "job-requirements-503",
            })
        except SessionOpsError as exc:
            assert exc.code == "DEPENDENCY_UNAVAILABLE"
            assert "before conversation POST" in str(exc)
        else:
            raise AssertionError("requirements 503 was not classified as a pre-POST dependency failure")


@pytest.mark.parametrize("reply_complete", [False, None])
def test_incomplete_send_reply_is_unknown_and_idempotent_replay_never_posts_again(
    tmp_path, reply_complete
):
    client = make_client(tmp_path)
    client._store_owner("c1", "t1", "p1", "acct1")
    api = SimpleNamespace(_last_reply_text="partial reply")
    conv = SimpleNamespace(send_truncated=False, reply_complete=reply_complete)
    send_calls = []

    def fake_send(_api, conversation_id, prompt_path):
        send_calls.append((conversation_id, prompt_path))
        return 200, str(tmp_path / "reply.md"), conv

    arguments = {
        "conversation_id": "c1",
        "prompt": "return a complete answer",
        "account": "auto",
    }
    try:
        with patch.object(client._cli, "ChatGPTAPI", return_value=api), patch.object(
            client._cli, "send_prompt", side_effect=fake_send
        ):
            first = client.enqueue(
                principal_id="p1", tenant_id="t1", operation="session.send",
                arguments=arguments, idempotency_key="incomplete-reply-key",
            )
            deadline = time.time() + 2
            while time.time() < deadline:
                result = client.get_job(
                    principal_id="p1", tenant_id="t1", job_id=first["job_id"]
                )
                if result["status"] in ("succeeded", "failed"):
                    break
                time.sleep(0.01)

            assert result["status"] == "failed"
            assert result["outcome_unknown"] is True
            assert result["error"]["code"] == "OUTCOME_UNKNOWN"

            replay = client.enqueue(
                principal_id="p1", tenant_id="t1", operation="session.send",
                arguments=arguments, idempotency_key="incomplete-reply-key",
            )
            assert replay["job_id"] == first["job_id"]
            assert replay["status"] == "failed"
            assert replay["outcome_unknown"] is True
            assert len(send_calls) == 1
    finally:
        client.stop()


def test_429_with_unknown_send_certainty_does_not_mark_account_cooldown(tmp_path):
    client = make_client(tmp_path)
    client._store_owner("c429-unknown", "tenant-a", "principal-a", "acct1")
    api = SimpleNamespace(last_send_certainty="UNKNOWN")

    def fake_send(_api, conversation_id, prompt_path):
        return 429, None, None

    try:
        with patch.object(client._cli, "ChatGPTAPI", return_value=api), patch.object(
            client._cli, "send_prompt", side_effect=fake_send
        ):
            first = client.enqueue(
                principal_id="principal-a", tenant_id="tenant-a",
                operation="session.send",
                arguments={"conversation_id": "c429-unknown", "prompt": "send once", "account": "auto"},
                idempotency_key="unknown-429-key",
            )
            deadline = time.time() + 2
            while time.time() < deadline:
                result = client.get_job(
                    principal_id="principal-a", tenant_id="tenant-a",
                    job_id=first["job_id"],
                )
                if result["status"] in ("succeeded", "failed"):
                    break
                time.sleep(0.01)

            assert result["status"] == "failed"
            assert result["outcome_unknown"] is True
            assert result["error"]["code"] == "OUTCOME_UNKNOWN"
            assert "acct1" not in client._cli.load_rotation()["unavailable"]
    finally:
        client.stop()


def test_existing_session_requirements_503_is_dependency_failure_not_unknown(tmp_path):
    client = make_client(tmp_path)
    client._store_owner("creq-503", "tenant-a", "principal-a", "acct1")

    class Requirements503API:
        account = "acct1"
        is_anon = False
        last_status = 503
        last_body = "upstream unavailable"
        last_send_certainty = None

        def __init__(self):
            self.requirements_calls = 0
            self.send_calls = 0

        def live_tail(self, conversation_id, tries=2):
            return None, ""

        def cached_tail(self, conversation_id):
            return None

        def requirements(self):
            self.requirements_calls += 1
            self.last_status = 503
            return None, None

        def classify_failure(self, status, body):
            return "upstream"

        def _retry_after(self, fallback, body):
            return 0

        def send(self, *args, **kwargs):
            self.send_calls += 1
            raise AssertionError("conversation POST must not run after failed requirements")

    api = Requirements503API()

    def actual_preflight(_api, conversation_id, prompt_path):
        return client._cli._send_prompt_impl(
            _api,
            conversation_id,
            prompt_path,
            new_chat=False,
            thinking=False,
            text="send once",
        )

    try:
        with patch.object(client._cli, "ChatGPTAPI", return_value=api), patch.object(
            client._cli, "send_prompt", side_effect=actual_preflight
        ), patch("builtins.print"):
            first = client.enqueue(
                principal_id="principal-a", tenant_id="tenant-a",
                operation="session.send",
                arguments={"conversation_id": "creq-503", "prompt": "send once", "account": "auto"},
                idempotency_key="existing-requirements-503",
            )
            deadline = time.time() + 2
            while time.time() < deadline:
                result = client.get_job(
                    principal_id="principal-a", tenant_id="tenant-a",
                    job_id=first["job_id"],
                )
                if result["status"] in ("succeeded", "failed"):
                    break
                time.sleep(0.01)

        assert result["status"] == "failed"
        assert result["outcome_unknown"] is False
        assert result["error"]["code"] == "DEPENDENCY_UNAVAILABLE"
        assert api.requirements_calls == 1
        assert api.send_calls == 0
    finally:
        client.stop()


def test_definitive_429_remains_known_when_cooldown_persistence_fails(tmp_path):
    client = make_client(tmp_path)
    client._store_owner("c429-persist-failure", "tenant-a", "principal-a", "acct1")
    api = SimpleNamespace(last_send_certainty="NOT_SUBMITTED")
    send_calls = []

    def fake_send(_api, conversation_id, prompt_path):
        send_calls.append((conversation_id, prompt_path))
        return 429, None, None

    try:
        with patch.object(client._cli, "ChatGPTAPI", return_value=api), patch.object(
            client._cli, "send_prompt", side_effect=fake_send
        ), patch.object(client, "_record_submit_rate_limit", return_value=False):
            first = client.enqueue(
                principal_id="principal-a", tenant_id="tenant-a",
                operation="session.send",
                arguments={
                    "conversation_id": "c429-persist-failure",
                    "prompt": "send once",
                    "account": "auto",
                },
                idempotency_key="known-429-persist-failure",
            )
            deadline = time.time() + 2
            while time.time() < deadline:
                result = client.get_job(
                    principal_id="principal-a", tenant_id="tenant-a",
                    job_id=first["job_id"],
                )
                if result["status"] in ("succeeded", "failed"):
                    break
                time.sleep(0.01)

            assert result["status"] == "failed"
            assert result["outcome_unknown"] is False
            assert result["error"]["code"] == "RESOURCE_EXHAUSTED"
            try:
                client.enqueue(
                    principal_id="principal-a", tenant_id="tenant-a",
                    operation="session.send",
                    arguments={
                        "conversation_id": "c429-persist-failure",
                        "prompt": "must not send while quarantined",
                        "account": "auto",
                    },
                    idempotency_key="known-429-after-persist-failure",
                )
                raise AssertionError("account should remain quarantined")
            except SessionOpsError as exc:
                assert exc.code == "RESOURCE_EXHAUSTED"
            assert len(send_calls) == 1
    finally:
        client.stop()
