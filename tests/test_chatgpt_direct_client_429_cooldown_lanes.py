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


def make_client(tmp_path: Path) -> ChatGPTDirectClient:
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


def test_read_session_429_persists_retry_after_for_pinned_account(tmp_path):
    client = make_client(tmp_path)
    client._store_owner("conv-rate", "tenant-a", "principal-a", "acct1")

    class FakeAPI:
        def _retry_after(self, fallback, body=None):
            assert fallback == 60
            assert body == "rate limited"
            return 73

        def live_tail_once(self, conversation_id, timeout):
            return None, None, 429, "rate limited"

    with patch.object(client._cli, "ChatGPTAPI", lambda account: FakeAPI()):
        with pytest.raises(SessionOpsError) as caught:
            client.read_session(
                principal_id="principal-a", tenant_id="tenant-a",
                conversation_id="conv-rate", limit=10,
            )

    assert caught.value.code == "RESOURCE_EXHAUSTED"
    assert caught.value.retryable is True
    rotation = client._cli.load_rotation()
    assert client._cli.is_unavailable(rotation, "acct1") is True
    assert rotation["unavailable"]["acct1"]["reason"] == "HTTP 429 限速冷却"
    assert client._get_harvest_cooldown_until("acct1") >= time.time() + 70
    assert client._get_submit_cooldown_until("acct1") <= time.time()
    assert "acct1" not in client._active_accounts()


def test_read_session_429_cooldown_persistence_failure_quarantines_pinned_account(tmp_path):
    client = make_client(tmp_path)
    client._store_owner("conv-rate-persist-failure", "tenant-a", "principal-a", "acct1")

    class FakeAPI:
        def _retry_after(self, fallback, body=None):
            assert fallback == 60
            assert body == "rate limited"
            return 37

        def live_tail_once(self, conversation_id, timeout):
            return None, None, 429, "rate limited"

    with patch.object(client._cli, "ChatGPTAPI", lambda account: FakeAPI()), patch.object(
        client._cli, "mutate_rotation", return_value={}
    ):
        with pytest.raises(SessionOpsError) as caught:
            client.read_session(
                principal_id="principal-a", tenant_id="tenant-a",
                conversation_id="conv-rate-persist-failure", limit=10,
            )

    assert caught.value.code == "RESOURCE_EXHAUSTED"
    assert caught.value.retryable is False
    assert "cooldown persistence failed" in str(caught.value)

    assert (client.runtime_dir / "account-quarantine.json").is_file()
    assert client._account_health("acct1")[0] == "cooldown_persistence_failed"
    assert "acct1" in client._emergency_unavailable_accounts

    admitted = client._validate_create_account("auto")
    assert "acct1" not in admitted
    assert "acct2" in admitted
    with pytest.raises(SessionOpsError) as rejected:
        client._validate_create_account("acct1")
    assert rejected.value.code == "RESOURCE_EXHAUSTED"


def test_definitive_send_429_is_rate_limited_and_cools_down_bound_account(tmp_path):
    client = make_client(tmp_path)
    client._store_owner("c429", "tenant-a", "principal-a", "acct1")
    api = SimpleNamespace(last_send_certainty="NOT_SUBMITTED")
    send_calls = []

    def fake_send(_api, conversation_id, prompt_path):
        send_calls.append((conversation_id, prompt_path))
        return 429, None, None

    arguments = {
        "conversation_id": "c429",
        "prompt": "send once",
        "account": "auto",
    }
    try:
        with patch.object(client._cli, "ChatGPTAPI", return_value=api), patch.object(
            client._cli, "send_prompt", side_effect=fake_send
        ):
            first = client.enqueue(
                principal_id="principal-a", tenant_id="tenant-a",
                operation="session.send", arguments=arguments,
                idempotency_key="known-429-key",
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
            assert client._get_harvest_cooldown_until("acct1") > time.time()
            assert client._get_submit_cooldown_until("acct1") <= time.time()
            assert client._cli.is_unavailable(client._cli.load_rotation(), "acct1") is True

            replay = client.enqueue(
                principal_id="principal-a", tenant_id="tenant-a",
                operation="session.send", arguments=arguments,
                idempotency_key="known-429-key",
            )
            assert replay["job_id"] == first["job_id"]
            assert replay["error"]["code"] == "RESOURCE_EXHAUSTED"

            with pytest.raises(SessionOpsError) as blocked:
                client.enqueue(
                    principal_id="principal-a", tenant_id="tenant-a",
                    operation="session.send", arguments=arguments,
                    idempotency_key="known-429-new-key",
                )
            assert blocked.value.code == "RESOURCE_EXHAUSTED"
            assert len(send_calls) == 1
    finally:
        client.stop()


def test_existing_session_requirements_429_is_known_pre_post_and_cools_bound_account(tmp_path):
    client = make_client(tmp_path)
    client._store_owner("creq-429", "tenant-a", "principal-a", "acct1")

    class Requirements429API:
        account = "acct1"
        is_anon = False
        last_status = 429
        last_body = '{"message":"rate limited"}'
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
            self.last_status = 429
            return None, None

        def classify_failure(self, status, body):
            return "rate_limit"

        def _retry_after(self, fallback, body):
            return 0

        def send(self, *args, **kwargs):
            self.send_calls += 1
            raise AssertionError("conversation POST must not run without requirements")

    api = Requirements429API()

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
                arguments={"conversation_id": "creq-429", "prompt": "send once", "account": "auto"},
                idempotency_key="existing-requirements-429",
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
        assert api.requirements_calls == 1
        assert api.send_calls == 0
        assert client._get_harvest_cooldown_until("acct1") > time.time()
        assert client._get_submit_cooldown_until("acct1") <= time.time()
        assert client._cli.is_unavailable(client._cli.load_rotation(), "acct1") is True
    finally:
        client.stop()
