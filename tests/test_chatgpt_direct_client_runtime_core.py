import json
import logging
import contextlib
import gc
import hashlib
import subprocess
import sys
import os
import sqlite3
import threading
import time

import pytest

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import src.session_ops.chatgpt_direct_client as direct_client_module
from src.session_ops.chatgpt_direct_client import (
    _ACTIVE_DIRECT_CLIENTS,
    CHATGPT_READ_HTTP_TIMEOUT_SECONDS,
    ChatGPTDirectClient,
    SessionOpsError,
)

class _FakeCliAccountSubmitLockMixin:
    @staticmethod
    def account_submit_lock_path(account):
        return None

    @staticmethod
    def account_submit_lock(account, timeout=None):
        return contextlib.nullcontext()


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


@pytest.mark.parametrize(
    "marker_json",
    [
        '{"version":2,"accounts":{}}',
        '{"version":1,"accounts":[]}',
        '{"version":1,"accounts":{"invalid":{"until":9999999999}}}',
        '{"version":1,"accounts":{"acct1":{"until":true}}}',
        '{"version":1,"accounts":{"acct1":{"until":9999999999,"reason":7}}}',
    ],
)
def test_emergency_quarantine_rejects_invalid_schema_and_entries(tmp_path, marker_json):
    client = make_client(tmp_path)
    runtime_dir = client.runtime_dir
    database_path = client.database_path
    repository_root = client.repository_root
    accounts_dir = client.accounts_dir
    client.stop()
    (runtime_dir / "account-quarantine.json").write_text(marker_json, encoding="utf-8")
    os.chmod(runtime_dir / "account-quarantine.json", 0o600)
    with pytest.raises(SessionOpsError) as exc:
        ChatGPTDirectClient(
            database_path,
            repository_root=repository_root,
            accounts_dir=accounts_dir,
            runtime_dir=runtime_dir,
        )
    assert exc.value.code == "DEPENDENCY_UNAVAILABLE"


def test_emergency_quarantine_rejects_wrong_owner(tmp_path):
    client = make_client(tmp_path)
    client._quarantine_account("acct1", "429 cooldown persistence failed")
    expected_uid = os.geteuid()
    try:
        with patch("src.session_ops.chatgpt_direct_client.os.geteuid", return_value=expected_uid + 1):
            with pytest.raises(SessionOpsError) as exc:
                client._read_emergency_quarantine()
        assert exc.value.code == "DEPENDENCY_UNAVAILABLE"
    finally:
        client.stop()


def test_runtime_directory_is_tightened_before_cli_locking(tmp_path):
    client = make_client(tmp_path)
    runtime_dir = client.runtime_dir
    database_path = client.database_path
    repository_root = client.repository_root
    accounts_dir = client.accounts_dir
    client.stop()
    os.chmod(runtime_dir, 0o755)
    replacement = ChatGPTDirectClient(
        database_path,
        repository_root=repository_root,
        accounts_dir=accounts_dir,
        runtime_dir=runtime_dir,
    )
    try:
        assert runtime_dir.stat().st_mode & 0o777 == 0o700
    finally:
        replacement.stop()


def test_runtime_directory_tightening_cannot_follow_a_replaced_path(tmp_path, monkeypatch):
    client = make_client(tmp_path)
    runtime_dir = client.runtime_dir
    database_path = client.database_path
    repository_root = client.repository_root
    accounts_dir = client.accounts_dir
    client.stop()
    os.chmod(runtime_dir, 0o755)
    external = tmp_path / "external-runtime"
    external.mkdir(mode=0o755)
    pinned = tmp_path / "runtime-pinned"
    original_fchmod = os.fchmod
    swapped = False

    def race_path_fchmod(fd, mode):
        nonlocal swapped
        result = original_fchmod(fd, mode)
        if mode == 0o700 and not swapped:
            # Replace the path after the runtime directory is pinned/open.
            # The implementation must chmod the held directory fd and reject
            # the changed pathname, never follow the new symlink target.
            runtime_dir.rename(pinned)
            runtime_dir.symlink_to(external, target_is_directory=True)
            swapped = True
        return result

    monkeypatch.setattr(os, "fchmod", race_path_fchmod)
    try:
        with pytest.raises(SessionOpsError) as exc:
            ChatGPTDirectClient(
                database_path,
                repository_root=repository_root,
                accounts_dir=accounts_dir,
                runtime_dir=runtime_dir,
            )
        assert exc.value.code == "DEPENDENCY_UNAVAILABLE"
        assert swapped
        assert runtime_dir.is_symlink()
        assert external.stat().st_mode & 0o777 == 0o755
        assert pinned.stat().st_mode & 0o777 == 0o700
    finally:
        if runtime_dir.is_symlink():
            runtime_dir.unlink()
        if pinned.exists():
            pinned.rename(runtime_dir)


def test_process_global_cli_runtime_rejects_second_client_instance(tmp_path):
    first = make_client(tmp_path)
    second_database = tmp_path / "second.sqlite3"
    try:
        with pytest.raises(SessionOpsError) as exc:
            ChatGPTDirectClient(
                second_database,
                repository_root=first.repository_root,
                accounts_dir=first.accounts_dir,
                runtime_dir=first.runtime_dir,
            )
        assert exc.value.code == "SERVICE_UNAVAILABLE"
        with pytest.raises(SessionOpsError) as different_runtime:
            ChatGPTDirectClient(
                tmp_path / "third.sqlite3",
                repository_root=first.repository_root,
                accounts_dir=first.accounts_dir,
                runtime_dir=tmp_path / "other-runtime",
            )
        assert different_runtime.value.code == "SERVICE_UNAVAILABLE"
    finally:
        first.stop()

    # The process-global CLI owner is released only after stop completes.
    second = ChatGPTDirectClient(
        second_database,
        repository_root=Path(__file__).resolve().parents[1],
        accounts_dir=tmp_path / "accounts",
        runtime_dir=tmp_path / "runtime",
    )
    second.stop()


def test_stop_releases_process_cli_owner_when_flock_unlock_raises(tmp_path, monkeypatch):
    client = make_client(tmp_path)
    runtime_dir = client.runtime_dir
    repository_root = client.repository_root
    accounts_dir = client.accounts_dir
    database_path = tmp_path / "replacement-after-unlock-error.sqlite3"
    original_flock = __import__("fcntl").flock

    def fail_unlock(fd, operation):
        if operation == __import__("fcntl").LOCK_UN:
            raise OSError("injected flock unlock failure")
        return original_flock(fd, operation)

    monkeypatch.setattr("src.session_ops.chatgpt_direct_client.fcntl.flock", fail_unlock)
    with pytest.raises(OSError, match="injected flock unlock failure"):
        client.stop()

    # Closing the old descriptor releases the kernel flock; the Python
    # process-global owner must be released even though explicit unlock failed.
    monkeypatch.undo()
    replacement = ChatGPTDirectClient(
        database_path,
        repository_root=repository_root,
        accounts_dir=accounts_dir,
        runtime_dir=runtime_dir,
    )
    replacement.stop()


def test_create_429_cooldown_persistence_failure_quarantines_without_unknown(tmp_path):
    client = make_client(tmp_path)
    previous = {"last": {"conv_id": "old"}}
    failure = {
        "account": "acct2",
        "stage": "requirements",
        "submitted": False,
        "status": 429,
        "cooldown_persisted": False,
        "cooldown_seconds": 9,
    }
    quarantine_started = time.time()
    with patch.object(client, "_validate_create_account", return_value=("acct1", "acct2")), \
            patch.object(client._cli, "load_rotation", return_value=previous) as load_rotation, \
            patch.object(client._cli, "create_chat_rotating", return_value=5), \
            patch.object(client._cli, "LAST_CREATE_FAILURE", failure, create=True):
        with pytest.raises(SessionOpsError) as raised:
            client._run_operation({
                "operation": "session.create",
                "requested_account": "acct2",
                "prompt_path": str(tmp_path / "prompt.txt"),
                "tenant_id": "tenant",
                "principal_id": "principal",
                "job_id": "job-create-429-cooldown-persist-failure",
            })

    assert raised.value.code == "RESOURCE_EXHAUSTED"
    assert raised.value.retryable is False
    assert "before conversation POST" in str(raised.value)
    assert client._account_health("acct2")[0] == "cooldown_persistence_failed"
    assert client._account_health("acct1")[0] == "active"
    assert client._account_health("acct2")[1].startswith("requirements HTTP 429")
    assert quarantine_started + 8 <= client._emergency_quarantine_deadlines["acct2"] <= quarantine_started + 10
    load_rotation.assert_called_once()  # do not re-read the failed rotation file after exit 5


def test_explicit_create_requirements_failure_is_dependency_not_unknown(tmp_path):
    client = make_client(tmp_path)
    previous = {"last": {"conv_id": "old"}}
    with patch.object(client._cli, "load_rotation", side_effect=[
        {"operator_disabled": []}, previous, previous
    ]), patch.object(client._cli, "create_chat_rotating", return_value=4):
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
            assert exc.retryable is True
            assert "no remote session create was submitted" in str(exc)
        else:
            raise AssertionError("pre-POST requirements failure was misreported as success")
    assert client._cli.ROTATION_PRIMARY is None


def test_active_accounts_accepts_read_only_credentials(tmp_path):
    client = make_client(tmp_path)
    real_access = os.access

    def read_only_access(path, mode, *args, **kwargs):
        if Path(path).name in {"cookies.json", "access_token.txt"} and mode & os.W_OK:
            return False
        return real_access(path, mode, *args, **kwargs)

    with patch(
        "src.session_ops.chatgpt_direct_client.os.access",
        side_effect=read_only_access,
    ):
        assert client._active_accounts() == ("acct1", "acct2")


def test_create_requirements_failure_is_retryable_and_not_outcome_unknown(tmp_path):
    client = make_client(tmp_path)

    class DeferredExecutor:
        def submit(self, function, *args):
            return None

    client._executor.shutdown(wait=True)
    client._executor = DeferredExecutor()
    client._validate_create_account = lambda _requested: ("acct1",)

    class FakeCli(_FakeCliAccountSubmitLockMixin):
        ROTATION_PRIMARY = ("acct1",)

        @staticmethod
        def load_rotation():
            return {"last": None}

        @staticmethod
        def create_chat_rotating(prompt_path, result_out=None, **kwargs):
            result_out.update({"terminal_cause": "ANON_FALLBACK_BLOCKED", "outcomes": {"acct1": 503}})
            return 1

    client._cli = FakeCli()
    queued = client.enqueue(
        principal_id="p1", tenant_id="t1", operation="session.create",
        arguments={"account": "acct1"}, idempotency_key="pre-post-create",
    )
    with patch.dict(os.environ, {}, clear=False):
        client._execute_job(queued["job_id"])
    job = client.get_job(principal_id="p1", tenant_id="t1", job_id=queued["job_id"])
    assert job["status"] == "failed"
    assert job["outcome_unknown"] is False
    assert job["error"] == {"code": "DEPENDENCY_UNAVAILABLE", "retryable": True}


def test_send_requirements_exception_is_retryable_and_not_outcome_unknown(tmp_path):
    client = make_client(tmp_path)

    class DeferredExecutor:
        def submit(self, function, *args):
            return None

    client._executor.shutdown(wait=True)
    client._executor = DeferredExecutor()
    client._store_owner("conv-1", "t1", "p1", "acct1")
    client._active_accounts = lambda: ("acct1",)

    class FakeApi:
        account = "acct1"
        last_send_certainty = "NOT_SUBMITTED"
        last_send_stage = "requirements"
        last_status = 0

    api = FakeApi()

    def fail_before_post(*args, **kwargs):
        raise RuntimeError("requirements token unavailable")

    class FakeCli(_FakeCliAccountSubmitLockMixin):
        @staticmethod
        def load_rotation():
            return {"unavailable": {}}

        @staticmethod
        def is_unavailable(rotation, account):
            return False

        @staticmethod
        def ChatGPTAPI(account):
            return api

        @staticmethod
        def send_prompt(*args, **kwargs):
            return fail_before_post(*args, **kwargs)

    client._cli = FakeCli()
    queued = client.enqueue(
        principal_id="p1", tenant_id="t1", operation="session.send",
        arguments={"account": "acct1", "conversation_id": "conv-1", "prompt": "test"},
        idempotency_key="pre-post-send",
    )
    with patch.dict(os.environ, {}, clear=False):
        client._execute_job(queued["job_id"])
    job = client.get_job(principal_id="p1", tenant_id="t1", job_id=queued["job_id"])
    assert job["status"] == "failed"
    assert job["outcome_unknown"] is False
    assert job["error"] == {"code": "DEPENDENCY_UNAVAILABLE", "retryable": True}


