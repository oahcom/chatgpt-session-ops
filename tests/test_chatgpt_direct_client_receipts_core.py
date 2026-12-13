from __future__ import annotations

import json
import os
from pathlib import Path
import threading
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


def test_session_create_receipt_checkpoints_pin_message_identity_and_http_acceptance(tmp_path):
    client = make_client(tmp_path)
    with patch.object(client, "_execute_job"):
        job = client.enqueue(
            principal_id="p1", tenant_id="t1", operation="session.create",
            arguments={"account": "auto", "prompt": "ping"},
            idempotency_key="create-receipt-checkpoint",
        )
    with client._connect() as conn:
        receipt = conn.execute(
            "SELECT state,requested_account FROM chatgpt_session_create_receipts WHERE job_id=?",
            (job["job_id"],),
        ).fetchone()
        assert tuple(receipt) == ("PREPARED", "auto")
        conn.execute(
            "UPDATE chatgpt_jobs SET status='running',started_at=? WHERE job_id=?",
            ("2026-01-01T00:00:00Z", job["job_id"]),
        )

    message_id = "123e4567-e89b-42d3-a456-426614174000"
    client.mark_session_create_post_started(job["job_id"], "acct1", message_id, allowed_accounts=("acct1",))
    client.mark_session_create_submitted(job["job_id"], "acct1", message_id, 200)
    with client._connect() as conn:
        receipt = conn.execute(
            "SELECT state,account,user_message_id,http_status,submitted_at "
            "FROM chatgpt_session_create_receipts WHERE job_id=?",
            (job["job_id"],),
        ).fetchone()
    assert receipt["state"] == "SUBMITTED"
    assert receipt["account"] == "acct1"
    assert receipt["user_message_id"] == message_id
    assert receipt["http_status"] == 200
    assert receipt["submitted_at"]
    client.stop()


def test_session_create_restart_requeues_only_pre_post_and_never_replays_post_started(tmp_path):
    client = make_client(tmp_path)
    with patch.object(client, "_execute_job"):
        prepared = client.enqueue(
            principal_id="p1", tenant_id="t1", operation="session.create",
            arguments={"account": "auto", "prompt": "prepared"},
            idempotency_key="create-restart-prepared",
        )
        started = client.enqueue(
            principal_id="p1", tenant_id="t1", operation="session.create",
            arguments={"account": "auto", "prompt": "started"},
            idempotency_key="create-restart-started",
        )
    with client._connect() as conn:
        conn.execute(
            "UPDATE chatgpt_jobs SET status='running',started_at=? WHERE job_id IN (?,?)",
            ("2026-01-01T00:00:00Z", prepared["job_id"], started["job_id"]),
        )
    client.mark_session_create_post_started(
        started["job_id"], "acct1", "123e4567-e89b-42d3-a456-426614174001", allowed_accounts=("acct1",)
    )
    database_path = client.database_path
    accounts_dir = client.accounts_dir
    runtime_dir = client.runtime_dir
    repository_root = client.repository_root
    client.stop()

    with patch.object(ChatGPTDirectClient, "_execute_job"):
        restarted = ChatGPTDirectClient(
            database_path,
            repository_root=repository_root,
            accounts_dir=accounts_dir,
            runtime_dir=runtime_dir,
        )
    with restarted._connect() as conn:
        jobs = {
            row["job_id"]: (row["status"], row["outcome_unknown"])
            for row in conn.execute(
                "SELECT job_id,status,outcome_unknown FROM chatgpt_jobs WHERE job_id IN (?,?)",
                (prepared["job_id"], started["job_id"]),
            )
        }
        receipts = {
            row["job_id"]: row["state"]
            for row in conn.execute(
                "SELECT job_id,state FROM chatgpt_session_create_receipts WHERE job_id IN (?,?)",
                (prepared["job_id"], started["job_id"]),
            )
        }
    assert jobs[prepared["job_id"]] == ("queued", 0)
    assert receipts[prepared["job_id"]] == "PREPARED"
    assert jobs[started["job_id"]] == ("failed", 1)
    assert receipts[started["job_id"]] == "OUTCOME_UNKNOWN"
    restarted.stop()


def test_session_create_accepted_restart_dispatches_get_only_reconciliation(tmp_path):
    client = make_client(tmp_path)
    with patch.object(client, "_execute_job"):
        job = client.enqueue(
            principal_id="p1", tenant_id="t1", operation="session.create",
            arguments={"account": "acct1", "prompt": "accepted create"},
            idempotency_key="create-accepted-restart",
        )
    with client._connect() as conn:
        conn.execute(
            "UPDATE chatgpt_jobs SET status='running',started_at=? WHERE job_id=?",
            ("2026-01-01T00:00:00Z", job["job_id"]),
        )
    message_id = "123e4567-e89b-42d3-a456-426614174003"
    client.mark_session_create_post_started(job["job_id"], "acct1", message_id, allowed_accounts=("acct1",))
    client.mark_session_create_submitted(job["job_id"], "acct1", message_id, 200)
    database_path = client.database_path
    accounts_dir = client.accounts_dir
    runtime_dir = client.runtime_dir
    repository_root = client.repository_root
    client.stop()

    with patch.object(ChatGPTDirectClient, "_execute_job"):
        restarted = ChatGPTDirectClient(
            database_path,
            repository_root=repository_root,
            accounts_dir=accounts_dir,
            runtime_dir=runtime_dir,
        )
    with restarted._connect() as conn:
        state = conn.execute(
            "SELECT status,outcome_unknown FROM chatgpt_jobs WHERE job_id=?",
            (job["job_id"],),
        ).fetchone()
    assert tuple(state) == ("queued", 0)

    reconciled = {"conversation_id": "recovered-conversation", "account": "acct1", "receipt_durable": True}

    def fake_reconcile(_row):
        with restarted._connect() as conn:
            conn.execute(
                "UPDATE chatgpt_session_create_receipts SET state='FINALIZED',conversation_id=?,"
                "archive_path=?,archive_sha256=?,archive_size=? WHERE job_id=?",
                ("recovered-conversation", "/tmp/reply.md", "a" * 64, 10, job["job_id"]),
            )
        return reconciled

    with patch.object(restarted, "_reconcile_session_create", side_effect=fake_reconcile) as get_only, patch.object(
        restarted, "_run_operation", side_effect=AssertionError("accepted create must never POST again")
    ):
        restarted._execute_job(job["job_id"])
    get_only.assert_called_once()
    with restarted._connect() as conn:
        job_state = conn.execute(
            "SELECT status,conversation_id FROM chatgpt_jobs WHERE job_id=?", (job["job_id"],)
        ).fetchone()
        receipt_state = conn.execute(
            "SELECT state,conversation_id FROM chatgpt_session_create_receipts WHERE job_id=?",
            (job["job_id"],),
        ).fetchone()
    assert tuple(job_state) == ("succeeded", "recovered-conversation")
    assert tuple(receipt_state) == ("FINALIZED", "recovered-conversation")
    restarted.stop()


def test_session_create_restart_completes_job_from_finalized_receipt(tmp_path):
    client = make_client(tmp_path)
    with patch.object(client, "_execute_job"):
        job = client.enqueue(
            principal_id="p1", tenant_id="t1", operation="session.create",
            arguments={"account": "acct1", "prompt": "finalized create"},
            idempotency_key="create-finalizer-restart",
        )
    with client._connect() as conn:
        prompt_path = conn.execute(
            "SELECT prompt_path FROM chatgpt_jobs WHERE job_id=?", (job["job_id"],)
        ).fetchone()["prompt_path"]
        conn.execute(
            "UPDATE chatgpt_jobs SET status='running',started_at=? WHERE job_id=?",
            ("2026-01-01T00:00:00Z", job["job_id"]),
        )
        conn.execute(
            "UPDATE chatgpt_session_create_receipts SET state='POST_STARTED',account=?,user_message_id=? WHERE job_id=?",
            ("acct1", "123e4567-e89b-42d3-a456-426614174004", job["job_id"]),
        )
        conn.execute(
            "UPDATE chatgpt_session_create_receipts SET state='SUBMITTED',submitted_at=?,http_status=200 WHERE job_id=?",
            ("2026-01-01T00:00:01Z", job["job_id"]),
        )
        conn.execute(
            "UPDATE chatgpt_session_create_receipts SET state='FINALIZED',conversation_id=?,"
            "archive_path=?,archive_sha256=?,archive_size=? WHERE job_id=?",
            ("finalized-conversation", "/tmp/reply.md", "b" * 64, 20, job["job_id"]),
        )
    database_path = client.database_path
    accounts_dir = client.accounts_dir
    runtime_dir = client.runtime_dir
    repository_root = client.repository_root
    client.stop()

    with patch.object(ChatGPTDirectClient, "_execute_job"):
        restarted = ChatGPTDirectClient(
            database_path,
            repository_root=repository_root,
            accounts_dir=accounts_dir,
            runtime_dir=runtime_dir,
        )
    with restarted._connect() as conn:
        state = conn.execute(
            "SELECT status,conversation_id,outcome_unknown FROM chatgpt_jobs WHERE job_id=?",
            (job["job_id"],),
        ).fetchone()
    assert tuple(state) == ("succeeded", "finalized-conversation", 0)
    assert not Path(prompt_path).exists()
    with restarted._connect() as conn:
        assert conn.execute(
            "SELECT prompt_path FROM chatgpt_jobs WHERE job_id=?", (job["job_id"],)
        ).fetchone()["prompt_path"] is None
    restarted.stop()


def test_session_create_idempotent_replay_reschedules_only_accepted_get_reconciliation(tmp_path):
    client = make_client(tmp_path)
    args = {"account": "acct1", "prompt": "accepted replay"}
    with patch.object(client, "_execute_job"):
        job = client.enqueue(
            principal_id="p1", tenant_id="t1", operation="session.create",
            arguments=args, idempotency_key="create-accepted-idempotent-replay",
        )
    with client._connect() as conn:
        conn.execute(
            "UPDATE chatgpt_jobs SET status='running',started_at=? WHERE job_id=?",
            ("2026-01-01T00:00:00Z", job["job_id"]),
        )
    message_id = "123e4567-e89b-42d3-a456-426614174005"
    client.mark_session_create_post_started(
        job["job_id"], "acct1", message_id, allowed_accounts=("acct1",)
    )
    client.mark_session_create_submitted(job["job_id"], "acct1", message_id, 200)
    client._record_job_failure(job["job_id"], "OUTCOME_UNKNOWN", unknown=True)

    with patch.object(client._executor, "submit") as submit:
        replay = client.enqueue(
            principal_id="p1", tenant_id="t1", operation="session.create",
            arguments=args, idempotency_key="create-accepted-idempotent-replay",
        )
    assert replay["job_id"] == job["job_id"]
    assert replay["status"] == "queued"
    submit.assert_called_once()
    assert submit.call_args.args[0].__name__ == "_execute_job"
    with client._connect() as conn:
        state = conn.execute(
            "SELECT status,outcome_unknown FROM chatgpt_jobs WHERE job_id=?",
            (job["job_id"],),
        ).fetchone()
        receipt = conn.execute(
            "SELECT state,http_status,user_message_id FROM chatgpt_session_create_receipts WHERE job_id=?",
            (job["job_id"],),
        ).fetchone()
    assert tuple(state) == ("queued", 0)
    assert tuple(receipt) == ("OUTCOME_UNKNOWN", 200, message_id)
    client.stop()


def test_enqueue_is_idempotent_and_job_state_is_persistent(tmp_path):
    client = make_client(tmp_path)

    def fake_run(row):
        return {"conversation_id": "c1", "account": "acct1", "receipt_durable": True}

    client._run_operation = fake_run
    first = client.enqueue(
        principal_id="p1", tenant_id="t1", operation="session.create",
        arguments={"account": "auto"}, idempotency_key="key-1",
    )
    deadline = time.time() + 2
    while time.time() < deadline:
        job = client.get_job(principal_id="p1", tenant_id="t1", job_id=first["job_id"])
        if job["status"] == "succeeded":
            break
        time.sleep(0.01)
    assert job["status"] == "succeeded"
    retry = client.enqueue(
        principal_id="p1", tenant_id="t1", operation="session.create",
        arguments={"account": "auto"}, idempotency_key="key-1",
    )
    assert retry["job_id"] == first["job_id"]
    assert retry["status"] == "succeeded"

    # Simulate the MCP process exiting after enqueue success but before the
    # caller can rely on the response. A restarted client must replay the
    # durable create receipt rather than create another remote session.
    database_path = client.database_path
    repository_root = client.repository_root
    accounts_dir = client.accounts_dir
    runtime_dir = client.runtime_dir
    client.stop()
    restarted = ChatGPTDirectClient(
        database_path, repository_root=repository_root,
        accounts_dir=accounts_dir, runtime_dir=runtime_dir,
    )
    restarted._run_operation = fake_run
    try:
        replay_after_restart = restarted.enqueue(
            principal_id="p1", tenant_id="t1", operation="session.create",
            arguments={"account": "auto"}, idempotency_key="key-1",
        )
        assert replay_after_restart["job_id"] == first["job_id"]
        assert replay_after_restart["status"] == "succeeded"
        try:
            restarted.enqueue(
                principal_id="p1", tenant_id="t1", operation="session.create",
                arguments={"account": "acct1"}, idempotency_key="key-1",
            )
        except SessionOpsError as exc:
            assert exc.code == "CONFLICT"
        else:
            raise AssertionError("create retry with changed payload was accepted")

        # Repeat the same lost-response/restart scenario for send.
        restarted._store_owner("c1", "t1", "p1", "acct1")
        send_first = restarted.enqueue(
            principal_id="p1", tenant_id="t1", operation="session.send",
            arguments={"conversation_id": "c1", "prompt": "probe", "account": "auto"},
            idempotency_key="send-key-1",
        )
        deadline = time.time() + 2
        while time.time() < deadline:
            send_job = restarted.get_job(
                principal_id="p1", tenant_id="t1", job_id=send_first["job_id"]
            )
            if send_job["status"] == "succeeded":
                break
            time.sleep(0.01)
        assert send_job["status"] == "succeeded"
    finally:
        restarted.stop()

    restarted_again = ChatGPTDirectClient(
        database_path, repository_root=repository_root,
        accounts_dir=accounts_dir, runtime_dir=runtime_dir,
    )
    try:
        send_retry_after_restart = restarted_again.enqueue(
            principal_id="p1", tenant_id="t1", operation="session.send",
            arguments={"conversation_id": "c1", "prompt": "probe", "account": "auto"},
            idempotency_key="send-key-1",
        )
        assert send_retry_after_restart["job_id"] == send_first["job_id"]
        assert send_retry_after_restart["status"] == "succeeded"
    finally:
        restarted_again.stop()


def test_enqueue_returns_while_remote_operation_is_blocked(tmp_path, monkeypatch):
    client = make_client(tmp_path)
    entered_remote = threading.Event()
    release_remote = threading.Event()
    remote_finished = threading.Event()

    def blocked_remote_operation(_row):
        entered_remote.set()
        try:
            release_remote.wait(timeout=5)
            return {"conversation_id": "conv-blocked-enqueue", "account": "acct1"}
        finally:
            remote_finished.set()

    monkeypatch.setattr(client, "_run_operation", blocked_remote_operation)

    started = time.monotonic()
    try:
        result = client.enqueue(
            principal_id="principal-enqueue",
            tenant_id="tenant-enqueue",
            operation="session.create",
            arguments={"account": "acct1", "prompt": "blocked remote operation"},
            idempotency_key="123e4567-e89b-42d3-a456-426614174097",
        )
        elapsed = time.monotonic() - started

        assert result["status"] == "queued"
        assert elapsed < 1.0
        assert entered_remote.wait(timeout=2)
        assert not remote_finished.is_set()
    finally:
        release_remote.set()
        remote_finished.wait(timeout=5)
