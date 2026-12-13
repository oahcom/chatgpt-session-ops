"""Cooldown and quarantine tests extracted from tests/test_chatgpt_direct_client.py (Part of #561)."""

from __future__ import annotations

import tests.test_chatgpt_direct_client as _base

_stop_direct_clients_after_each_test = _base._stop_direct_clients_after_each_test

ChatGPTDirectClient = _base.ChatGPTDirectClient
SessionOpsError = _base.SessionOpsError
SimpleNamespace = _base.SimpleNamespace
make_client = _base.make_client
patch = _base.patch
pytest = _base.pytest
time = _base.time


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
    assert client._cli.is_unavailable(rotation, "acct1") is False
    assert client._get_harvest_cooldown_until("acct1") >= time.time() + 70
    assert client._get_submit_cooldown_until("acct1") <= time.time()
    assert "acct1" in client._active_accounts()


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
        client, "_persist_account_cooldown", return_value=False
    ):
        with pytest.raises(SessionOpsError) as caught:
            client.read_session(
                principal_id="principal-a", tenant_id="tenant-a",
                conversation_id="conv-rate-persist-failure", limit=10,
            )

    # The read_session() failure path must preserve the definitive 429 while
    # exposing cooldown persistence failure as a non-retryable result.
    assert caught.value.code == "RESOURCE_EXHAUSTED"
    assert caught.value.retryable is False
    assert "cooldown persistence failed" in str(caught.value)

    # Verify the fallback quarantine is durable and visible to account health.
    assert (client.runtime_dir / "account-quarantine.json").is_file()
    assert client._account_health("acct1")[0] == "cooldown_persistence_failed"
    assert "acct1" in client._emergency_unavailable_accounts

    # Exercise the real account admission path: auto admission excludes acct1,
    # and an explicit retry pinned to acct1 is rejected before any new work.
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
            assert client._get_submit_cooldown_until("acct1") > time.time()
            assert client._get_harvest_cooldown_until("acct1") <= time.time()
            assert client._cli.is_unavailable(client._cli.load_rotation(), "acct1") is False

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
        assert client._get_submit_cooldown_until("acct1") > time.time()
        assert client._get_harvest_cooldown_until("acct1") <= time.time()
        assert client._cli.is_unavailable(client._cli.load_rotation(), "acct1") is False
    finally:
        client.stop()


def test_unpersistable_emergency_quarantine_interlocks_restart(tmp_path):
    client = make_client(tmp_path)
    database_path = client.database_path
    repository_root = client.repository_root
    accounts_dir = client.accounts_dir
    runtime_dir = client.runtime_dir
    try:
        with patch.object(client, "_connect", side_effect=OSError("sqlite unavailable")), patch.object(
            client._cli, "_atomic_write", side_effect=OSError("marker filesystem unavailable")
        ):
            client._quarantine_account("acct1", "429 cooldown persistence failed")
        try:
            client._active_accounts()
        except SessionOpsError as exc:
            assert exc.code == "DEPENDENCY_UNAVAILABLE"
            assert "all ChatGPT sends are disabled" in str(exc)
        else:
            raise AssertionError("unpersistable quarantine must disable all account admission")
        assert (runtime_dir / ".account-quarantine-fatal").is_file()
    finally:
        client.stop()

    try:
        ChatGPTDirectClient(
            database_path,
            repository_root=repository_root,
            accounts_dir=accounts_dir,
            runtime_dir=runtime_dir,
        )
    except SessionOpsError as exc:
        assert exc.code == "DEPENDENCY_UNAVAILABLE"
        assert "operator recovery is required" in str(exc)
    else:
        raise AssertionError("startup must remain interlocked after unpersistable quarantine")
