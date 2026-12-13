from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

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


def test_session_send_durable_attempt_blocks_uncertain_recovery(tmp_path):
    client = make_client(tmp_path)
    with client._connect() as conn:
        conn.execute(
            "INSERT INTO chatgpt_session_owners VALUES(?,?,?,?,?)",
            ("conversation-uncertain", "tenant-a", "principal-a", "acct1", "2026-12-01T00:00:00Z"),
        )
    with patch.object(client._executor, "submit"):
        admitted = client.enqueue(
            principal_id="principal-a", tenant_id="tenant-a",
            operation="session.send",
            arguments={"conversation_id":"conversation-uncertain", "prompt":"safe test", "account":"auto"},
            idempotency_key="123e4567-e89b-42d3-a456-426614174321",
        )
        claimed = client._claim_job(admitted["job_id"])
        assert claimed is not None
        with client._connect() as conn:
            state = conn.execute(
                "SELECT state FROM chatgpt_session_send_attempts WHERE job_id=?",
                (admitted["job_id"],),
            ).fetchone()["state"]
        assert state == "PREPARED"
        client._set_session_send_attempt_state(admitted["job_id"], "DISPATCH_ARMED")
        client._set_session_send_attempt_state(admitted["job_id"], "OUTCOME_UNKNOWN")
        with client._connect() as conn:
            conn.execute(
                "UPDATE chatgpt_jobs SET status='queued',outcome_unknown=1 WHERE job_id=?",
                (admitted["job_id"],),
            )
        assert client._claim_job(admitted["job_id"]) is None
        with client._connect() as conn:
            attempt = conn.execute(
                "SELECT state FROM chatgpt_session_send_attempts WHERE job_id=?",
                (admitted["job_id"],),
            ).fetchone()
            job = conn.execute(
                "SELECT status,outcome_unknown FROM chatgpt_jobs WHERE job_id=?",
                (admitted["job_id"],),
            ).fetchone()
        assert attempt["state"] == "RECONCILIATION_BLOCKED"
        assert job["status"] == "failed" and job["outcome_unknown"] == 1
    client.stop()


def test_concurrent_enqueue_second_lookup_reschedules_queued_job(tmp_path):
    client = make_client(tmp_path)

    class RecordingExecutor:
        def __init__(self):
            self.submissions = []

        def submit(self, function, *args):
            self.submissions.append((function, args))

        def shutdown(self, wait=True, cancel_futures=True):
            return None

    client._executor.shutdown(wait=True)
    executor = RecordingExecutor()
    client._executor = executor
    both_passed_first_lookup = threading.Barrier(2)
    client._validate_create_account = lambda _account: both_passed_first_lookup.wait(timeout=5)
    results = []
    errors = []

    def enqueue_same_job():
        try:
            results.append(client.enqueue(
                principal_id="p1",
                tenant_id="t1",
                operation="session.create",
                arguments={"account": "auto"},
                idempotency_key="concurrent-second-lookup",
            ))
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=enqueue_same_job) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)

    try:
        assert all(not thread.is_alive() for thread in threads)
        assert errors == []
        assert len(results) == 2
        job_ids = {result["job_id"] for result in results}
        assert len(job_ids) == 1
        job_id = next(iter(job_ids))
        assert all(result["status"] == "queued" for result in results)
        assert executor.submissions == [
            (client._execute_job, (job_id,)),
            (client._execute_job, (job_id,)),
        ]
    finally:
        client.stop()


def test_busy_job_claim_is_retried_and_idempotent_replay_reschedules(tmp_path):
    client = make_client(tmp_path)

    class RecordingExecutor:
        def __init__(self):
            self.submissions = []

        def submit(self, function, *args):
            self.submissions.append((function, args))

    client._executor.shutdown(wait=True)
    executor = RecordingExecutor()
    client._executor = executor
    queued = client.enqueue(
        principal_id="p1",
        tenant_id="t1",
        operation="session.create",
        arguments={"account": "auto"},
        idempotency_key="busy-claim-retry",
    )
    job_id = queued["job_id"]
    executor.submissions.clear()

    def busy_claim(_job_id):
        raise sqlite3.OperationalError("database is locked")

    client._claim_job = busy_claim
    client._execute_job(job_id)
    assert len(executor.submissions) == 1
    function, args = executor.submissions.pop()
    assert function == client._execute_job
    assert args == (job_id, 1)
    # Exhaustion leaves the durable row queued rather than marking a remote
    # operation failed or unknown; a later idempotent replay can recover it.
    client._execute_job(job_id, claim_retry=3)
    assert executor.submissions == []
    assert client.get_job(principal_id="p1", tenant_id="t1", job_id=job_id)["status"] == "queued"

    replay = client.enqueue(
        principal_id="p1",
        tenant_id="t1",
        operation="session.create",
        arguments={"account": "auto"},
        idempotency_key="busy-claim-retry",
    )
    assert replay["job_id"] == job_id
    assert executor.submissions == [(client._execute_job, (job_id,))]


def test_idempotency_key_rejects_different_payload_or_operation(tmp_path):
    client = make_client(tmp_path)

    class DeferredExecutor:
        def submit(self, function, *args):
            return None

    client._executor.shutdown(wait=True)
    client._executor = DeferredExecutor()
    client._store_owner("c1", "t1", "p1", "acct1")
    first = client.enqueue(
        principal_id="p1", tenant_id="t1", operation="session.send",
        arguments={"conversation_id": "c1", "prompt": "first", "account": "auto"},
        idempotency_key="stable-key",
    )
    with client._connect() as conn:
        stored_hash = conn.execute(
            "SELECT payload_hash FROM chatgpt_jobs WHERE job_id=?", (first["job_id"],)
        ).fetchone()[0]
    assert len(stored_hash) == 64

    for operation, arguments in (
        ("session.send", {"conversation_id": "c1", "prompt": "changed", "account": "auto"}),
        ("session.create", {"account": "auto"}),
    ):
        try:
            client.enqueue(
                principal_id="p1", tenant_id="t1", operation=operation,
                arguments=arguments, idempotency_key="stable-key",
            )
        except SessionOpsError as exc:
            assert exc.code == "CONFLICT"
        else:
            raise AssertionError("idempotency key reuse with a different request was accepted")


def test_job_and_session_ownership_are_scoped(tmp_path):
    client = make_client(tmp_path)
    client._store_owner("conv-1", "tenant-a", "principal-a", "acct1")
    client._store_owner("conv-2", "tenant-b", "principal-b", "acct2")
    page = client.list_sessions(principal_id="principal-a", tenant_id="tenant-a")
    assert [item["conversation_id"] for item in page["items"]] == ["conv-1"]
    try:
        client._owner("conv-2", "tenant-a", "principal-a")
    except SessionOpsError as exc:
        assert exc.code == "NOT_FOUND"
    else:
        raise AssertionError("cross-principal session access was allowed")


def test_read_session_after_message_id_and_response_contract(tmp_path):
    client = make_client(tmp_path)
    client._store_owner("conv-1", "tenant-a", "principal-a", "acct1")

    class FakeAPI:
        calls = []

        def live_tail_once(self, conversation_id, timeout):
            self.calls.append((conversation_id, timeout))
            return None, "mapping", 200, None

    with patch.object(client._cli, "ChatGPTAPI", lambda account: FakeAPI()), patch.object(
        client._cli, "_scan_mapping",
        lambda raw: ([("m1", "user", "question"), ("m2", "assistant", "answer")], True),
    ):
        result = client.read_session(
            principal_id="principal-a", tenant_id="tenant-a",
            conversation_id="conv-1", after_message_id="m1", limit=10,
        )
    assert result["conversation_id"] == "conv-1"
    assert result["messages"] == [{
        "message_id": "m2", "role": "assistant", "content": "answer", "created_at": None
    }]
    assert result["complete"] is True
    assert result["next_after_message_id"] is None
    assert FakeAPI.calls == [("conv-1", CHATGPT_READ_HTTP_TIMEOUT_SECONDS)]


def test_session_send_401_durably_marks_bound_account_auth_unavailable(tmp_path):
    client = make_client(tmp_path)
    client._store_owner("conv-send-auth", "tenant-a", "principal-a", "acct1")

    class FakeAPI:
        last_send_certainty = "NOT_SUBMITTED"

        def __init__(self):
            self.session = SimpleNamespace(close=lambda: None)

    with patch.object(client, "_active_accounts", return_value=("acct1", "acct2")), \
            patch.object(client._cli, "load_rotation", return_value={}), \
            patch.object(client._cli, "ChatGPTAPI", lambda account: FakeAPI()), \
            patch.object(client._cli, "send_prompt", return_value=(401, None, None)):
        with pytest.raises(SessionOpsError) as caught:
            client._run_operation({
                "operation": "session.send", "tenant_id": "tenant-a",
                "principal_id": "principal-a", "requested_account": "auto",
                "conversation_id": "conv-send-auth", "prompt_path": str(tmp_path / "prompt.txt"),
            })

    assert caught.value.code == "UNAUTHENTICATED"
    assert client._account_health("acct1")[0] == "auth_unavailable"
    assert "acct1" not in client._active_accounts()


def test_session_create_401_durably_marks_failed_account(tmp_path):
    client = make_client(tmp_path)
    previous = {"last": {"conv_id": "old"}}
    rejected = {"last": {"conv_id": "old"}, "unavailable": {
        "acct1": {"reason": "upstream HTTP 401 unauthorized"}
    }}
    with patch.object(client, "_validate_create_account", return_value=("acct1",)), \
            patch.object(client._cli, "load_rotation", side_effect=(previous, rejected)), \
            patch.object(client._cli, "create_chat_rotating", return_value=1):
        with pytest.raises(SessionOpsError) as caught:
            client._run_operation({
                "operation": "session.create", "requested_account": "acct1",
                "prompt_path": str(tmp_path / "prompt.txt"), "tenant_id": "tenant-a",
                "principal_id": "principal-a", "job_id": "create-auth-failure",
            })

    assert caught.value.code == "UNAUTHENTICATED"
    assert client._account_health("acct1")[0] == "auth_unavailable"
    assert "acct1" not in client._active_accounts()


def test_auth_failure_does_not_override_operator_disabled_state(tmp_path):
    client = make_client(tmp_path)
    assert client._mark_account_auth_unavailable("acct4", "test HTTP 401") is True
    assert client._account_health("acct4") == ("operator_disabled", "disabled in test")


def test_read_session_401_durably_marks_bound_account_auth_unavailable(tmp_path):
    client = make_client(tmp_path)
    client._store_owner("conv-auth", "tenant-a", "principal-a", "acct1")

    class FakeAPI:
        def live_tail_once(self, conversation_id, timeout):
            return None, None, 401, "unauthorized"

    with patch.object(client._cli, "ChatGPTAPI", lambda account: FakeAPI()):
        with pytest.raises(SessionOpsError) as caught:
            client.read_session(
                principal_id="principal-a", tenant_id="tenant-a",
                conversation_id="conv-auth", limit=10,
            )

    assert caught.value.code == "UNAUTHENTICATED"
    assert client._account_health("acct1")[0] == "auth_unavailable"
    assert "HTTP 401" in client._account_health("acct1")[1]
    assert "acct1" not in client._active_accounts()
    assert "acct2" in client._active_accounts()

    database_path = client.database_path
    repository_root = client.repository_root
    accounts_dir = client.accounts_dir
    runtime_dir = client.runtime_dir
    client.stop()
    restarted = ChatGPTDirectClient(
        database_path,
        repository_root=repository_root,
        accounts_dir=accounts_dir,
        runtime_dir=runtime_dir,
    )
    assert restarted._account_health("acct1")[0] == "auth_unavailable"
    assert "acct1" not in restarted._active_accounts()
