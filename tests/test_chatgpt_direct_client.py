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


def test_job_dispatcher_notification_failure_is_diagnostic_and_nonfatal(caplog):
    client = ChatGPTDirectClient.__new__(ChatGPTDirectClient)
    client.events_store = SimpleNamespace(
        notify_dispatcher=lambda: (_ for _ in ()).throw(RuntimeError("wake failed"))
    )
    with caplog.at_level(logging.ERROR, logger="so-mcp.chatgpt-direct"):
        client._notify_events_dispatcher()
    assert "dispatcher notification failed after committed Job transition" in caplog.text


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


def test_not_submitted_event_recovery_reuses_original_job(tmp_path):
    client = make_client(tmp_path)
    arguments = {
        "account": "acct1",
        "conversation_id": "00000000-0000-4000-8000-000000000099",
        "prompt": "event completion acknowledgement",
    }
    key = "event-not-submitted-recovery"
    client._store_owner(arguments["conversation_id"], "tenant-a", "principal-a", "acct1")
    with patch.object(client._executor, "submit") as initial_submit:
        original = client.enqueue(
            principal_id="principal-a", tenant_id="tenant-a", operation="session.send",
            arguments=arguments, idempotency_key=key,
        )
    assert initial_submit.call_count == 1

    with client._connect() as conn:
        conn.execute("""
            CREATE TABLE so_event_consumer_receipts (
                event_id TEXT NOT NULL, consumer_id TEXT NOT NULL,
                tenant_id TEXT NOT NULL, principal_id TEXT NOT NULL,
                state TEXT NOT NULL, idempotency_key TEXT NOT NULL, job_id TEXT,
                detail TEXT, attempt_count INTEGER NOT NULL DEFAULT 0,
                next_attempt_at REAL, created_at REAL NOT NULL, updated_at REAL NOT NULL,
                PRIMARY KEY(event_id,consumer_id)
            )
        """)
        conn.execute(
            "INSERT INTO so_event_consumer_receipts VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            ("event-recovery", "consumer-v1", "tenant-a", "principal-a", "enqueued",
             key, original["job_id"], None, 0, None, 1.0, 1.0),
        )
        conn.execute(
            "UPDATE chatgpt_jobs SET status='running' WHERE job_id=?",
            (original["job_id"],),
        )
    client._set_session_send_attempt_state(original["job_id"], "NOT_SUBMITTED")
    with client._connect() as conn:
        conn.execute(
            "UPDATE chatgpt_jobs SET status='failed',error_json=?,outcome_unknown=0 WHERE job_id=?",
            ('{"retryable":true,"code":"DEPENDENCY_UNAVAILABLE"}', original["job_id"]),
        )

    with client._connect() as conn:
        before = conn.execute(
            "SELECT state FROM chatgpt_session_send_attempts WHERE job_id=?", (original["job_id"],)
        ).fetchone()["state"]
        receipt_count = conn.execute(
            "SELECT COUNT(*) FROM so_event_consumer_receipts WHERE job_id=?", (original["job_id"],)
        ).fetchone()[0]
        failed_status = conn.execute(
            "SELECT status,outcome_unknown FROM chatgpt_jobs WHERE job_id=?", (original["job_id"],)
        ).fetchone()
    assert before == "NOT_SUBMITTED"
    assert receipt_count == 1
    assert tuple(failed_status) == ("failed", 0)

    with patch.object(client._executor, "submit") as recovery_submit:
        recovered = client.enqueue(
            principal_id="principal-a", tenant_id="tenant-a", operation="session.send",
            arguments=arguments, idempotency_key=key,
        )

    assert recovered["job_id"] == original["job_id"]
    assert recovered["status"] == "queued", recovered
    assert recovery_submit.call_count == 1
    with client._connect() as conn:
        jobs = conn.execute(
            "SELECT job_id,status FROM chatgpt_jobs WHERE idempotency_key=?", (key,)
        ).fetchall()
        attempt = conn.execute(
            "SELECT state FROM chatgpt_session_send_attempts WHERE job_id=?",
            (original["job_id"],),
        ).fetchone()
    assert len(jobs) == 1
    assert jobs[0]["status"] == "queued"
    assert attempt["state"] == "PREPARED"
    client.stop()


def test_active_accounts_excludes_disabled_accounts(tmp_path):
    client = make_client(tmp_path)
    assert client._active_accounts() == ("acct1", "acct2")


def test_read_only_credential_vault_remains_eligible_for_account_preflight(tmp_path):
    client = make_client(tmp_path)
    real_access = os.access

    def read_only_access(path, mode):
        if mode & os.W_OK:
            return False
        return real_access(path, mode)

    with patch("src.session_ops.chatgpt_direct_client.os.access", side_effect=read_only_access):
        assert client._active_accounts() == ("acct1", "acct2")
    client.stop()





def test_session_create_finalizer_rejects_existing_conversation_owner_conflict(tmp_path, monkeypatch):
    client = make_client(tmp_path)
    with patch.object(client._executor, "submit"):
        intent = client.enqueue(
            principal_id="p1",
            tenant_id="t1",
            operation="session.create",
            arguments={"account": "acct1", "prompt": "owner binding"},
            idempotency_key="123e4567-e89b-42d3-a456-426614174099",
        )
    with client._connect() as conn:
        conn.execute(
            "UPDATE chatgpt_jobs SET status='running' WHERE job_id=?",
            (intent["job_id"],),
        )
    user_message_id = "123e4567-e89b-42d3-a456-426614174098"
    client.mark_session_create_post_started(
        intent["job_id"], "acct1", user_message_id, allowed_accounts=("acct1", "acct2")
    )
    client.mark_session_create_submitted(
        intent["job_id"], "acct1", user_message_id, 200
    )
    with client._connect() as conn:
        row = dict(conn.execute(
            "SELECT * FROM chatgpt_jobs WHERE job_id=?", (intent["job_id"],)
        ).fetchone())

    class FakeSession:
        def close(self):
            pass

    fake_api = SimpleNamespace(session=FakeSession())
    monkeypatch.setattr(client._cli, "ChatGPTAPI", lambda account: fake_api)
    monkeypatch.setattr(client._cli, "load_prompt_text", lambda _path: "owner binding")
    monkeypatch.setattr(client._cli, "reconcile_session_create", lambda *_args, **_kwargs: {
        "conversation_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
        "account": "acct1",
        "archive_path": str(tmp_path / "reply.md"),
        "archive_sha256": "a" * 64,
        "archive_size": 10,
        "reply_state": "captured",
        "receipt_durable": True,
    })
    conversation_id = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    client._store_owner(conversation_id, "t1", "p1", "acct2")

    with pytest.raises(SessionOpsError) as exc:
        client._reconcile_session_create(row)

    assert exc.value.code == "OUTCOME_UNKNOWN"
    assert client._owner(conversation_id, "t1", "p1")["account"] == "acct2"
    with client._connect() as conn:
        receipt = conn.execute(
            "SELECT state,conversation_id FROM chatgpt_session_create_receipts WHERE job_id=?",
            (intent["job_id"],),
        ).fetchone()
    assert tuple(receipt) == ("SUBMITTED", None)



def test_session_create_reconciliation_preserves_real_conflicting_owner_binding(tmp_path, monkeypatch):
    client = make_client(tmp_path)
    conversation_id = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    client._store_owner(conversation_id, "t1", "p1", "acct1")
    with patch.object(client._executor, "submit"):
        intent = client.enqueue(
            principal_id="p1", tenant_id="t1", operation="session.create",
            arguments={"account": "acct2", "prompt": "conflicting owner"},
            idempotency_key="owner-conflict-reconciliation",
        )
    with client._connect() as conn:
        conn.execute(
            "UPDATE chatgpt_jobs SET status='running' WHERE job_id=?", (intent["job_id"],)
        )
    user_message_id = "123e4567-e89b-42d3-a456-426614174098"
    client.mark_session_create_post_started(
        intent["job_id"], "acct2", user_message_id, allowed_accounts=("acct1", "acct2")
    )
    client.mark_session_create_submitted(intent["job_id"], "acct2", user_message_id, 200)
    with client._connect() as conn:
        row = dict(conn.execute(
            "SELECT * FROM chatgpt_jobs WHERE job_id=?", (intent["job_id"],)
        ).fetchone())

    class FakeSession:
        def close(self):
            pass

    fake_api = SimpleNamespace(session=FakeSession())
    monkeypatch.setattr(client._cli, "ChatGPTAPI", lambda account: fake_api)
    monkeypatch.setattr(client._cli, "load_prompt_text", lambda _path: "conflicting owner")
    monkeypatch.setattr(client._cli, "reconcile_session_create", lambda *_args, **_kwargs: {
        "conversation_id": conversation_id,
        "account": "acct2",
        "archive_path": str(tmp_path / "reply.md"),
        "archive_sha256": "b" * 64,
        "archive_size": 10,
        "reply_state": "captured",
        "receipt_durable": True,
    })

    with pytest.raises(SessionOpsError) as exc:
        client._reconcile_session_create(row)

    assert exc.value.code == "OUTCOME_UNKNOWN"
    assert client._owner(conversation_id, "t1", "p1")["account"] == "acct1"
    with client._connect() as conn:
        owners = conn.execute(
            "SELECT account FROM chatgpt_session_owners WHERE conversation_id=?",
            (conversation_id,),
        ).fetchall()
        attempt_rows = conn.execute(
            "SELECT attempt_id FROM chatgpt_session_create_attempts WHERE job_id=?",
            (intent["job_id"],),
        ).fetchall()
        receipts = conn.execute(
            "SELECT state,account,conversation_id,http_status,user_message_id "
            "FROM chatgpt_session_create_receipts WHERE job_id=?",
            (intent["job_id"],),
        ).fetchall()
    assert [tuple(owner) for owner in owners] == [("acct1",)]
    assert len(attempt_rows) == 1
    assert len(receipts) == 1
    assert tuple(receipts[0]) == ("SUBMITTED", "acct2", None, 200, user_message_id)


def test_session_create_does_not_mutate_process_environment(tmp_path):
    client = make_client(tmp_path)
    client._validate_create_account = lambda _requested: ("acct1",)
    row = {
        "tenant_id": "t1",
        "principal_id": "p1",
        "requested_account": "acct1",
        "prompt_path": str(tmp_path / "prompt.txt"),
        "operation": "session.create",
        "job_id": "env-restore-job",
    }
    previous = {"last": {"conv_id": "old"}}
    conversation_id = "12345678-1234-4234-8234-123456789abc"

    def fake_create(*args, **kwargs):
        assert client._cli.ROTATION_PRIMARY == ("acct1",)
        assert kwargs["account"] == "acct1"
        kwargs["result_out"].update({
            "terminal_cause": "SUCCESS", "conversation_id": conversation_id,
            "account": "acct1", "outcomes": {"acct1": 200},
        })
        return 3

    with patch.dict(os.environ, {
        "CHATGPT_ANON_FALLBACK": "1",
        "CHATGPT_ALLOWED_ACCOUNTS": "acct2",
    }):
        with patch.object(client._cli, "load_rotation", return_value=previous), patch.object(
            client._cli, "create_chat_rotating", side_effect=fake_create
        ), patch.object(
            client, "_reconcile_session_create",
            return_value={"conversation_id": conversation_id, "account": "acct1", "receipt_durable": True},
        ) as reconcile:
            result = client._run_operation(row)
        reconcile.assert_called_once_with(row, conversation_id=conversation_id)
        assert result["conversation_id"] == conversation_id
        assert os.environ["CHATGPT_ANON_FALLBACK"] == "1"
        assert os.environ["CHATGPT_ALLOWED_ACCOUNTS"] == "acct2"
        assert client._cli.ROTATION_PRIMARY is None
    client.stop()



def test_stop_cancels_waiting_futures_and_restart_recovers_durable_queue(tmp_path):
    client = make_client(tmp_path)
    started = threading.Event()
    release = threading.Event()

    def slow_run(_row):
        started.set()
        assert release.wait(2)
        return {"conversation_id": "created", "account": "acct1", "receipt_durable": True}

    client._run_operation = slow_run
    first = client.enqueue(
        principal_id="p1", tenant_id="t1", operation="session.create",
        arguments={"account": "auto"}, idempotency_key="stop-active",
    )
    assert started.wait(1)
    second = client.enqueue(
        principal_id="p1", tenant_id="t1", operation="session.create",
        arguments={"account": "auto"}, idempotency_key="stop-queued",
    )

    stopper = threading.Thread(target=client.stop)
    stopper.start()
    shutdown_deadline = time.time() + 1
    while not client._executor._shutdown and time.time() < shutdown_deadline:
        time.sleep(0.001)
    assert client._executor._shutdown is True
    release.set()
    stopper.join(2)
    assert not stopper.is_alive()

    conn = client._connect()
    try:
        statuses = {
            row["job_id"]: row["status"]
            for row in conn.execute(
                "SELECT job_id,status FROM chatgpt_jobs WHERE job_id IN (?,?)",
                (first["job_id"], second["job_id"]),
            )
        }
    finally:
        conn.close()  # sqlite3.Connection.__exit__ commits but does not close.
    assert statuses[first["job_id"]] == "succeeded"
    assert statuses[second["job_id"]] == "queued"

    try:
        client.enqueue(
            principal_id="p1", tenant_id="t1", operation="session.create",
            arguments={"account": "auto"}, idempotency_key="after-stop",
        )
    except SessionOpsError as exc:
        assert exc.code == "SERVICE_UNAVAILABLE"
    else:
        raise AssertionError("closed executor accepted a new ChatGPT job")

    recovered_started = threading.Event()

    def recovered_run(_row):
        recovered_started.set()
        return {"conversation_id": "recovered", "account": "acct1", "receipt_durable": True}

    # Recovery is submitted asynchronously in __init__; keep the static stub
    # patched until the worker has completed the recovered job.
    with patch.object(ChatGPTDirectClient, "_run_operation", staticmethod(recovered_run)):
        restarted = ChatGPTDirectClient(
            client.database_path,
            repository_root=client.repository_root,
            accounts_dir=client.accounts_dir,
            runtime_dir=client.runtime_dir,
        )
        try:
            assert recovered_started.wait(1), "restart did not dispatch the durable queued job"
            deadline = time.time() + 2
            while time.time() < deadline:
                recovered = restarted.get_job(
                    principal_id="p1", tenant_id="t1", job_id=second["job_id"]
                )
                if recovered["status"] == "succeeded":
                    break
                time.sleep(0.01)
            assert recovered["status"] == "succeeded"
        finally:
            restarted.stop()


def test_direct_queue_rejects_a_second_process_until_shutdown(tmp_path):
    client = make_client(tmp_path)
    try:
        with client._connect() as conn:
            conn.execute(
                """INSERT INTO chatgpt_jobs(
                       job_id,tenant_id,principal_id,operation,idempotency_key,status,created_at,started_at
                   ) VALUES(?,?,?,?,?,'running',?,?)""",
                ("cgj_live-lock", "t1", "p1", "session.create", "live-lock-key", "2026-11-29T00:00:00Z", "2026-11-29T00:00:01Z"),
            )
        lock_path = tmp_path / "runtime" / ".chatgpt-direct-client.lock"
        database_lock_path = tmp_path / "mcp.sqlite3.lock"
        assert lock_path.exists() and database_lock_path.exists()
        assert lock_path.stat().st_mode & 0o777 == 0o600
        assert database_lock_path.stat().st_mode & 0o777 == 0o600
        alias = tmp_path / "queue-alias.sqlite3"
        alias.symlink_to(tmp_path / "mcp.sqlite3")
        child = """import sys
from pathlib import Path
from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient
try:
    client = ChatGPTDirectClient(
        sys.argv[1],
        repository_root=Path(sys.argv[2]),
        accounts_dir=Path(sys.argv[3]),
        runtime_dir=Path(sys.argv[4]),
    )
except Exception as exc:
    code = getattr(exc, "code", None)
    observed = code or type(exc).__name__
    print(observed)
    raise SystemExit(0 if observed == sys.argv[5] else 2)
else:
    client.stop()
    print("UNEXPECTED_LOCK_ACQUIRED")
    raise SystemExit(3)
"""
        repo_root = Path(__file__).resolve().parents[1]
        for database_path, runtime_dir, expected in (
            (tmp_path / "other.sqlite3", tmp_path / "runtime", "SERVICE_UNAVAILABLE"),
            (tmp_path / "mcp.sqlite3", tmp_path / "other-runtime", "SERVICE_UNAVAILABLE"),
            (alias, tmp_path / "runtime", "PermissionError"),
        ):
            result = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    child,
                    str(database_path),
                    str(repo_root),
                    str(tmp_path / "accounts"),
                    str(runtime_dir),
                    expected,
                ],
                cwd=repo_root,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            assert result.returncode == 0, result.stderr or result.stdout
            assert result.stdout.strip() == expected

        with pytest.raises(SessionOpsError) as exc:
            ChatGPTDirectClient(
                tmp_path / "mcp.sqlite3",
                repository_root=Path(__file__).resolve().parents[1],
                accounts_dir=tmp_path / "accounts",
                runtime_dir=tmp_path / "runtime",
            )
        assert exc.value.code == "SERVICE_UNAVAILABLE"
        with pytest.raises(PermissionError, match="must not contain symlinks"):
            ChatGPTDirectClient(
                alias,
                repository_root=Path(__file__).resolve().parents[1],
                accounts_dir=tmp_path / "accounts",
                runtime_dir=tmp_path / "runtime",
            )
        with client._connect() as conn:
            row = conn.execute("SELECT status,outcome_unknown FROM chatgpt_jobs WHERE job_id='cgj_live-lock'").fetchone()
        assert row["status"] == "running"
        assert row["outcome_unknown"] == 0
    finally:
        client.stop()

    replacement = ChatGPTDirectClient(
        tmp_path / "mcp.sqlite3",
        repository_root=Path(__file__).resolve().parents[1],
        accounts_dir=tmp_path / "accounts",
        runtime_dir=tmp_path / "runtime",
    )
    try:
        with replacement._connect() as conn:
            row = conn.execute("SELECT status,outcome_unknown FROM chatgpt_jobs WHERE job_id='cgj_live-lock'").fetchone()
        assert row["status"] == "failed"
        assert row["outcome_unknown"] == 1
    finally:
        replacement.stop()


def test_sqlite_job_claim_is_atomic_across_client_instances(tmp_path):
    client = make_client(tmp_path)
    job_id = "cgj_atomic-claim"
    with client._connect() as conn:
        conn.execute(
            """INSERT INTO chatgpt_jobs(
                   job_id,tenant_id,principal_id,operation,idempotency_key,status,created_at,payload_hash
               ) VALUES(?,?,?,?,?,'queued',?,?)""",
            (job_id, "t1", "p1", "session.create", "claim-key", "2026-11-29T00:00:00Z", "hash"),
        )
    competitor = object.__new__(ChatGPTDirectClient)
    competitor.database_path = client.database_path
    competitor._db_lock = threading.RLock()
    barrier = threading.Barrier(2)
    results = []
    result_lock = threading.Lock()

    def claim(adapter):
        barrier.wait(timeout=2)
        result = adapter._claim_job(job_id)
        with result_lock:
            results.append(result)

    first = threading.Thread(target=claim, args=(client,))
    second = threading.Thread(target=claim, args=(competitor,))
    try:
        first.start()
        second.start()
        first.join(timeout=5)
        second.join(timeout=5)
        assert not first.is_alive()
        assert not second.is_alive()
        assert sum(result is not None for result in results) == 1
        assert sum(result is None for result in results) == 1
        with client._connect() as conn:
            row = conn.execute("SELECT status FROM chatgpt_jobs WHERE job_id=?", (job_id,)).fetchone()
        assert row["status"] == "running"
    finally:
        client.stop()


def test_default_send_queue_is_one_active_plus_eight_waiting(tmp_path):
    client = make_client(tmp_path)
    assert client.max_workers == 1
    assert client._executor._max_workers == 1
    # Capacity includes the active job, leaving eight durable waiting slots.
    assert client.max_queue_size == 9


def test_direct_send_queue_rejects_capacity_above_nine(tmp_path):
    try:
        ChatGPTDirectClient(
            tmp_path / "mcp.sqlite3",
            repository_root=Path(__file__).resolve().parents[1],
            accounts_dir=tmp_path / "accounts",
            runtime_dir=tmp_path / "runtime",
            max_queue_size=10,
        )
    except ValueError as exc:
        assert "at most nine outstanding jobs" in str(exc)
    else:
        raise AssertionError("direct send queue accepted capacity above nine")


def test_direct_send_queue_rejects_non_integer_capacity_and_worker_values(tmp_path):
    for kwargs in ({"max_queue_size": 1.5}, {"max_queue_size": True}, {"max_workers": 1.0}, {"max_workers": True}):
        try:
            ChatGPTDirectClient(
                tmp_path / "mcp.sqlite3",
                repository_root=Path(__file__).resolve().parents[1],
                accounts_dir=tmp_path / "accounts",
                runtime_dir=tmp_path / "runtime",
                **kwargs,
            )
        except ValueError:
            continue
        raise AssertionError(f"direct send queue accepted invalid configuration: {kwargs!r}")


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


def test_read_session_429_persists_retry_after_for_pinned_account(tmp_path):
    client = make_client(tmp_path)
    client._store_owner("conv-rate", "tenant-a", "principal-a", "acct1")

    class FakeAPI:
        def _retry_after(self, fallback, body=None):
            assert fallback == 60
            assert body == "rate limited"
            return 73

        def live_tail_once(self, conversation_id, timeout):
            return None, None, 429, "rate limited"

    with patch.object(client._cli, "ChatGPTAPI", lambda account: FakeAPI()):
        with pytest.raises(SessionOpsError) as caught:
            client.read_session(
                principal_id="principal-a", tenant_id="tenant-a",
                conversation_id="conv-rate", limit=10,
            )

    assert caught.value.code == "RESOURCE_EXHAUSTED"
    assert caught.value.retryable is True
    rotation = client._cli.load_rotation()
    assert client._cli.is_unavailable(rotation, "acct1") is False
    assert client._get_harvest_cooldown_until("acct1") >= time.time() + 70
    assert client._get_submit_cooldown_until("acct1") <= time.time()
    assert "acct1" in client._active_accounts()


def test_read_session_429_cooldown_persistence_failure_quarantines_pinned_account(tmp_path):
    client = make_client(tmp_path)
    client._store_owner("conv-rate-persist-failure", "tenant-a", "principal-a", "acct1")

    class FakeAPI:
        def _retry_after(self, fallback, body=None):
            assert fallback == 60
            assert body == "rate limited"
            return 37

        def live_tail_once(self, conversation_id, timeout):
            return None, None, 429, "rate limited"

    with patch.object(client._cli, "ChatGPTAPI", lambda account: FakeAPI()), patch.object(
        client, "_persist_account_cooldown", return_value=False
    ):
        with pytest.raises(SessionOpsError) as caught:
            client.read_session(
                principal_id="principal-a", tenant_id="tenant-a",
                conversation_id="conv-rate-persist-failure", limit=10,
            )

    # The read_session() failure path must preserve the definitive 429 while
    # exposing cooldown persistence failure as a non-retryable result.
    assert caught.value.code == "RESOURCE_EXHAUSTED"
    assert caught.value.retryable is False
    assert "cooldown persistence failed" in str(caught.value)

    # Verify the fallback quarantine is durable and visible to account health.
    assert (client.runtime_dir / "account-quarantine.json").is_file()
    assert client._account_health("acct1")[0] == "cooldown_persistence_failed"
    assert "acct1" in client._emergency_unavailable_accounts

    # Exercise the real account admission path: auto admission excludes acct1,
    # and an explicit retry pinned to acct1 is rejected before any new work.
    admitted = client._validate_create_account("auto")
    assert "acct1" not in admitted
    assert "acct2" in admitted
    with pytest.raises(SessionOpsError) as rejected:
        client._validate_create_account("acct1")
    assert rejected.value.code == "RESOURCE_EXHAUSTED"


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


def test_explicit_create_uses_cli_strict_pin_and_work_item_context(tmp_path):
    client = make_client(tmp_path)
    previous = {"last": {"conv_id": "old"}}
    conversation_id = "12345678-1234-4234-8234-123456789abd"
    def fake_create(*args, **kwargs):
        assert client._cli.ROTATION_PRIMARY == ("acct1", "acct2")
        assert kwargs["account"] == "acct2"
        kwargs["result_out"].update({
            "terminal_cause": "SUCCESS", "conversation_id": conversation_id,
            "account": "acct2", "outcomes": {"acct2": 200},
        })
        return 3

    with patch.object(client._cli, "load_rotation", return_value=previous), patch.object(
        client._cli, "create_chat_rotating", side_effect=fake_create
    ) as create, patch.object(
        client, "_reconcile_session_create",
        return_value={"conversation_id": "new-conversation", "account": "acct2", "receipt_durable": True},
    ) as reconcile:
        result = client._run_operation({
            "operation": "session.create",
            "requested_account": "acct2",
            "prompt_path": str(tmp_path / "prompt.txt"),
            "tenant_id": "tenant",
            "principal_id": "principal",
            "job_id": "job-1",
        })
    assert result["conversation_id"] == "new-conversation"
    assert result["account"] == "acct2"
    reconcile.assert_called_once_with(
        {"operation": "session.create", "requested_account": "acct2", "prompt_path": str(tmp_path / "prompt.txt"),
         "tenant_id": "tenant", "principal_id": "principal", "job_id": "job-1"},
        conversation_id=conversation_id,
    )
    kwargs = create.call_args.kwargs
    assert kwargs["account"] == "acct2"
    assert kwargs["work_item_context"]["job_id"] == "job-1"
    assert client._cli.ROTATION_PRIMARY is None


def test_auto_create_all_429_returns_known_rate_limit_failure(tmp_path):
    client = make_client(tmp_path)
    previous = {"last": {"conv_id": "old"}}
    def fail_all_429(*args, **kwargs):
        kwargs["result_out"].update({
            "terminal_cause": "ANON_FALLBACK_BLOCKED",
            "outcomes": {"acct1": 429, "acct2": 429},
        })
        return 1
    with patch.object(client._cli, "load_rotation", return_value=previous), patch.object(
        client._cli, "create_chat_rotating", side_effect=fail_all_429
    ) as create:
        try:
            client._run_operation({
                "operation": "session.create",
                "requested_account": "auto",
                "prompt_path": str(tmp_path / "prompt.txt"),
                "tenant_id": "tenant",
                "principal_id": "principal",
                "job_id": "job-auto-429",
            })
        except SessionOpsError as exc:
            assert exc.code == "RESOURCE_EXHAUSTED"
            assert "all eligible ChatGPT accounts" in str(exc)
        else:
            raise AssertionError("all-account 429 was incorrectly reported as an unknown outcome")
    assert create.call_args.kwargs["account"] is None
    assert create.call_args.kwargs["work_item_context"]["job_id"] == "job-auto-429"


def test_explicit_create_429_returns_known_rate_limit_failure_after_cooldown(tmp_path):
    client = make_client(tmp_path)
    previous = {"last": {"conv_id": "old"}}
    def fail_pinned_429(*args, **kwargs):
        kwargs["result_out"].update({
            "terminal_cause": "ANON_FALLBACK_BLOCKED", "outcomes": {"acct2": 429},
        })
        return 1
    with patch.object(client._cli, "load_rotation", return_value=previous), patch.object(
        client._cli, "create_chat_rotating", side_effect=fail_pinned_429
    ) as create:
        try:
            client._run_operation({
                "operation": "session.create",
                "requested_account": "acct2",
                "prompt_path": str(tmp_path / "prompt.txt"),
                "tenant_id": "tenant",
                "principal_id": "principal",
                "job_id": "job-2",
            })
        except SessionOpsError as exc:
            assert exc.code == "RESOURCE_EXHAUSTED"
        else:
            raise AssertionError("explicit-account 429 was not surfaced as a known rate-limit failure")
    assert create.call_args.kwargs["account"] == "acct2"
    assert create.call_args.kwargs["work_item_context"]["job_id"] == "job-2"


def test_explicit_create_requirements_503_is_dependency_unavailable_not_unknown(tmp_path):
    client = make_client(tmp_path)
    previous = {"last": {"conv_id": "old"}}
    def fail_pinned_503(*args, **kwargs):
        kwargs["result_out"].update({
            "terminal_cause": "ANON_FALLBACK_BLOCKED", "outcomes": {"acct2": 503},
        })
        return 1
    with patch.object(client._cli, "load_rotation", return_value=previous), patch.object(
        client._cli, "create_chat_rotating", side_effect=fail_pinned_503
    ):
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
            assert "before conversation POST" in str(exc)
        else:
            raise AssertionError("requirements 503 was not classified as a pre-POST dependency failure")


@pytest.mark.parametrize("reply_complete", [False, None])
def test_incomplete_send_reply_is_unknown_and_idempotent_replay_never_posts_again(
    tmp_path, reply_complete
):
    client = make_client(tmp_path)
    client._store_owner("c1", "t1", "p1", "acct1")
    api = SimpleNamespace(_last_reply_text="partial reply")
    conv = SimpleNamespace(send_truncated=False, reply_complete=reply_complete)
    send_calls = []

    def fake_send(_api, conversation_id, prompt_path):
        send_calls.append((conversation_id, prompt_path))
        return 200, str(tmp_path / "reply.md"), conv

    arguments = {
        "conversation_id": "c1",
        "prompt": "return a complete answer",
        "account": "auto",
    }
    try:
        with patch.object(client._cli, "ChatGPTAPI", return_value=api), patch.object(
            client._cli, "send_prompt", side_effect=fake_send
        ):
            first = client.enqueue(
                principal_id="p1", tenant_id="t1", operation="session.send",
                arguments=arguments, idempotency_key="incomplete-reply-key",
            )
            deadline = time.time() + 2
            while time.time() < deadline:
                result = client.get_job(
                    principal_id="p1", tenant_id="t1", job_id=first["job_id"]
                )
                if result["status"] in ("succeeded", "failed"):
                    break
                time.sleep(0.01)

            assert result["status"] == "failed"
            assert result["outcome_unknown"] is True
            assert result["error"]["code"] == "OUTCOME_UNKNOWN"

            replay = client.enqueue(
                principal_id="p1", tenant_id="t1", operation="session.send",
                arguments=arguments, idempotency_key="incomplete-reply-key",
            )
            assert replay["job_id"] == first["job_id"]
            assert replay["status"] == "failed"
            assert replay["outcome_unknown"] is True
            assert len(send_calls) == 1
    finally:
        client.stop()


def test_definitive_send_429_is_rate_limited_and_cools_down_bound_account(tmp_path):
    client = make_client(tmp_path)
    client._store_owner("c429", "tenant-a", "principal-a", "acct1")
    api = SimpleNamespace(last_send_certainty="NOT_SUBMITTED")
    send_calls = []

    def fake_send(_api, conversation_id, prompt_path):
        send_calls.append((conversation_id, prompt_path))
        return 429, None, None

    arguments = {
        "conversation_id": "c429",
        "prompt": "send once",
        "account": "auto",
    }
    try:
        with patch.object(client._cli, "ChatGPTAPI", return_value=api), patch.object(
            client._cli, "send_prompt", side_effect=fake_send
        ):
            first = client.enqueue(
                principal_id="principal-a", tenant_id="tenant-a",
                operation="session.send", arguments=arguments,
                idempotency_key="known-429-key",
            )
            deadline = time.time() + 2
            while time.time() < deadline:
                result = client.get_job(
                    principal_id="principal-a", tenant_id="tenant-a",
                    job_id=first["job_id"],
                )
                if result["status"] in ("succeeded", "failed"):
                    break
                time.sleep(0.01)

            assert result["status"] == "failed"
            assert result["outcome_unknown"] is False
            assert result["error"]["code"] == "RESOURCE_EXHAUSTED"
            assert client._get_submit_cooldown_until("acct1") > time.time()
            assert client._get_harvest_cooldown_until("acct1") <= time.time()
            assert client._cli.is_unavailable(client._cli.load_rotation(), "acct1") is False

            replay = client.enqueue(
                principal_id="principal-a", tenant_id="tenant-a",
                operation="session.send", arguments=arguments,
                idempotency_key="known-429-key",
            )
            assert replay["job_id"] == first["job_id"]
            assert replay["error"]["code"] == "RESOURCE_EXHAUSTED"

            with pytest.raises(SessionOpsError) as blocked:
                client.enqueue(
                    principal_id="principal-a", tenant_id="tenant-a",
                    operation="session.send", arguments=arguments,
                    idempotency_key="known-429-new-key",
                )
            assert blocked.value.code == "RESOURCE_EXHAUSTED"
            assert len(send_calls) == 1
    finally:
        client.stop()


def test_429_with_unknown_send_certainty_does_not_mark_account_cooldown(tmp_path):
    client = make_client(tmp_path)
    client._store_owner("c429-unknown", "tenant-a", "principal-a", "acct1")
    api = SimpleNamespace(last_send_certainty="UNKNOWN")

    def fake_send(_api, conversation_id, prompt_path):
        return 429, None, None

    try:
        with patch.object(client._cli, "ChatGPTAPI", return_value=api), patch.object(
            client._cli, "send_prompt", side_effect=fake_send
        ):
            first = client.enqueue(
                principal_id="principal-a", tenant_id="tenant-a",
                operation="session.send",
                arguments={"conversation_id": "c429-unknown", "prompt": "send once", "account": "auto"},
                idempotency_key="unknown-429-key",
            )
            deadline = time.time() + 2
            while time.time() < deadline:
                result = client.get_job(
                    principal_id="principal-a", tenant_id="tenant-a",
                    job_id=first["job_id"],
                )
                if result["status"] in ("succeeded", "failed"):
                    break
                time.sleep(0.01)

            assert result["status"] == "failed"
            assert result["outcome_unknown"] is True
            assert result["error"]["code"] == "OUTCOME_UNKNOWN"
            assert "acct1" not in client._cli.load_rotation()["unavailable"]
    finally:
        client.stop()

def test_existing_session_requirements_429_is_known_pre_post_and_cools_bound_account(tmp_path):
    client = make_client(tmp_path)
    client._store_owner("creq-429", "tenant-a", "principal-a", "acct1")

    class Requirements429API:
        account = "acct1"
        is_anon = False
        last_status = 429
        last_body = '{"message":"rate limited"}'
        last_send_certainty = None

        def __init__(self):
            self.requirements_calls = 0
            self.send_calls = 0

        def live_tail(self, conversation_id, tries=2):
            return None, ""

        def cached_tail(self, conversation_id):
            return None

        def requirements(self):
            self.requirements_calls += 1
            self.last_status = 429
            return None, None

        def classify_failure(self, status, body):
            return "rate_limit"

        def _retry_after(self, fallback, body):
            return 0

        def send(self, *args, **kwargs):
            self.send_calls += 1
            raise AssertionError("conversation POST must not run without requirements")

    api = Requirements429API()

    def actual_preflight(_api, conversation_id, prompt_path):
        return client._cli._send_prompt_impl(
            _api,
            conversation_id,
            prompt_path,
            new_chat=False,
            thinking=False,
            text="send once",
        )

    try:
        with patch.object(client._cli, "ChatGPTAPI", return_value=api), patch.object(
            client._cli, "send_prompt", side_effect=actual_preflight
        ), patch("builtins.print"):
            first = client.enqueue(
                principal_id="principal-a", tenant_id="tenant-a",
                operation="session.send",
                arguments={"conversation_id": "creq-429", "prompt": "send once", "account": "auto"},
                idempotency_key="existing-requirements-429",
            )
            deadline = time.time() + 2
            while time.time() < deadline:
                result = client.get_job(
                    principal_id="principal-a", tenant_id="tenant-a",
                    job_id=first["job_id"],
                )
                if result["status"] in ("succeeded", "failed"):
                    break
                time.sleep(0.01)

        assert result["status"] == "failed"
        assert result["outcome_unknown"] is False
        assert result["error"]["code"] == "RESOURCE_EXHAUSTED"
        assert api.requirements_calls == 1
        assert api.send_calls == 0
        assert client._get_submit_cooldown_until("acct1") > time.time()
        assert client._get_harvest_cooldown_until("acct1") <= time.time()
        assert client._cli.is_unavailable(client._cli.load_rotation(), "acct1") is False
    finally:
        client.stop()


def test_existing_session_requirements_503_is_dependency_failure_not_unknown(tmp_path):
    client = make_client(tmp_path)
    client._store_owner("creq-503", "tenant-a", "principal-a", "acct1")

    class Requirements503API:
        account = "acct1"
        is_anon = False
        last_status = 503
        last_body = "upstream unavailable"
        last_send_certainty = None

        def __init__(self):
            self.requirements_calls = 0
            self.send_calls = 0

        def live_tail(self, conversation_id, tries=2):
            return None, ""

        def cached_tail(self, conversation_id):
            return None

        def requirements(self):
            self.requirements_calls += 1
            self.last_status = 503
            return None, None

        def classify_failure(self, status, body):
            return "upstream"

        def _retry_after(self, fallback, body):
            return 0

        def send(self, *args, **kwargs):
            self.send_calls += 1
            raise AssertionError("conversation POST must not run after failed requirements")

    api = Requirements503API()

    def actual_preflight(_api, conversation_id, prompt_path):
        return client._cli._send_prompt_impl(
            _api,
            conversation_id,
            prompt_path,
            new_chat=False,
            thinking=False,
            text="send once",
        )

    try:
        with patch.object(client._cli, "ChatGPTAPI", return_value=api), patch.object(
            client._cli, "send_prompt", side_effect=actual_preflight
        ), patch("builtins.print"):
            first = client.enqueue(
                principal_id="principal-a", tenant_id="tenant-a",
                operation="session.send",
                arguments={"conversation_id": "creq-503", "prompt": "send once", "account": "auto"},
                idempotency_key="existing-requirements-503",
            )
            deadline = time.time() + 2
            while time.time() < deadline:
                result = client.get_job(
                    principal_id="principal-a", tenant_id="tenant-a",
                    job_id=first["job_id"],
                )
                if result["status"] in ("succeeded", "failed"):
                    break
                time.sleep(0.01)

        assert result["status"] == "failed"
        assert result["outcome_unknown"] is False
        assert result["error"]["code"] == "DEPENDENCY_UNAVAILABLE"
        assert api.requirements_calls == 1
        assert api.send_calls == 0
    finally:
        client.stop()


def test_definitive_429_remains_known_when_cooldown_persistence_fails(tmp_path):
    client = make_client(tmp_path)
    client._store_owner("c429-persist-failure", "tenant-a", "principal-a", "acct1")
    api = SimpleNamespace(last_send_certainty="NOT_SUBMITTED")
    send_calls = []

    def fake_send(_api, conversation_id, prompt_path):
        send_calls.append((conversation_id, prompt_path))
        return 429, None, None

    try:
        with patch.object(client._cli, "ChatGPTAPI", return_value=api), patch.object(
            client._cli, "send_prompt", side_effect=fake_send
        ), patch.object(client, "_record_submit_rate_limit", return_value=False):
            first = client.enqueue(
                principal_id="principal-a", tenant_id="tenant-a",
                operation="session.send",
                arguments={
                    "conversation_id": "c429-persist-failure",
                    "prompt": "send once",
                    "account": "auto",
                },
                idempotency_key="known-429-persist-failure",
            )
            deadline = time.time() + 2
            while time.time() < deadline:
                result = client.get_job(
                    principal_id="principal-a", tenant_id="tenant-a",
                    job_id=first["job_id"],
                )
                if result["status"] in ("succeeded", "failed"):
                    break
                time.sleep(0.01)

            assert result["status"] == "failed"
            assert result["outcome_unknown"] is False
            assert result["error"]["code"] == "RESOURCE_EXHAUSTED"
            try:
                client.enqueue(
                    principal_id="principal-a", tenant_id="tenant-a",
                    operation="session.send",
                    arguments={
                        "conversation_id": "c429-persist-failure",
                        "prompt": "must not send while quarantined",
                        "account": "auto",
                    },
                    idempotency_key="known-429-after-persist-failure",
                )
                raise AssertionError("account should remain quarantined")
            except SessionOpsError as exc:
                assert exc.code == "RESOURCE_EXHAUSTED"
            assert len(send_calls) == 1
    finally:
        client.stop()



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

    restarted = ChatGPTDirectClient(
        database_path,
        repository_root=repository_root,
        accounts_dir=accounts_dir,
        runtime_dir=runtime_dir,
    )
    try:
        assert not (runtime_dir / ".account-quarantine-fatal").exists()
        assert restarted._active_accounts() == ("acct2",)
        state, _ = restarted._account_health("acct1")
        assert state == "cooldown_persistence_failed"
    finally:
        restarted.stop()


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
# Mainline regressions retained while preserving the PR-specific test suite.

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


def test_process_lock_cleanup_does_not_hide_non_oserror_after_oserror(monkeypatch):
    class BrokenLock:
        closed = False
        did_close = False

        def fileno(self):
            return 123

        def close(self):
            self.did_close = True
            raise ValueError("invalid close state")

    monkeypatch.setattr(
        direct_client_module.fcntl, "flock",
        lambda *_args: (_ for _ in ()).throw(OSError("unlock failed")),
    )
    lock_file = BrokenLock()
    with pytest.raises(ValueError, match="invalid close state"):
        direct_client_module._release_process_lock_files((lock_file,), suppress_errors=True)
    assert lock_file.did_close is True


def test_session_create_not_submitted_same_key_retry_appends_attempt_and_receipt(tmp_path):
    client = make_client(tmp_path)
    args = {"account": "acct1", "prompt": "safe retry"}
    with patch.object(client._executor, "submit") as submit:
        first = client.enqueue(principal_id="p1", tenant_id="t1", operation="session.create", arguments=args, idempotency_key="same-key-not-submitted-retry")
        submit.reset_mock()
        with client._connect() as conn:
            old = conn.execute("SELECT attempt_id FROM chatgpt_session_create_receipts WHERE job_id=?", (first["job_id"],)).fetchone()["attempt_id"]
            conn.execute("UPDATE chatgpt_jobs SET status='failed',error_json=?,outcome_unknown=0 WHERE job_id=?", (json.dumps({"code": "NOT_SUBMITTED", "retryable": True}), first["job_id"]))
            conn.execute("UPDATE chatgpt_session_create_receipts SET state='NOT_SUBMITTED' WHERE attempt_id=?", (old,))
        committed_before_dispatch = []
        def observe_committed_retry(*_args):
            with client._connect() as observer:
                committed = observer.execute(
                    "SELECT active_attempt_id FROM chatgpt_jobs WHERE job_id=?", (first["job_id"],)
                ).fetchone()[0]
                assert committed != old
                assert observer.execute(
                    "SELECT state FROM chatgpt_session_create_receipts WHERE attempt_id=?", (committed,)
                ).fetchone()[0] == "PREPARED"
                committed_before_dispatch.append(committed)
        submit.side_effect = observe_committed_retry
        retry = client.enqueue(principal_id="p1", tenant_id="t1", operation="session.create", arguments=args, idempotency_key="same-key-not-submitted-retry")
    assert retry["job_id"] == first["job_id"] and retry["status"] == "queued"
    submit.assert_called_once()
    assert len(committed_before_dispatch) == 1
    with client._connect() as conn:
        rows = conn.execute("SELECT attempt_id,state FROM chatgpt_session_create_receipts WHERE job_id=? ORDER BY created_at,attempt_id", (first["job_id"],)).fetchall()
        job = conn.execute("SELECT active_attempt_id,prompt_path FROM chatgpt_jobs WHERE job_id=?", (first["job_id"],)).fetchone()
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
    by_attempt = {row["attempt_id"]: row["state"] for row in rows}
    assert len(rows) == 2 and by_attempt[old] == "NOT_SUBMITTED"
    assert job["active_attempt_id"] != old and by_attempt[job["active_attempt_id"]] == "PREPARED"
    assert job["prompt_path"]
    with pytest.raises(SessionOpsError) as stale_attempt:
        client.mark_session_create_post_started(first["job_id"], "acct1", "123e4567-e89b-42d3-a456-426614174099", allowed_accounts=("acct1",), attempt_id=old)
    assert stale_attempt.value.code == "CONFLICT"
    client.stop()


def test_session_create_not_submitted_retry_zero_row_pointer_update_rolls_back_attempt_and_receipt(tmp_path):
    client = make_client(tmp_path)
    args = {"account": "acct1", "prompt": "retry rollback"}
    with patch.object(client._executor, "submit"):
        first = client.enqueue(
            principal_id="p1", tenant_id="t1", operation="session.create",
            arguments=args, idempotency_key="same-key-zero-row-retry",
        )
        with client._connect() as conn:
            old_attempt = conn.execute(
                "SELECT active_attempt_id FROM chatgpt_jobs WHERE job_id=?", (first["job_id"],)
            ).fetchone()[0]
            conn.execute(
                "UPDATE chatgpt_jobs SET status='failed',error_json=?,outcome_unknown=0 WHERE job_id=?",
                (json.dumps({"code": "NOT_SUBMITTED", "retryable": True}), first["job_id"]),
            )
            conn.execute(
                "UPDATE chatgpt_session_create_receipts SET state='NOT_SUBMITTED' WHERE attempt_id=?",
                (old_attempt,),
            )
            conn.execute(
                "CREATE TRIGGER ignore_retry_active_pointer BEFORE UPDATE OF active_attempt_id ON chatgpt_jobs "
                "WHEN OLD.job_id='" + first["job_id"] + "' BEGIN SELECT RAISE(IGNORE); END"
            )
        with pytest.raises(SessionOpsError) as rejected:
            client.enqueue(
                principal_id="p1", tenant_id="t1", operation="session.create",
                arguments=args, idempotency_key="same-key-zero-row-retry",
            )
        assert rejected.value.code == "CONFLICT"
        with client._connect() as conn:
            job = conn.execute(
                "SELECT active_attempt_id,status,outcome_unknown FROM chatgpt_jobs WHERE job_id=?",
                (first["job_id"],),
            ).fetchone()
            assert job["active_attempt_id"] == old_attempt
            assert job["status"] == "failed" and job["outcome_unknown"] == 0
            assert conn.execute(
                "SELECT COUNT(*) FROM chatgpt_session_create_attempts WHERE job_id=?",
                (first["job_id"],),
            ).fetchone()[0] == 1
            assert conn.execute(
                "SELECT COUNT(*) FROM chatgpt_session_create_receipts WHERE job_id=?",
                (first["job_id"],),
            ).fetchone()[0] == 1
            assert conn.execute(
                "SELECT state FROM chatgpt_session_create_receipts WHERE attempt_id=?",
                (old_attempt,),
            ).fetchone()[0] == "NOT_SUBMITTED"
    client.stop()


@pytest.mark.parametrize("blocked_state", ["POST_STARTED", "OUTCOME_UNKNOWN"])
def test_session_create_post_started_or_unknown_same_key_never_appends_retry(tmp_path, blocked_state):
    client = make_client(tmp_path)
    args = {"account": "acct1", "prompt": "never duplicate post"}
    with patch.object(client._executor, "submit"):
        first = client.enqueue(principal_id="p1", tenant_id="t1", operation="session.create", arguments=args, idempotency_key=f"no-replay-{blocked_state}")
        with client._connect() as conn:
            conn.execute("UPDATE chatgpt_jobs SET status='failed',outcome_unknown=1,error_json=? WHERE job_id=?", (json.dumps({"code": "OUTCOME_UNKNOWN", "retryable": False}), first["job_id"]))
            if blocked_state == "OUTCOME_UNKNOWN":
                conn.execute("UPDATE chatgpt_session_create_receipts SET state='POST_STARTED' WHERE job_id=?", (first["job_id"],))
            conn.execute("UPDATE chatgpt_session_create_receipts SET state=? WHERE job_id=?", (blocked_state, first["job_id"]))
        replay = client.enqueue(principal_id="p1", tenant_id="t1", operation="session.create", arguments=args, idempotency_key=f"no-replay-{blocked_state}")
    assert replay["job_id"] == first["job_id"] and replay["status"] == "failed"
    with client._connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM chatgpt_session_create_attempts WHERE job_id=?", (first["job_id"],)).fetchone()[0] == 1
    with patch.object(client, "_run_operation", side_effect=AssertionError("duplicate upstream POST")) as run_operation:
        client._execute_job(first["job_id"])
    run_operation.assert_not_called()
    client.stop()


def test_session_create_attempt_schema_enforces_job_binding_and_append_only_history(tmp_path):
    client = make_client(tmp_path)
    with patch.object(client._executor, "submit"):
        one = client.enqueue(principal_id="p1", tenant_id="t1", operation="session.create", arguments={"account": "acct1"}, idempotency_key="attempt-schema-one")
        two = client.enqueue(principal_id="p1", tenant_id="t1", operation="session.create", arguments={"account": "acct1"}, idempotency_key="attempt-schema-two")
    with client._connect() as conn:
        a1 = conn.execute("SELECT active_attempt_id FROM chatgpt_jobs WHERE job_id=?", (one["job_id"],)).fetchone()[0]
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE chatgpt_jobs SET active_attempt_id=? WHERE job_id=?", (a1, two["job_id"]))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE chatgpt_session_create_attempts SET created_at='changed' WHERE attempt_id=?", (a1,))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM chatgpt_session_create_attempts WHERE attempt_id=?", (a1,))
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
    client.stop()


def test_session_create_v0_migration_preserves_legacy_receipt_and_sets_active_attempt(tmp_path):
    db_path = tmp_path / "mcp.sqlite3"
    tmp_path.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("CREATE TABLE chatgpt_jobs(job_id TEXT PRIMARY KEY,tenant_id TEXT NOT NULL,principal_id TEXT NOT NULL,operation TEXT NOT NULL,idempotency_key TEXT NOT NULL,status TEXT NOT NULL,conversation_id TEXT,requested_account TEXT,resolved_account TEXT,prompt_path TEXT,created_at TEXT NOT NULL,started_at TEXT,completed_at TEXT,result_json TEXT,error_json TEXT,outcome_unknown INTEGER NOT NULL DEFAULT 0,payload_hash TEXT,UNIQUE(tenant_id,principal_id,operation,idempotency_key))")
        conn.execute("CREATE TABLE chatgpt_session_create_receipts(job_id TEXT PRIMARY KEY NOT NULL REFERENCES chatgpt_jobs(job_id) ON DELETE RESTRICT,tenant_id TEXT NOT NULL,principal_id TEXT NOT NULL,requested_account TEXT NOT NULL,account TEXT,state TEXT NOT NULL CHECK(state IN ('PREPARED','POST_STARTED','SUBMITTED','FINALIZED','OUTCOME_UNKNOWN','NOT_SUBMITTED')),user_message_id TEXT,submitted_at TEXT,http_status INTEGER,conversation_id TEXT,archive_path TEXT,archive_sha256 TEXT,archive_size INTEGER,created_at TEXT NOT NULL,CHECK(state!='FINALIZED' OR (conversation_id IS NOT NULL AND archive_path IS NOT NULL AND archive_sha256 IS NOT NULL AND archive_size IS NOT NULL AND archive_size>0)))")
        legacy_sql = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='chatgpt_session_create_receipts'").fetchone()[0]
        assert "job_id TEXT PRIMARY KEY" in legacy_sql
        assert conn.execute("PRAGMA table_info(chatgpt_session_create_receipts)").fetchall()[0][5] == 1
        conn.execute("INSERT INTO chatgpt_jobs(job_id,tenant_id,principal_id,operation,idempotency_key,status,requested_account,created_at) VALUES('cgj_legacy','t1','p1','session.create','legacy-key','failed','acct1','2026-01-01T00:00:00Z')")
        conn.execute("INSERT INTO chatgpt_jobs(job_id,tenant_id,principal_id,operation,idempotency_key,status,requested_account,created_at) VALUES('cgj_no_receipt','t1','p1','session.create','no-receipt-key','failed','acct1','2026-01-02T00:00:00Z')")
        conn.execute("INSERT INTO chatgpt_session_create_receipts VALUES('cgj_legacy','t1','p1','acct1',NULL,'NOT_SUBMITTED',NULL,NULL,NULL,NULL,NULL,NULL,NULL,'2026-01-01T00:00:00Z')")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO chatgpt_session_create_receipts VALUES('cgj_legacy','t1','p1','acct1',NULL,'NOT_SUBMITTED',NULL,NULL,NULL,NULL,NULL,NULL,NULL,'2026-01-01T00:00:01Z')")
    client = make_client(tmp_path)
    with client._connect() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
        job = conn.execute("SELECT active_attempt_id FROM chatgpt_jobs WHERE job_id='cgj_legacy'").fetchone()
        receipt = conn.execute("SELECT job_id,tenant_id,principal_id,requested_account,account,state,user_message_id,submitted_at,http_status,conversation_id,archive_path,archive_sha256,archive_size,created_at FROM chatgpt_session_create_receipts WHERE attempt_id=?", (job["active_attempt_id"],)).fetchone()
        assert conn.execute("SELECT COUNT(*) FROM chatgpt_session_create_attempts WHERE job_id='cgj_legacy'").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM chatgpt_session_create_attempts WHERE job_id='cgj_no_receipt'").fetchone()[0] == 0
        assert conn.execute("SELECT active_attempt_id FROM chatgpt_jobs WHERE job_id='cgj_no_receipt'").fetchone()[0] is None
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert tuple(receipt) == ("cgj_legacy", "t1", "p1", "acct1", None, "NOT_SUBMITTED", None, None, None, None, None, None, None, "2026-01-01T00:00:00Z")
    first_attempt = job["active_attempt_id"]
    client._initialize_database(None)
    with client._connect() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
        assert conn.execute("SELECT active_attempt_id FROM chatgpt_jobs WHERE job_id='cgj_legacy'").fetchone()[0] == first_attempt
        assert conn.execute("SELECT COUNT(*) FROM chatgpt_session_create_attempts WHERE job_id='cgj_legacy'").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM chatgpt_session_create_receipts WHERE job_id='cgj_legacy'").fetchone()[0] == 1
    client.stop()


def test_session_create_v0_migration_interruption_rolls_back_schema_and_history(tmp_path):
    db_path = tmp_path / "mcp.sqlite3"
    tmp_path.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("CREATE TABLE chatgpt_jobs(job_id TEXT PRIMARY KEY,tenant_id TEXT NOT NULL,principal_id TEXT NOT NULL,operation TEXT NOT NULL,idempotency_key TEXT NOT NULL,status TEXT NOT NULL,conversation_id TEXT,requested_account TEXT,resolved_account TEXT,prompt_path TEXT,created_at TEXT NOT NULL,started_at TEXT,completed_at TEXT,result_json TEXT,error_json TEXT,outcome_unknown INTEGER NOT NULL DEFAULT 0,payload_hash TEXT,UNIQUE(tenant_id,principal_id,operation,idempotency_key))")
        conn.execute("CREATE TABLE chatgpt_session_create_receipts(job_id TEXT PRIMARY KEY NOT NULL REFERENCES chatgpt_jobs(job_id) ON DELETE RESTRICT,tenant_id TEXT NOT NULL,principal_id TEXT NOT NULL,requested_account TEXT NOT NULL,account TEXT,state TEXT NOT NULL CHECK(state IN ('PREPARED','POST_STARTED','SUBMITTED','FINALIZED','OUTCOME_UNKNOWN','NOT_SUBMITTED')),user_message_id TEXT,submitted_at TEXT,http_status INTEGER,conversation_id TEXT,archive_path TEXT,archive_sha256 TEXT,archive_size INTEGER,created_at TEXT NOT NULL,CHECK(state!='FINALIZED' OR (conversation_id IS NOT NULL AND archive_path IS NOT NULL AND archive_sha256 IS NOT NULL AND archive_size IS NOT NULL AND archive_size>0)))")
        conn.execute("INSERT INTO chatgpt_jobs(job_id,tenant_id,principal_id,operation,idempotency_key,status,requested_account,created_at) VALUES('cgj_interrupted','t1','p1','session.create','interrupted-key','failed','acct1','2026-01-01T00:00:00Z')")
        conn.execute("INSERT INTO chatgpt_session_create_receipts VALUES('cgj_interrupted','t1','p1','acct1',NULL,'NOT_SUBMITTED',NULL,NULL,NULL,NULL,NULL,NULL,NULL,'2026-01-01T00:00:00Z')")
        conn.execute("CREATE TRIGGER fail_v0_migration BEFORE UPDATE ON chatgpt_jobs WHEN NEW.job_id='cgj_interrupted' BEGIN SELECT RAISE(ABORT,'injected migration interruption'); END")
    client = object.__new__(ChatGPTDirectClient)
    client.database_path = db_path
    client._db_lock = threading.RLock()
    with pytest.raises(sqlite3.IntegrityError, match="injected migration interruption"):
        client._initialize_database(None)
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
        table_names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "chatgpt_session_create_attempts" not in table_names
        assert "chatgpt_session_create_receipts_v0" not in table_names
        legacy_sql = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='chatgpt_session_create_receipts'").fetchone()[0]
        assert "job_id TEXT PRIMARY KEY" in legacy_sql
        assert conn.execute("SELECT COUNT(*) FROM chatgpt_session_create_receipts WHERE job_id='cgj_interrupted'").fetchone()[0] == 1
        assert "active_attempt_id" not in {row[1] for row in conn.execute("PRAGMA table_info(chatgpt_jobs)")}


def test_mcp_session_create_post_429_e2e(tmp_path, monkeypatch):
    c, A1, A2, NS, OU, ts = make_client(tmp_path), "acct1", "acct2", "NOT_SUBMITTED", "OUTCOME_UNKNOWN", "2026-01-01T00:00:00Z"
    try:
        with patch.object(c, "_execute_job"):
            j1, j2, j3 = [c.enqueue(principal_id="p", tenant_id="t", operation="session.create", arguments={"account": a, "prompt": k}, idempotency_key=k)["job_id"] for a, k in (("auto", "k1"), ("auto", "k2"), (A1, "k3"))]
        cli, rc, cs, rl = c._cli, c._cli.ChatGPTAPI, [], {A1}
        class FA:
            is_anon, last_status, last_body, last_send_certainty = False, 200, "", None
            _rate_seconds_from, extract_reply_sse_checked, _retry_after, send = staticmethod(rc._rate_seconds_from), staticmethod(rc.extract_reply_sse_checked), rc._retry_after, rc.send
            def __init__(s, account=A1): s.account, s.base_dir, s.last_headers = account, str(c.runtime_dir), {}
            def requirements(s): cs.append(("req", s.account)); return "t", "p"
            def req(s, *a, **kw):
                cs.append(("post", s.account))
                if s.account in rl: s.last_status, s.last_headers, s.last_body = 429, {"retry-after": "80"}, "{}"; return 429, "{}"
                s.last_status = 200; cb = kw.get("on_response_headers"); cb and cb(200, {}); return 200, ""
        for k, v in (("ChatGPTAPI", FA), ("log_begin", lambda *a, **k: ("t", "/tmp/b")), ("log_end", lambda *a, **k: None)): monkeypatch.setattr(cli, k, v)
        # Job 1 hits conversation POST 429 on acct1: must NOT downgrade POST_STARTED
        # or rotate to acct2, but MUST persist cooldown and advance cursor.
        c._execute_job(j1)
        assert cs == [("req", A1), ("post", A1)]
        q = lambda cn, j: ([tuple(r) for r in cn.execute("SELECT account,state,http_status FROM chatgpt_session_create_receipts WHERE job_id=? ORDER BY created_at", (j,))], tuple(cn.execute("SELECT status,phase,outcome_unknown,error_json FROM chatgpt_jobs WHERE job_id=?", (j,)).fetchone()))
        with c._connect() as cn: r1, w1 = q(cn, j1); rot = cli.load_rotation()
        assert (r1, w1[0], w1[2], json.loads(w1[3]), rot["cursor"]) == ([(A1, OU, None)], "failed", 1, {"code": OU, "retryable": False}, 1)
        assert A1 not in rot["unavailable"] and 70.0 <= c._get_submit_cooldown_until(A1) - time.time() <= 85.0 and c._get_harvest_cooldown_until(A1) <= 0
        # Job 2 (independent) skips cooled acct1 and succeeds on acct2 (no deadlock).
        cs.clear(); c._execute_job(j2)
        assert cs == [("req", A2), ("post", A2)]
        with c._connect() as cn: r2, w2 = q(cn, j2); cn.execute("UPDATE chatgpt_jobs SET status='running',started_at=? WHERE job_id=?", (ts, j3))
        assert (r2, w2[:3]) == ([(A2, "SUBMITTED", 200)], ("running", "RECONCILE_PENDING", 0))
        # DB triggers must strictly forbid POST_STARTED -> NOT_SUBMITTED even with http_status=429.
        c.mark_session_create_post_started(j3, A1, "123e4567-e89b-42d3-a456-426614174088", allowed_accounts=(A1,))
        er = lambda m: pytest.raises(sqlite3.IntegrityError, match=m)
        for s in (f"state='{NS}',http_status=429", f"state='{NS}',http_status=500", f"state='{NS}'"):
            with c._connect() as cn, er("invalid session.create"): cn.execute(f"UPDATE chatgpt_session_create_receipts SET {s} WHERE job_id=?", (j3,))
        with sqlite3.connect(c.database_path) as cn:
            cn.execute("INSERT INTO chatgpt_work_item_submit_receipts(attempt_id,job_id,work_item_id,tenant_id,principal_id,account,conversation_id,session_link_id,state,created_at,post_started_at) VALUES('a','j','w','t','p',?,'c','s','POST_STARTED',?,?)", (A1, ts, ts))
            for s in (f"state='{NS}',http_status=429", f"state='{NS}'"):
                with er("invalid WorkItem"): cn.execute(f"UPDATE chatgpt_work_item_submit_receipts SET {s} WHERE attempt_id='a'")
    finally:
        c.stop()


def test_session_create_mixed_429_and_none_not_resource_exhausted(tmp_path, monkeypatch):
    c = make_client(tmp_path)
    try:
        with patch.object(c, "_execute_job"):
            j = c.enqueue(principal_id="p", tenant_id="t", operation="session.create", arguments={"account": "auto", "prompt": "k"}, idempotency_key="k_mix")["job_id"]
        monkeypatch.setattr(c._cli, "create_chat_rotating", lambda *a, result_out=None, **kw: (result_out.update({"terminal_cause": "ALL_ACCOUNTS_FAILED", "attempts": [{"account": "acct1", "status": 429}, {"account": "acct2", "status": None}]}) if result_out is not None else None) or 1)
        monkeypatch.setattr(c._cli, "load_rotation", lambda: {"unavailable": {"acct1": {"reason": "HTTP 429"}, "acct2": {"reason": "timeout"}}})
        c._execute_job(j)
        with c._connect() as cn:
            err = json.loads(cn.execute("SELECT error_json FROM chatgpt_jobs WHERE job_id=?", (j,)).fetchone()[0])
        assert err["code"] == "DEPENDENCY_UNAVAILABLE"
    finally:
        c.stop()
