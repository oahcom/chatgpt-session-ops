from __future__ import annotations

import contextlib
import json
import logging
import os
from pathlib import Path
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import src.session_ops.chatgpt_direct_client as direct_client_module
from src.session_ops.chatgpt_direct_client import (
    _ACTIVE_DIRECT_CLIENTS,
    CHATGPT_READ_HTTP_TIMEOUT_SECONDS,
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


def test_read_session_preserves_upstream_failure_categories(tmp_path):
    cases = [
        (401, "unauthorized", "UNAUTHENTICATED"),
        (429, "rate limited", "RESOURCE_EXHAUSTED"),
        (404, "missing", "NOT_FOUND"),
        (0, "TIMEOUT: total response deadline exceeded", "TIMEOUT"),
        (503, "unavailable", "DEPENDENCY_UNAVAILABLE"),
    ]
    for index, (status, body, expected_code) in enumerate(cases):
        case_dir = tmp_path / str(index)
        case_dir.mkdir()
        client = make_client(case_dir)
        client._store_owner("conv-1", "tenant-a", "principal-a", "acct1")

        class FakeAPI:
            def live_tail_once(self, conversation_id, timeout):
                return None, None, status, body

        with patch.object(client._cli, "ChatGPTAPI", lambda account: FakeAPI()):
            with pytest.raises(SessionOpsError) as caught:
                client.read_session(
                    principal_id="principal-a", tenant_id="tenant-a",
                    conversation_id="conv-1", limit=10,
                )
        assert caught.value.code == expected_code
        if status == 401:
            assert client._account_health("acct1")[0] == "auth_unavailable"
            assert "acct1" not in client._active_accounts()
        client.stop()


def test_live_tail_once_uses_one_request_and_total_timeout(tmp_path, monkeypatch):
    client = make_client(tmp_path)
    cli = client._load_cli()
    api_class = cli.ChatGPTAPI
    api = api_class.__new__(api_class)
    calls = []

    def fake_req(method, url, timeout, total_timeout):
        calls.append((method, url, timeout, total_timeout))
        return 200, "mapping"

    api.req = fake_req
    monkeypatch.setattr(cli, "SEND_TIMEOUT", None)
    result = api.live_tail_once("conv-1", timeout=7)
    assert result == (None, "mapping", 200, None)
    assert len(calls) == 1
    assert calls[0][0] == "GET"
    assert calls[0][2:] == (7, 7)


def test_read_stream_enforces_total_deadline_between_chunks(tmp_path, monkeypatch):
    client = make_client(tmp_path)
    cli = client._load_cli()
    api_class = cli.ChatGPTAPI

    class FakeSocket:
        def __init__(self):
            self.timeouts = []

        def settimeout(self, value):
            self.timeouts.append(value)

    class FakeResponse:
        def __init__(self):
            self.sock = FakeSocket()
            self.fp = SimpleNamespace(raw=SimpleNamespace(_sock=self.sock))
            self.chunks = iter((b"one", b"two", b""))

        def read1(self, size):
            return next(self.chunks)

    response = FakeResponse()
    sink = []
    ticks = iter((10.0, 10.25, 10.5))
    monkeypatch.setattr(cli, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    api_class._read_stream(response, sink, deadline=11.0)
    assert sink == [b"one", b"two"]
    assert response.sock.timeouts == [1.0, 0.75, 0.5]


def test_adapter_respects_persistent_cli_operator_disable(tmp_path):
    client = make_client(tmp_path)
    with patch.object(client._cli, "load_rotation", return_value={"operator_disabled": ["acct2"]}):
        assert client._active_accounts() == ("acct1",)
        try:
            client._validate_create_account("acct2")
        except SessionOpsError as exc:
            assert exc.code == "RESOURCE_EXHAUSTED"
            assert "operator-disabled" in str(exc)
        else:
            raise AssertionError("adapter ignored the persistent CLI operator disable")


def test_adapter_pins_cli_auth_root_to_canonical_vault_despite_legacy_env(tmp_path, monkeypatch):
    client = make_client(tmp_path)
    legacy = tmp_path / "legacy-auth"
    legacy.mkdir()
    monkeypatch.setenv("CHATGPT_AUTH_DIR", str(legacy))
    cli = client._load_cli()
    assert cli._auth_base() == str(client.accounts_dir.parent)
    assert cli.BASE == str(client.runtime_dir)


def test_read_only_vault_credentials_are_accepted_and_new_accounts_are_discovered(tmp_path):
    client = make_client(tmp_path)
    # The vault is intentionally not writable by SO-MCP; runtime state is.
    for account in ("acct1", "acct2", "acct4"):
        root = client.accounts_dir / account
        (root / "cookies.json").chmod(0o440)
        (root / "access_token.txt").chmod(0o440)
    assert client._active_accounts() == ("acct1", "acct2")

    new = client.accounts_dir / "acct10"
    new.mkdir()
    (new / "cookies.json").write_text(
        json.dumps([{"name": "session", "value": "new-cookie", "domain": ".chatgpt.com"}]),
        encoding="utf-8",
    )
    (new / "access_token.txt").write_text("new-token", encoding="utf-8")
    (new / "cookies.json").chmod(0o440)
    (new / "access_token.txt").chmod(0o440)

    assert client._active_accounts() == ("acct1", "acct2", "acct10")
    runtime_cookie = client.runtime_dir / "accounts" / "acct10" / "cookies.json"
    assert runtime_cookie.is_symlink()
    assert runtime_cookie.resolve() == (new / "cookies.json").resolve()


def test_legacy_root_acct1_credentials_are_mirrored_when_canonical_dir_is_absent(tmp_path):
    client = make_client(tmp_path)
    acct1 = client.accounts_dir / "acct1"
    legacy_cookie = client.accounts_dir.parent / "cookies.json"
    legacy_token = client.accounts_dir.parent / "access_token.txt"
    (acct1 / "cookies.json").replace(legacy_cookie)
    (acct1 / "access_token.txt").replace(legacy_token)
    acct1.rmdir()

    client._sync_runtime_accounts()
    runtime_cookie = client.runtime_dir / "accounts" / "acct1" / "cookies.json"
    runtime_token = client.runtime_dir / "accounts" / "acct1" / "access_token.txt"
    assert runtime_cookie.is_symlink() and runtime_cookie.resolve() == legacy_cookie.resolve()
    assert runtime_token.is_symlink() and runtime_token.resolve() == legacy_token.resolve()
    assert "acct1" in client._active_accounts()


def test_runtime_account_directory_symlink_is_rejected(tmp_path):
    client = make_client(tmp_path)
    external = tmp_path / "external-account"
    external.mkdir()
    vault_account = client.accounts_dir / "acct10"
    vault_account.mkdir()
    (vault_account / "cookies.json").write_text(
        json.dumps([{"name": "session", "value": "x", "domain": ".chatgpt.com"}]),
        encoding="utf-8",
    )
    (vault_account / "access_token.txt").write_text("token", encoding="utf-8")
    runtime_account = client.runtime_dir / "accounts" / "acct10"
    runtime_account.symlink_to(external, target_is_directory=True)
    try:
        client._sync_runtime_accounts()
    except SessionOpsError as exc:
        assert "must not be a symlink" in str(exc)
    else:
        raise AssertionError("runtime account directory symlink was accepted")


def test_cookie_warmup_atomic_replace_keeps_vault_read_only(tmp_path):
    client = make_client(tmp_path)
    vault_cookie = client.accounts_dir / "acct1" / "cookies.json"
    runtime_cookie = client.runtime_dir / "accounts" / "acct1" / "cookies.json"
    assert runtime_cookie.is_symlink()
    original = vault_cookie.read_text(encoding="utf-8")
    updated = [{"name": "session", "value": "warmed-cookie", "domain": ".chatgpt.com"}]
    client._cli._save_json(str(runtime_cookie), updated)
    assert not runtime_cookie.is_symlink()
    assert vault_cookie.read_text(encoding="utf-8") == original
    client._sync_runtime_accounts()
    assert json.loads(runtime_cookie.read_text(encoding="utf-8")) == updated
