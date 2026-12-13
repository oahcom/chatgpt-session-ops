from __future__ import annotations

import gc
import json
import os
from pathlib import Path
import threading
import time
from unittest.mock import patch

import pytest

import src.session_ops.chatgpt_direct_client as direct_client_module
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


def test_emergency_quarantine_survives_restart_when_sqlite_fallback_fails(tmp_path):
    client = make_client(tmp_path)
    try:
        with patch.object(client, "_connect", side_effect=OSError("sqlite unavailable")):
            client._quarantine_account("acct1", "429 cooldown persistence failed")
        assert (client.runtime_dir / "account-quarantine.json").is_file()
        assert "acct1" not in client._active_accounts()
        database_path = client.database_path
        repository_root = client.repository_root
        accounts_dir = client.accounts_dir
        runtime_dir = client.runtime_dir
    finally:
        client.stop()

    restarted = ChatGPTDirectClient(
        database_path,
        repository_root=repository_root,
        accounts_dir=accounts_dir,
        runtime_dir=runtime_dir,
    )
    try:
        assert "acct1" not in restarted._active_accounts()
        assert restarted._active_accounts() == ("acct2",)
    finally:
        restarted.stop()


def test_rotation_state_corruption_fails_closed_before_account_admission(tmp_path):
    client = make_client(tmp_path)
    try:
        Path(client._cli.ROTATION_FILE).write_text("{broken", encoding="utf-8")
        with patch.object(client._cli, "send_prompt") as send_prompt:
            try:
                client._active_accounts()
            except SessionOpsError as exc:
                assert exc.code == "DEPENDENCY_UNAVAILABLE"
            else:
                raise AssertionError("corrupt rotation state must not become an empty healthy state")
            send_prompt.assert_not_called()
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


@pytest.mark.parametrize(
    "deadline",
    ["NaN", "Infinity", "-Infinity", "\"NaN\"", "1" + "0" * 400],
)
def test_emergency_quarantine_rejects_non_finite_or_non_numeric_deadlines(tmp_path, deadline):
    client = make_client(tmp_path)
    runtime_dir = client.runtime_dir
    database_path = client.database_path
    repository_root = client.repository_root
    accounts_dir = client.accounts_dir
    client.stop()
    (runtime_dir / "account-quarantine.json").write_text(
        '{"version":1,"accounts":{"acct1":{"until":%s}}}' % deadline,
        encoding="utf-8",
    )
    os.chmod(runtime_dir / "account-quarantine.json", 0o600)
    with pytest.raises(SessionOpsError) as exc:
        ChatGPTDirectClient(
            database_path,
            repository_root=repository_root,
            accounts_dir=accounts_dir,
            runtime_dir=runtime_dir,
        )
    assert exc.value.code == "DEPENDENCY_UNAVAILABLE"


def test_emergency_quarantine_rejects_dangling_symlink(tmp_path):
    client = make_client(tmp_path)
    runtime_dir = client.runtime_dir
    database_path = client.database_path
    repository_root = client.repository_root
    accounts_dir = client.accounts_dir
    client.stop()
    (runtime_dir / "account-quarantine.json").symlink_to(runtime_dir / "missing-target")
    with pytest.raises(SessionOpsError) as exc:
        ChatGPTDirectClient(
            database_path,
            repository_root=repository_root,
            accounts_dir=accounts_dir,
            runtime_dir=runtime_dir,
        )
    assert exc.value.code == "DEPENDENCY_UNAVAILABLE"


def test_emergency_quarantine_rejects_insecure_marker_permissions(tmp_path):
    client = make_client(tmp_path)
    client._quarantine_account("acct1", "429 cooldown persistence failed")
    runtime_dir = client.runtime_dir
    database_path = client.database_path
    repository_root = client.repository_root
    accounts_dir = client.accounts_dir
    client.stop()
    os.chmod(runtime_dir / "account-quarantine.json", 0o644)
    with pytest.raises(SessionOpsError) as exc:
        ChatGPTDirectClient(
            database_path,
            repository_root=repository_root,
            accounts_dir=accounts_dir,
            runtime_dir=runtime_dir,
        )
    assert exc.value.code == "DEPENDENCY_UNAVAILABLE"


def test_rotation_state_rejects_dangling_symlink(tmp_path):
    client = make_client(tmp_path)
    try:
        Path(client._cli.ROTATION_FILE).symlink_to(tmp_path / "missing-rotation-target")
        with pytest.raises(SessionOpsError) as exc:
            client._active_accounts()
        assert exc.value.code == "DEPENDENCY_UNAVAILABLE"
    finally:
        client.stop()


@pytest.mark.parametrize(
    "rotation_json",
    [
        '{"operator_disabled":"acct1"}',
        '{"operator_disabled":["acct1"],"unavailable":"acct2"}',
        '{"unavailable":{"acct1":{"epoch":NaN,"ttl":180}}}',
        '{"unavailable":{"acct1":{"epoch":1,"ttl":Infinity}}}',
        '{"unavailable":{"acct1":{"epoch":1,"ttl":0}}}',
    ],
)
def test_rotation_state_rejects_malformed_account_admission_fields(tmp_path, rotation_json):
    client = make_client(tmp_path)
    try:
        Path(client._cli.ROTATION_FILE).write_text(rotation_json, encoding="utf-8")
        with pytest.raises(SessionOpsError) as exc:
            client._active_accounts()
        assert exc.value.code == "DEPENDENCY_UNAVAILABLE"
    finally:
        client.stop()


def test_gc_finalizer_keeps_owner_lock_until_both_flocks_are_released(tmp_path, monkeypatch):
    client = make_client(tmp_path)
    database_path = tmp_path / "replacement.sqlite3"
    repository_root = client.repository_root
    accounts_dir = client.accounts_dir
    runtime_dir = client.runtime_dir
    holder = [client]
    del client

    entered_release = threading.Event()
    allow_release = threading.Event()
    original_release = direct_client_module._release_process_lock_files

    def blocked_release(lock_files):
        entered_release.set()
        if not allow_release.wait(5):
            raise AssertionError("finalizer did not receive permission to release its locks")
        original_release(lock_files)

    monkeypatch.setattr(
        direct_client_module, "_release_process_lock_files", blocked_release
    )

    def collect_owner():
        holder.clear()
        gc.collect()

    collector = threading.Thread(target=collect_owner)
    collector.start()
    try:
        assert entered_release.wait(3), "GC finalizer did not begin lock release"
        with pytest.raises(SessionOpsError) as exc:
            ChatGPTDirectClient(
                database_path,
                repository_root=repository_root,
                accounts_dir=accounts_dir,
                runtime_dir=runtime_dir,
            )
        assert exc.value.code == "SERVICE_UNAVAILABLE"
    finally:
        allow_release.set()
        collector.join(timeout=5)
    assert not collector.is_alive()

    monkeypatch.setattr(
        direct_client_module, "_release_process_lock_files", original_release
    )
    replacement = ChatGPTDirectClient(
        database_path,
        repository_root=repository_root,
        accounts_dir=accounts_dir,
        runtime_dir=runtime_dir,
    )
    replacement.stop()
