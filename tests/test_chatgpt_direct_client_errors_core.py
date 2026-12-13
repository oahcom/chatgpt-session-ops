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
                kwargs["work_item_context"]["before_post"]("acct1", "123e4567-e89b-42d3-a456-426614174099")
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


def test_send_failure_after_post_may_have_started_remains_outcome_unknown(tmp_path):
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
        last_send_certainty = "UNKNOWN"
        last_send_stage = "conversation_post"

    api = FakeApi()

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
            return 0, None, None

    client._cli = FakeCli()
    queued = client.enqueue(
        principal_id="p1", tenant_id="t1", operation="session.send",
        arguments={"account": "acct1", "conversation_id": "conv-1", "prompt": "test"},
        idempotency_key="post-uncertain-send",
    )
    with patch.dict(os.environ, {}, clear=False):
        client._execute_job(queued["job_id"])
    job = client.get_job(principal_id="p1", tenant_id="t1", job_id=queued["job_id"])
    assert job["status"] == "failed"
    assert job["outcome_unknown"] is True
    assert job["error"] == {"code": "OUTCOME_UNKNOWN", "retryable": False}


def test_auto_create_all_pre_submit_failures_are_retryable(tmp_path):
    job = _run_auto_create_terminal_result(tmp_path, 1, "ALL_ACCOUNTS_FAILED")
    assert job["status"] == "failed"
    assert job["outcome_unknown"] is False
    assert job["error"] == {"code": "DEPENDENCY_UNAVAILABLE", "retryable": True}


def test_auto_create_http_413_is_terminal_not_outcome_unknown(tmp_path):
    job = _run_auto_create_terminal_result(tmp_path, 1, "HTTP_413")
    assert job["status"] == "failed"
    assert job["outcome_unknown"] is False
    assert job["error"] == {"code": "RESOURCE_EXHAUSTED", "retryable": False}


def test_auto_create_unknown_outcome_remains_non_retryable(tmp_path):
    job = _run_auto_create_terminal_result(tmp_path, 2, "OUTCOME_UNKNOWN")
    assert job["status"] == "failed"
    assert job["outcome_unknown"] is True
    assert job["error"] == {"code": "OUTCOME_UNKNOWN", "retryable": False}


def test_create_requirements_429_is_retryable_resource_exhausted(tmp_path):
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
            result_out.update({"terminal_cause": "ANON_FALLBACK_BLOCKED", "outcomes": {"acct1": 429}})
            return 1

    client._cli = FakeCli()
    queued = client.enqueue(
        principal_id="p1", tenant_id="t1", operation="session.create",
        arguments={"account": "acct1"}, idempotency_key="requirements-429-create",
    )
    with patch.dict(os.environ, {}, clear=False):
        client._execute_job(queued["job_id"])
    job = client.get_job(principal_id="p1", tenant_id="t1", job_id=queued["job_id"])
    assert job["status"] == "failed"
    assert job["outcome_unknown"] is False
    assert job["error"] == {"code": "RESOURCE_EXHAUSTED", "retryable": True}


def test_auto_create_all_429_maps_to_retryable_resource_exhausted(tmp_path):
    job = _run_auto_create_terminal_result(
        tmp_path, 1, "ANON_FALLBACK_BLOCKED", {"acct1": 429, "acct2": 429}
    )
    assert job["status"] == "failed"
    assert job["outcome_unknown"] is False
    assert job["error"] == {"code": "RESOURCE_EXHAUSTED", "retryable": True}


def test_get_job_is_scoped_to_exact_tenant_and_principal(tmp_path):
    client = make_client(tmp_path)

    class DeferredExecutor:
        def submit(self, function, *args):
            return None

    client._executor.shutdown(wait=True)
    client._executor = DeferredExecutor()
    queued = client.enqueue(
        principal_id="principal-a", tenant_id="tenant-a", operation="session.create",
        arguments={"account": "acct1"}, idempotency_key="job-owner-boundary",
    )
    assert client.get_job(
        principal_id="principal-a", tenant_id="tenant-a", job_id=queued["job_id"]
    )["job_id"] == queued["job_id"]
    for principal_id, tenant_id in (
        ("principal-b", "tenant-a"), ("principal-a", "tenant-b")
    ):
        try:
            client.get_job(principal_id=principal_id, tenant_id=tenant_id, job_id=queued["job_id"])
        except SessionOpsError as exc:
            assert exc.code == "NOT_FOUND"
        else:
            raise AssertionError("cross-principal or cross-tenant job read was allowed")


def test_requirements_401_is_unauthenticated_for_pinned_create_and_send(tmp_path):
    for operation in ("session.create", "session.send"):
        client = make_client(tmp_path / operation.replace(".", "-"))

        class DeferredExecutor:
            def submit(self, function, *args):
                return None

        client._executor.shutdown(wait=True)
        client._executor = DeferredExecutor()
        arguments = {"account": "acct1"}
        if operation == "session.create":
            client._validate_create_account = lambda _requested: ("acct1",)

            class FakeCli(_FakeCliAccountSubmitLockMixin):
                ROTATION_PRIMARY = ("acct1",)

                @staticmethod
                def load_rotation():
                    return {"last": None}

                @staticmethod
                def create_chat_rotating(prompt_path, result_out=None, **kwargs):
                    result_out.update({"terminal_cause": "ANON_FALLBACK_BLOCKED", "outcomes": {"acct1": 401}})
                    return 1

            client._cli = FakeCli()
        else:
            client._active_accounts = lambda: ("acct1",)
            client._store_owner("conv-1", "t1", "p1", "acct1")
            arguments.update({"conversation_id": "conv-1", "prompt": "test"})

            class FakeApi:
                account = "acct1"
                last_send_certainty = None
                last_send_stage = "requirements"
                last_status = 401

            api = FakeApi()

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
                    return 401, None, None

            client._cli = FakeCli()

        queued = client.enqueue(
            principal_id="p1", tenant_id="t1", operation=operation,
            arguments=arguments, idempotency_key=f"requirements-401-{operation}",
        )
        with patch.dict(os.environ, {}, clear=False):
            client._execute_job(queued["job_id"])
        job = client.get_job(principal_id="p1", tenant_id="t1", job_id=queued["job_id"])
        assert job["status"] == "failed"
        assert job["outcome_unknown"] is False
        assert job["error"] == {"code": "UNAUTHENTICATED", "retryable": False}
        client._closed = True
        client._release_process_lock()
        client._release_process_cli_owner()
        _ACTIVE_DIRECT_CLIENTS.discard(client)


@pytest.mark.parametrize("existing_owner", [False, True], ids=["new-owner", "same-account-idempotent-owner"])
def test_auto_create_success_with_truncated_reply_still_registers_owner(tmp_path, existing_owner):
    client = make_client(tmp_path)
    conversation_id = "12345678-1234-4234-8234-123456789abc"
    if existing_owner:
        client._store_owner(conversation_id, "t1", "p1", "acct1")
    client._validate_create_account = lambda _requested: ("acct1",)

    class DeferredExecutor:
        def submit(self, function, *args):
            return None

    client._executor.shutdown(wait=True)
    client._executor = DeferredExecutor()

    reconciliation_calls = []

    class FakeCli(_FakeCliAccountSubmitLockMixin):
        ROTATION_PRIMARY = ("acct1",)

        @staticmethod
        def load_rotation():
            return {"last": None}

        @staticmethod
        def create_chat_rotating(prompt_path, result_out=None, **kwargs):
            context = kwargs["work_item_context"]
            message_id = "123e4567-e89b-42d3-a456-426614174098"
            context["before_post"]("acct1", message_id)
            context["on_submitted"]("acct1", message_id, 200, {})
            result_out.update({
                "terminal_cause": "SUCCESS",
                "conversation_id": conversation_id,
                "account": "acct1",
                "send_truncated": True,
                "outcomes": {"acct1": 200},
            })
            return 3

        @staticmethod
        def ChatGPTAPI(account):
            return SimpleNamespace(session=SimpleNamespace(close=lambda: None))

        @staticmethod
        def load_prompt_text(prompt_path):
            return "prompt"

        @staticmethod
        def reconcile_session_create(
            api, prompt_path, prompt_text, user_message_id, submitted_at,
            conversation_id=None, archive_key=None,
        ):
            reconciliation_calls.append({
                "user_message_id": user_message_id,
                "submitted_at": submitted_at,
                "conversation_id": conversation_id,
                "archive_key": archive_key,
            })
            return {
                "conversation_id": conversation_id,
                "account": "acct1",
                "reply_state": "unverified",
                "archive_path": str(tmp_path / "reply.json"),
                "archive_sha256": "a" * 64,
                "archive_size": 1,
            }

    client._cli = FakeCli()
    queued = client.enqueue(
        principal_id="p1", tenant_id="t1", operation="session.create",
        arguments={"account": "auto"}, idempotency_key="truncated-known-create",
    )
    with patch.dict(os.environ, {}, clear=False):
        client._execute_job(queued["job_id"])
    job = client.get_job(principal_id="p1", tenant_id="t1", job_id=queued["job_id"])
    assert job["status"] == "succeeded"
    assert job["outcome_unknown"] is False
    assert job["result"]["conversation_id"] == conversation_id
    assert job["result"]["reply_state"] == "unverified"
    assert client._owner(conversation_id, "t1", "p1")["account"] == "acct1"
    assert len(reconciliation_calls) == 1
    assert reconciliation_calls[0]["user_message_id"] == "123e4567-e89b-42d3-a456-426614174098"
    assert reconciliation_calls[0]["conversation_id"] == conversation_id
    expected_archive_key = hashlib.sha256(queued["job_id"].encode("utf-8")).hexdigest()[:32]
    assert reconciliation_calls[0]["archive_key"] == expected_archive_key
    with client._connect() as conn:
        receipt = conn.execute(
            "SELECT state, http_status, user_message_id "
            "FROM chatgpt_session_create_receipts WHERE job_id=? "
            "AND attempt_id=(SELECT active_attempt_id FROM chatgpt_jobs WHERE job_id=?)",
            (queued["job_id"], queued["job_id"]),
        ).fetchone()
        attempts = conn.execute(
            "SELECT COUNT(*) FROM chatgpt_session_create_attempts WHERE job_id=?",
            (queued["job_id"],),
        ).fetchone()[0]
        receipts = conn.execute(
            "SELECT COUNT(*) FROM chatgpt_session_create_receipts WHERE job_id=?",
            (queued["job_id"],),
        ).fetchone()[0]
    assert dict(receipt) == {
        "state": "FINALIZED",
        "http_status": 200,
        "user_message_id": "123e4567-e89b-42d3-a456-426614174098",
    }
    assert attempts == receipts == 1


def test_direct_clients_share_process_wide_cli_state_lock(tmp_path):
    # The production singleton permits one DirectClient per process; verify
    # that its rotation critical section is the module-wide CLI state lock.
    client = make_client(tmp_path)
    try:
        assert client._rotation_lock is direct_client_module._CLI_GLOBAL_STATE_LOCK
    finally:
        client.stop()
