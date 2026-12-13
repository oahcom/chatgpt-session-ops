from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

import src.session_ops.chatgpt_direct_client as direct_client_module
from src.session_ops.chatgpt_direct_client import (
    _ACTIVE_DIRECT_CLIENTS,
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


def test_post_explicit_rejections_are_not_outcome_unknown_for_create_and_send(tmp_path):
    for operation, status, expected_code in (
        ("session.create", 413, "RESOURCE_EXHAUSTED"),
        ("session.create", 401, "UNAUTHENTICATED"),
        ("session.create", 403, "PERMISSION_DENIED"),
        ("session.create", 429, "RESOURCE_EXHAUSTED"),
        ("session.send", 413, "RESOURCE_EXHAUSTED"),
        ("session.send", 401, "UNAUTHENTICATED"),
        ("session.send", 403, "PERMISSION_DENIED"),
        ("session.send", 429, "RESOURCE_EXHAUSTED"),
    ):
        client = make_client(tmp_path / f"{operation}-{status}")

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
                    cause = "HTTP_413" if status == 413 else "ANON_FALLBACK_BLOCKED"
                    result_out.update({"terminal_cause": cause, "outcomes": {"acct1": status}})
                    return 1

            client._cli = FakeCli()
        else:
            client._active_accounts = lambda: ("acct1",)
            client._store_owner("conv-1", "t1", "p1", "acct1")
            arguments.update({"conversation_id": "conv-1", "prompt": "test"})

            class FakeApi:
                account = "acct1"
                last_send_certainty = "NOT_SUBMITTED"
                last_send_stage = "conversation_post"
                last_status = status

            api = FakeApi()

            class FakeCli(_FakeCliAccountSubmitLockMixin):
                COOLDOWN_429 = 60

                @staticmethod
                def load_rotation():
                    return {"unavailable": {}, "failures": {}}

                @staticmethod
                def is_unavailable(rotation, account):
                    return False

                @staticmethod
                def ChatGPTAPI(account):
                    return api

                @staticmethod
                def send_prompt(*args, **kwargs):
                    return status, None, None

                @staticmethod
                def mutate_rotation(mutator):
                    state = {"unavailable": {}, "failures": {}}
                    mutator(state)
                    return state

                @staticmethod
                def mark_unavailable(state, account, reason, ttl):
                    state.setdefault("unavailable", {})[account] = {"reason": reason}

            client._cli = FakeCli()

        queued = client.enqueue(
            principal_id="p1", tenant_id="t1", operation=operation,
            arguments=arguments, idempotency_key=f"post-reject-{operation}-{status}",
        )
        with patch.dict(os.environ, {}, clear=False):
            client._execute_job(queued["job_id"])
        job = client.get_job(principal_id="p1", tenant_id="t1", job_id=queued["job_id"])
        assert job["status"] == "failed", (operation, status, job)
        assert job["outcome_unknown"] is False, (operation, status, job)
        assert job["error"]["code"] == expected_code, (operation, status, job)
        assert job["error"]["retryable"] is (status == 429), (operation, status, job)
        client._closed = True
        client._release_process_lock()
        client._release_process_cli_owner()
        _ACTIVE_DIRECT_CLIENTS.discard(client)


def test_legacy_adapter_status_zero_is_not_known_not_submitted():
    class LegacyApi:
        pass

    # A transport/status-zero failure from an adapter without certainty
    # metadata may have happened after the POST was written. It must remain
    # OUTCOME_UNKNOWN rather than being treated as safe to retry.
    assert ChatGPTDirectClient._is_known_not_submitted(LegacyApi(), 0) is False
    assert ChatGPTDirectClient._is_known_not_submitted(LegacyApi(), 413) is True


def test_legacy_adapter_exception_after_post_with_status_zero_is_outcome_unknown(tmp_path):
    client = make_client(tmp_path)

    class DeferredExecutor:
        def submit(self, function, *args):
            return None

    client._executor.shutdown(wait=True)
    client._executor = DeferredExecutor()
    client._active_accounts = lambda: ("acct1",)
    client._store_owner("conv-legacy", "t1", "p1", "acct1")

    class LegacyApi:
        account = "acct1"
        last_status = 0
        # Deliberately no last_send_certainty attribute: the POST may have begun.

    api = LegacyApi()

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
            raise RuntimeError("connection dropped after conversation POST began")

    client._cli = FakeCli()
    queued = client.enqueue(
        principal_id="p1", tenant_id="t1", operation="session.send",
        arguments={"account": "acct1", "conversation_id": "conv-legacy", "prompt": "test"},
        idempotency_key="legacy-status-zero-after-post",
    )
    client._execute_job(queued["job_id"])
    job = client.get_job(principal_id="p1", tenant_id="t1", job_id=queued["job_id"])
    assert job["status"] == "failed"
    assert job["outcome_unknown"] is True
    assert job["error"] == {"code": "OUTCOME_UNKNOWN", "retryable": False}


def test_pinned_session_create_requirements_http_403_is_permission_denied(tmp_path):
    _assert_requirements_403_is_permission_denied(tmp_path, "session.create")


def test_pinned_session_send_requirements_http_403_is_permission_denied(tmp_path):
    _assert_requirements_403_is_permission_denied(tmp_path, "session.send")


@pytest.mark.parametrize("suppress_errors", [True, False])
def test_process_lock_cleanup_propagates_non_oserror_even_in_best_effort_mode(monkeypatch, suppress_errors):
    class BrokenLock:
        closed = False
        did_close = False

        def fileno(self):
            raise AttributeError("invalid lock object")

        def close(self):
            self.did_close = True

    lock_file = BrokenLock()
    with pytest.raises(AttributeError, match="invalid lock object"):
        direct_client_module._release_process_lock_files((lock_file,), suppress_errors=suppress_errors)
    assert lock_file.did_close is True


def test_process_lock_cleanup_keeps_only_oserror_best_effort(monkeypatch):
    class BrokenLock:
        closed = False
        did_close = False

        def fileno(self):
            return 123

        def close(self):
            self.did_close = True

    lock_file = BrokenLock()
    monkeypatch.setattr(
        direct_client_module.fcntl, "flock",
        lambda *_args: (_ for _ in ()).throw(OSError("unlock failed")),
    )
    direct_client_module._release_process_lock_files((lock_file,), suppress_errors=True)
    assert lock_file.did_close is True

    lock_file = BrokenLock()
    with pytest.raises(OSError, match="unlock failed"):
        direct_client_module._release_process_lock_files((lock_file,), suppress_errors=False)
    assert lock_file.did_close is True
