import json
import os
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient, SessionOpsError
from src.session_ops.mcp_events import MCPEventsStore
from tests.test_chatgpt_direct_client import make_client


def _write_fatal_marker(runtime_dir: Path, payload: object, mode: int = 0o600) -> Path:
    runtime_dir.mkdir(parents=True, exist_ok=True)
    fatal_path = runtime_dir / ".account-quarantine-fatal"
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    fatal_path.write_text(text, encoding="utf-8")
    os.chmod(fatal_path, mode)
    return fatal_path


def test_startup_reconciles_single_account_401_fatal_marker_and_keeps_healthy_accounts(tmp_path):
    client = make_client(tmp_path)
    database_path = client.database_path
    repository_root = client.repository_root
    accounts_dir = client.accounts_dir
    runtime_dir = client.runtime_dir
    client.stop()

    fatal_path = _write_fatal_marker(
        runtime_dir,
        {
            "account": "acct1",
            "reason": "session.create GET reconciliation upstream HTTP 401; credentials rejected",
            "created_at": "2026-12-11T10:25:32Z",
        },
    )

    restarted = ChatGPTDirectClient(
        database_path,
        repository_root=repository_root,
        accounts_dir=accounts_dir,
        runtime_dir=runtime_dir,
    )
    try:
        assert not fatal_path.exists()
        assert restarted._active_accounts() == ("acct2",)
        state, reason = restarted._account_health("acct1")
        assert state == "auth_unavailable"
        assert "HTTP 401" in reason
    finally:
        restarted.stop()


def test_startup_reconciles_single_account_cooldown_fatal_marker(tmp_path):
    client = make_client(tmp_path)
    database_path = client.database_path
    repository_root = client.repository_root
    accounts_dir = client.accounts_dir
    runtime_dir = client.runtime_dir
    client.stop()

    fatal_path = _write_fatal_marker(
        runtime_dir,
        {
            "account": "acct1",
            "reason": "429 cooldown persistence failed",
            "created_at": "2026-12-11T10:25:32Z",
        },
    )

    restarted = ChatGPTDirectClient(
        database_path,
        repository_root=repository_root,
        accounts_dir=accounts_dir,
        runtime_dir=runtime_dir,
    )
    try:
        assert not fatal_path.exists()
        assert restarted._active_accounts() == ("acct2",)
        state, _ = restarted._account_health("acct1")
        assert state == "cooldown_persistence_failed"
    finally:
        restarted.stop()


def test_startup_fails_closed_and_keeps_marker_when_reconcile_db_write_fails(tmp_path):
    client = make_client(tmp_path)
    database_path = client.database_path
    repository_root = client.repository_root
    accounts_dir = client.accounts_dir
    runtime_dir = client.runtime_dir
    client.stop()

    fatal_path = _write_fatal_marker(
        runtime_dir,
        {
            "account": "acct1",
            "reason": "session.create GET reconciliation upstream HTTP 401; credentials rejected",
            "created_at": "2026-12-11T10:25:32Z",
        },
    )

    real_connect = ChatGPTDirectClient._connect

    class _ReadOnlyHealthConn:
        def __init__(self, inner):
            self._inner = inner

        def __enter__(self):
            self._inner.__enter__()
            return self

        def __exit__(self, exc_type, exc, tb):
            return self._inner.__exit__(exc_type, exc, tb)

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def execute(self, sql, params=()):
            if "INSERT INTO chatgpt_account_health" in sql:
                raise sqlite3.OperationalError("attempt to write a readonly database")
            return self._inner.execute(sql, params)

    with (
        patch.object(
            ChatGPTDirectClient,
            "_connect",
            side_effect=lambda self_cli: _ReadOnlyHealthConn(real_connect(self_cli)),
            autospec=True,
        ),
        pytest.raises(SessionOpsError) as exc,
    ):
        ChatGPTDirectClient(
            database_path,
            repository_root=repository_root,
            accounts_dir=accounts_dir,
            runtime_dir=runtime_dir,
        )
    assert exc.value.code == "DEPENDENCY_UNAVAILABLE"
    assert fatal_path.is_file()


@pytest.mark.parametrize(
    "bad_payload",
    [
        "{broken-json",
        json.dumps({"account": "invalid_acct", "reason": "401"}),
        json.dumps({"account": "acct1", "reason": 123}),
    ],
)
def test_startup_fails_closed_on_malformed_fatal_marker(tmp_path, bad_payload):
    client = make_client(tmp_path)
    database_path = client.database_path
    repository_root = client.repository_root
    accounts_dir = client.accounts_dir
    runtime_dir = client.runtime_dir
    client.stop()

    _write_fatal_marker(runtime_dir, bad_payload)

    with pytest.raises(SessionOpsError) as exc:
        ChatGPTDirectClient(
            database_path,
            repository_root=repository_root,
            accounts_dir=accounts_dir,
            runtime_dir=runtime_dir,
        )
    assert exc.value.code == "DEPENDENCY_UNAVAILABLE"


def test_startup_fails_closed_on_symlink_fatal_marker(tmp_path):
    client = make_client(tmp_path)
    database_path = client.database_path
    repository_root = client.repository_root
    accounts_dir = client.accounts_dir
    runtime_dir = client.runtime_dir
    client.stop()

    os.symlink(tmp_path / "nonexistent-target", runtime_dir / ".account-quarantine-fatal")

    with pytest.raises(SessionOpsError) as exc:
        ChatGPTDirectClient(
            database_path,
            repository_root=repository_root,
            accounts_dir=accounts_dir,
            runtime_dir=runtime_dir,
        )
    assert exc.value.code == "DEPENDENCY_UNAVAILABLE"


def test_events_store_init_retries_transient_begin_immediate_lock(tmp_path):
    db_path = str(tmp_path / "events.sqlite3")
    key = b"\x01" * 32
    # Bootstrap once so the DB exists.
    MCPEventsStore(db_path, encryption_key=key)

    real_connect = MCPEventsStore._connect
    attempts = {"begin_immediate": 0}

    class _FlakyBeginImmediateConn:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def execute(self, sql, params=()):
            if sql.strip().upper() == "BEGIN IMMEDIATE":
                attempts["begin_immediate"] += 1
                if attempts["begin_immediate"] <= 2:
                    raise sqlite3.OperationalError("database is locked")
            return self._inner.execute(sql, params)

    with (
        patch.object(
            MCPEventsStore,
            "_connect",
            side_effect=lambda self_store: _FlakyBeginImmediateConn(real_connect(self_store)),
            autospec=True,
        ),
        patch("src.session_ops.events_store.schema_init.time.sleep") as mock_sleep,
    ):
        store = MCPEventsStore(db_path, encryption_key=key)

    assert store is not None
    assert attempts["begin_immediate"] == 3
    assert mock_sleep.call_count == 2


def test_events_store_init_raises_after_begin_immediate_retries_exhausted(tmp_path):
    db_path = str(tmp_path / "events.sqlite3")
    key = b"\x01" * 32
    MCPEventsStore(db_path, encryption_key=key)

    real_connect = MCPEventsStore._connect
    attempts = {"begin_immediate": 0}

    class _AlwaysLockedBeginImmediateConn:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def execute(self, sql, params=()):
            if sql.strip().upper() == "BEGIN IMMEDIATE":
                attempts["begin_immediate"] += 1
                raise sqlite3.OperationalError("database is locked")
            return self._inner.execute(sql, params)

    with (
        patch.object(
            MCPEventsStore,
            "_connect",
            side_effect=lambda self_store: _AlwaysLockedBeginImmediateConn(real_connect(self_store)),
            autospec=True,
        ),
        patch("src.session_ops.events_store.schema_init.time.sleep"),
        pytest.raises(sqlite3.OperationalError, match="database is locked"),
    ):
        MCPEventsStore(db_path, encryption_key=key)

    assert attempts["begin_immediate"] > 1
