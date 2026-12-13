"""Shared test helpers and autouse fixtures for ChatGPTDirectClient tests."""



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
    """Provide the CLI locking interface without filesystem locking in unit fakes."""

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
            # Some claim-race tests replace the already-shutdown executor with
            # a lightweight recorder; release only the lifecycle locks there.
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


def _run_auto_create_terminal_result(tmp_path, exit_code, terminal_cause, outcomes=None):
    client = make_client(tmp_path)
    client._validate_create_account = lambda _requested: ("acct1", "acct2")

    class DeferredExecutor:
        def submit(self, function, *args):
            return None

    client._executor.shutdown(wait=True)
    client._executor = DeferredExecutor()

    class FakeCli(_FakeCliAccountSubmitLockMixin):
        ROTATION_PRIMARY = ()

        @staticmethod
        def load_rotation():
            return {"last": None}

        @staticmethod
        def create_chat_rotating(prompt_path, result_out=None, **kwargs):
            if terminal_cause == "OUTCOME_UNKNOWN":
                context = kwargs["work_item_context"]
                context["before_post"]("acct1", "123e4567-e89b-42d3-a456-426614174099")
            if result_out is not None:
                result_out.update({"terminal_cause": terminal_cause, "outcomes": outcomes or {}})
            return exit_code

    client._cli = FakeCli()
    queued = client.enqueue(
        principal_id="p1", tenant_id="t1", operation="session.create",
        arguments={"account": "auto"}, idempotency_key=f"auto-create-{terminal_cause}",
    )
    with patch.dict(os.environ, {}, clear=False):
        client._execute_job(queued["job_id"])
    return client.get_job(principal_id="p1", tenant_id="t1", job_id=queued["job_id"])


def _assert_requirements_403_is_permission_denied(tmp_path, operation):
    client = make_client(tmp_path)

    class DeferredExecutor:
        def submit(self, function, *args):
            return None

    client._executor.shutdown(wait=True)
    client._executor = DeferredExecutor()

    class FakeApi:
        account = "acct1"
        last_status = 403
        last_send_certainty = "NOT_SUBMITTED"
        last_send_stage = "requirements"

    api = FakeApi()
    arguments = {"account": "acct1"}
    if operation == "session.create":
        class FakeCli(_FakeCliAccountSubmitLockMixin):
            ROTATION_PRIMARY = ("acct1",)

            @staticmethod
            def load_rotation():
                return {"last": None}

            @staticmethod
            def create_chat_rotating(prompt_path, result_out=None, **kwargs):
                result_out.update({"terminal_cause": "ANON_FALLBACK_BLOCKED", "outcomes": {"acct1": 403}})
                return 1

        client._cli = FakeCli()
        client._validate_create_account = lambda _requested: ("acct1",)
    else:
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
                return 403, None, None

        client._cli = FakeCli()
        client._active_accounts = lambda: ("acct1",)
        client._store_owner("conv-403", "t1", "p1", "acct1")
        arguments.update({"conversation_id": "conv-403", "prompt": "test"})

    queued = client.enqueue(
        principal_id="p1", tenant_id="t1", operation=operation,
        arguments=arguments, idempotency_key=f"requirements-403-{operation}",
    )
    with patch.dict(os.environ, {}, clear=False):
        client._execute_job(queued["job_id"])

    job = client.get_job(principal_id="p1", tenant_id="t1", job_id=queued["job_id"])
    assert job["status"] == "failed"
    assert job["error"]["code"] == "PERMISSION_DENIED"
    assert job["outcome_unknown"] is False
    assert job["error"]["retryable"] is False
