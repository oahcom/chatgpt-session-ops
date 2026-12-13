from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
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


def test_session_create_reconciliation_holds_account_lock_against_session_send(tmp_path, monkeypatch):
    client = make_client(tmp_path)
    conversation_id = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    account_lock = client._get_account_submit_lock("acct1")
    initial_receipt_read = threading.Event()
    reconcile_entered = threading.Event()
    release_reconcile = threading.Event()
    send_entered = threading.Event()
    release_send = threading.Event()
    trace_observations = []
    post_calls = []
    reconcile_errors = []
    send_errors = []

    with patch.object(client._executor, "submit"):
        intent = client.enqueue(
            principal_id="p1",
            tenant_id="t1",
            operation="session.create",
            arguments={"account": "acct1", "prompt": "reconcile lock test"},
            idempotency_key="reconcile-account-lock-test",
        )

    # The deferred executor leaves the newly enqueued job queued. Move this
    # test-owned job through the claim state before exercising the POST
    # checkpoint; preserve the attempt identity created by enqueue.
    with client._connect() as conn:
        updated = conn.execute(
            "UPDATE chatgpt_jobs "
            "SET status='running',phase='submitting' "
            "WHERE job_id=? AND status='queued'",
            (intent["job_id"],),
        )
        assert updated.rowcount == 1
        job = conn.execute(
            "SELECT active_attempt_id FROM chatgpt_jobs WHERE job_id=?",
            (intent["job_id"],),
        ).fetchone()
        assert job is not None
        active_attempt_id = job["active_attempt_id"]
        assert isinstance(active_attempt_id, str) and active_attempt_id

    user_message_id = "123e4567-e89b-42d3-a456-426614174098"
    client.mark_session_create_post_started(
        intent["job_id"],
        "acct1",
        user_message_id,
        allowed_accounts=("acct1", "acct2"),
        attempt_id=active_attempt_id,
    )
    client.mark_session_create_submitted(
        intent["job_id"],
        "acct1",
        user_message_id,
        200,
        attempt_id=active_attempt_id,
    )
    with client._connect() as conn:
        row = dict(conn.execute(
            "SELECT * FROM chatgpt_jobs WHERE job_id=?",
            (intent["job_id"],),
        ).fetchone())

    original_connect = client._connect

    def traced_connect():
        conn = original_connect()

        def trace(statement):
            if (
                "SELECT account,state,user_message_id,submitted_at,http_status" in statement
                and "chatgpt_session_create_receipts" in statement
            ):
                acquired = account_lock.acquire(blocking=False)
                trace_observations.append(acquired)
                if acquired:
                    account_lock.release()
                initial_receipt_read.set()

        conn.set_trace_callback(trace)
        return conn

    monkeypatch.setattr(client, "_connect", traced_connect)
    fake_api = SimpleNamespace(session=SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(client._cli, "ChatGPTAPI", lambda account: fake_api)
    monkeypatch.setattr(client._cli, "load_prompt_text", lambda _path: "reconcile lock test")

    def fake_reconcile(*_args, **_kwargs):
        reconcile_entered.set()
        assert release_reconcile.wait(3)
        return {
            "conversation_id": conversation_id,
            "account": "acct1",
            "archive_path": str(tmp_path / "reconciled.md"),
            "archive_sha256": "a" * 64,
            "archive_size": 10,
            "reply_state": "captured",
            "receipt_durable": True,
        }

    monkeypatch.setattr(client._cli, "reconcile_session_create", fake_reconcile)

    def run_reconcile():
        try:
            client._reconcile_session_create(row)
        except BaseException as exc:
            reconcile_errors.append(exc)

    def run_send():
        try:
            client._run_operation({
                "tenant_id": "t1",
                "principal_id": "p1",
                "requested_account": "acct1",
                "prompt_path": str(tmp_path / "send.txt"),
                "operation": "session.send",
                "conversation_id": conversation_id,
            })
        except BaseException as exc:
            send_errors.append(exc)

    monkeypatch.setattr(
        client,
        "_owner",
        lambda _conversation_id, _tenant_id, _principal_id: {
            "account": "acct1",
        },
    )
    monkeypatch.setattr(client, "_active_accounts", lambda: ("acct1", "acct2"))
    monkeypatch.setattr(client, "_load_rotation_state", lambda: {})
    monkeypatch.setattr(client._cli, "is_unavailable", lambda _state, _account: False)

    def fake_send_prompt(_api, _conversation_id, _prompt_path):
        post_calls.append("session.send")
        send_entered.set()
        assert release_send.wait(3)
        return (
            200,
            str(tmp_path / "send-receipt.json"),
            SimpleNamespace(send_truncated=False, reply_complete=True),
        )

    monkeypatch.setattr(client._cli, "send_prompt", fake_send_prompt)

    reconcile_thread = threading.Thread(target=run_reconcile)
    send_thread = None
    try:
        account_lock.acquire()
        reconcile_thread.start()

        assert initial_receipt_read.wait(2), "reconcile did not perform its initial receipt read"
        assert trace_observations == [False], "initial receipt read must complete while the account lock is held by another thread"

        # B has completed the lock-free receipt read and is now blocked acquiring
        # the same account lock used by session.send POST.
        time.sleep(0.05)
        assert not reconcile_entered.is_set()

        account_lock.release()
        assert reconcile_entered.wait(2), "reconciliation did not enter its account-locked section"

        send_thread = threading.Thread(target=run_send)
        send_thread.start()
        time.sleep(0.1)
        assert not send_entered.is_set()
        assert post_calls == []

        release_reconcile.set()
        reconcile_thread.join(3)
        assert not reconcile_thread.is_alive()
        assert not reconcile_errors, reconcile_errors

        assert send_entered.wait(2), "session.send did not proceed after reconciliation released the account lock"
        assert post_calls == ["session.send"]
        release_send.set()
        send_thread.join(3)
        assert not send_thread.is_alive()
        assert not send_errors, send_errors
    finally:
        if account_lock.acquire(blocking=False):
            account_lock.release()
        release_reconcile.set()
        release_send.set()
        reconcile_thread.join(3)
        if send_thread is not None:
            send_thread.join(3)
        client.stop()


def test_two_client_instances_can_only_claim_one_queued_job(tmp_path):
    client1 = make_client(tmp_path)
    # Bypass the production singleton flock deliberately: this test models
    # two independently initialized client instances contending on the same
    # SQLite file, which is the DB-level invariant under test.
    client2 = object.__new__(ChatGPTDirectClient)
    client2.database_path = client1.database_path
    client2.prompt_dir = client1.prompt_dir
    client2._db_lock = threading.RLock()

    class DeferredExecutor:
        def submit(self, function, *args):
            return None

    client1._executor.shutdown(wait=True)
    client1._executor = DeferredExecutor()

    queued = client1.enqueue(
        principal_id="p1",
        tenant_id="t1",
        operation="session.create",
        arguments={"account": "auto"},
        idempotency_key="cross-process-claim",
    )
    job_id = queued["job_id"]

    calls = []
    calls_lock = threading.Lock()
    entered = threading.Event()
    release = threading.Event()

    def fake_run(row):
        with calls_lock:
            calls.append(row["job_id"])
        entered.set()
        assert release.wait(5), "test did not release the single winning claimant"
        return {
            "conversation_id": "c1",
            "account": "acct1",
            "receipt_durable": True,
        }

    client1._run_operation = fake_run
    client2._run_operation = fake_run
    claim_barrier = threading.Barrier(2)
    claim_results = []
    claim_results_lock = threading.Lock()
    both_claims_done = threading.Event()

    def synchronize_claim(client):
        original_claim = client._claim_job

        def claim(job_id):
            claim_barrier.wait(timeout=5)
            result = original_claim(job_id)
            with claim_results_lock:
                claim_results.append(result)
                if len(claim_results) == 2:
                    both_claims_done.set()
            return result

        client._claim_job = claim

    synchronize_claim(client1)
    synchronize_claim(client2)
    errors = []

    def execute(client):
        try:
            client._execute_job(job_id)
        except BaseException as exc:
            errors.append(exc)

    threads = [
        threading.Thread(target=execute, args=(client1,)),
        threading.Thread(target=execute, args=(client2,)),
    ]
    for thread in threads:
        thread.start()

    try:
        assert entered.wait(5), "neither client claimed the queued job"
        # The winner remains inside the fake remote operation until both
        # independent clients have completed their actual claim attempt.
        assert both_claims_done.wait(5), "both clients did not attempt the claim"
    finally:
        release.set()
    for thread in threads:
        thread.join(timeout=5)

    assert all(not thread.is_alive() for thread in threads)
    assert errors == []
    assert sum(result is not None for result in claim_results) == 1
    assert calls == [job_id]
    result = client1.get_job(principal_id="p1", tenant_id="t1", job_id=job_id)
    assert result["status"] == "succeeded"


def test_process_lock_blocks_second_os_process_and_releases_on_stop(tmp_path):
    client = make_client(tmp_path)
    database_path = client.database_path
    repository_root = Path(__file__).resolve().parents[1]
    child = r"""
import sys
from pathlib import Path
from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient, SessionOpsError

database_path, repository_root, accounts_dir, runtime_dir = map(Path, sys.argv[1:])
try:
    other = ChatGPTDirectClient(
        database_path,
        repository_root=repository_root,
        accounts_dir=accounts_dir,
        runtime_dir=runtime_dir,
    )
except SessionOpsError as exc:
    if exc.code != "SERVICE_UNAVAILABLE":
        raise
    print("LOCKED")
else:
    other.stop()
    raise SystemExit("second process unexpectedly acquired the queue lock")
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        part for part in (str(repository_root), env.get("PYTHONPATH", "")) if part
    )
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            child,
            str(tmp_path / "second.sqlite3"),
            str(repository_root),
            str(tmp_path / "accounts"),
            str(tmp_path / "runtime"),
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "LOCKED"

    client.stop()
    restarted = ChatGPTDirectClient(
        database_path,
        repository_root=repository_root,
        accounts_dir=tmp_path / "accounts",
        runtime_dir=tmp_path / "runtime",
    )
    restarted.stop()
