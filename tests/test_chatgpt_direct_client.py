import json
import gc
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


def make_client(tmp_path, **client_kwargs):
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
        **client_kwargs,
    )
    with client._connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO chatgpt_account_health VALUES(?,?,?,?)",
            ("acct4", "operator_disabled", "disabled in test", "2026-01-01T00:00:00Z"),
        )
    return client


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
    completed = {"last": {"conv_id": "new", "account": "acct1"}}

    def fake_create(*args, **kwargs):
        assert client._cli.ROTATION_PRIMARY == ("acct1",)
        assert kwargs["account"] == "acct1"
        return 0

    with patch.dict(os.environ, {
        "CHATGPT_ANON_FALLBACK": "1",
        "CHATGPT_ALLOWED_ACCOUNTS": "acct2",
    }):
        with patch.object(client._cli, "load_rotation", side_effect=[previous, completed]), patch.object(
            client._cli, "create_chat_rotating", side_effect=fake_create
        ), patch.object(client, "_store_owner"):
            result = client._run_operation(row)
        assert result["conversation_id"] == "new"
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


def test_direct_send_queue_rejects_capacity_above_sixty_four(tmp_path):
    try:
        ChatGPTDirectClient(
            tmp_path / "mcp.sqlite3",
            repository_root=Path(__file__).resolve().parents[1],
            accounts_dir=tmp_path / "accounts",
            runtime_dir=tmp_path / "runtime",
            max_queue_size=65,
        )
    except ValueError as exc:
        assert "at most 64" in str(exc)
    else:
        raise AssertionError("direct send queue accepted capacity above sixty-four")


def test_from_env_configures_bounded_worker_pool(tmp_path):
    with patch.dict(os.environ, {
        "SO_MCP_CHATGPT_WORKERS": "30",
        "SO_MCP_CHATGPT_MAX_QUEUE": "32",
    }), patch.object(ChatGPTDirectClient, "__init__", return_value=None) as init:
        ChatGPTDirectClient.from_env(tmp_path / "jobs.sqlite3")
    assert init.call_args.kwargs["max_workers"] == 30
    assert init.call_args.kwargs["max_queue_size"] == 32
    assert init.call_args.kwargs["max_inflight"] == 4


def test_direct_send_queue_rejects_unsafe_inflight_limits(tmp_path):
    for kwargs in (
        {"max_workers": 30, "max_inflight": 5},
        {"max_workers": 2, "max_inflight": 3},
        {"max_workers": 4, "max_inflight": 0},
        {"max_workers": 4, "max_inflight": True},
        {"max_workers": 31},
    ):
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
        raise AssertionError(f"direct send queue accepted unsafe inflight limit: {kwargs!r}")


def _insert_queued_send(client, job_id, conversation_id, account, created_at):
    with client._connect() as conn:
        conn.execute(
            "INSERT INTO chatgpt_session_owners VALUES(?,?,?,?,?)",
            (conversation_id, "t1", "p1", account, created_at),
        )
        conn.execute(
            """INSERT INTO chatgpt_jobs(
                job_id,tenant_id,principal_id,operation,idempotency_key,status,
                conversation_id,requested_account,created_at,payload_hash
            ) VALUES(?,?,?,'session.send',?,'queued',?,?,?,?)""",
            (job_id, "t1", "p1", job_id + "-key", conversation_id,
             account, created_at, "hash-" + job_id),
        )


def _insert_queued_create(client, job_id, created_at):
    with client._connect() as conn:
        conn.execute(
            """INSERT INTO chatgpt_jobs(
                job_id,tenant_id,principal_id,operation,idempotency_key,status,
                requested_account,created_at,payload_hash
            ) VALUES(?,?,?,'session.create',?,'queued','auto',?,?)""",
            (job_id, "t1", "p1", job_id + "-key", created_at, "hash-" + job_id),
        )


def test_one_dispatcher_four_collectors_is_valid_configuration(tmp_path):
    client = make_client(tmp_path, max_workers=1, max_inflight=4, max_queue_size=9)
    assert client._executor._max_workers == 1
    assert client._collector_executor._max_workers == 4
    assert client.max_inflight == 4
    client.stop()


def test_single_dispatcher_can_feed_four_collectors(tmp_path):
    client = make_client(tmp_path, max_workers=1, max_inflight=4, max_queue_size=9)
    for account in ("acct3", "acct6"):
        root = client.accounts_dir / account
        root.mkdir(mode=0o700)
        (root / "cookies.json").write_text(
            json.dumps([{"name": "session", "value": "test-cookie", "domain": ".chatgpt.com"}]),
            encoding="utf-8",
        )
        (root / "access_token.txt").write_text("test-token", encoding="utf-8")
    jobs = (
        ("one-dispatcher-a1", "one-dispatcher-conv-a1", "acct1"),
        ("one-dispatcher-a2", "one-dispatcher-conv-a2", "acct2"),
        ("one-dispatcher-a3", "one-dispatcher-conv-a3", "acct3"),
        ("one-dispatcher-a6", "one-dispatcher-conv-a6", "acct6"),
    )
    for index, (job_id, conversation_id, account) in enumerate(jobs, start=1):
        _insert_queued_send(
            client, job_id, conversation_id, account,
            "2026-11-29T00:00:%02dZ" % index,
        )

    lock = threading.Lock()
    started = set()
    all_started = threading.Event()
    release = threading.Event()

    def hold_collector(row):
        with lock:
            started.add(row["job_id"])
            if len(started) == 4:
                all_started.set()
        assert release.wait(5), "collector did not receive release"
        return {
            "conversation_id": row["conversation_id"],
            "account": row["requested_account"],
            "receipt_durable": True,
        }

    client._run_operation = hold_collector
    client._schedule_queued_jobs()
    try:
        assert all_started.wait(3), (
            "one dispatcher did not hand off four distinct-account jobs "
            "to the four collector threads: %r" % sorted(started)
        )
        assert client._executor._max_workers == 1
        assert client._collector_executor._max_workers == 4
        with client._connect() as conn:
            running = conn.execute(
                "SELECT count(*) FROM chatgpt_jobs WHERE status='running'"
            ).fetchone()[0]
        assert running == 4
    finally:
        release.set()

    deadline = time.time() + 5
    while time.time() < deadline:
        states = {
            job_id: client.get_job(
                principal_id="p1", tenant_id="t1", job_id=job_id
            )["status"]
            for job_id, _, _ in jobs
        }
        if all(state == "succeeded" for state in states.values()):
            break
        time.sleep(0.01)
    assert states == {job_id: "succeeded" for job_id, _, _ in jobs}
    client.stop()


def test_dispatcher_worker_is_free_while_collector_holds_sse_operation(tmp_path):
    client = make_client(tmp_path, max_workers=1, max_inflight=1)
    _insert_queued_send(client, "collector-held", "collector-conv", "acct1", "2026-11-29T00:00:01Z")
    collector_started = threading.Event()
    release_collector = threading.Event()
    worker_probe = threading.Event()

    def slow_remote_operation(_row):
        collector_started.set()
        assert release_collector.wait(4)
        return {"conversation_id": "collector-conv", "account": "acct1", "receipt_durable": True}

    client._run_operation = slow_remote_operation
    client._schedule_queued_jobs()
    try:
        assert collector_started.wait(2), "collector did not start the remote operation"
        # The one dispatcher worker must have returned after handing off the
        # claimed row, even though the collector remains blocked on the stream.
        probe = client._executor.submit(worker_probe.set)
        assert worker_probe.wait(1), "dispatcher worker remained blocked by upstream generation"
        probe.result(timeout=1)
        with client._connect() as conn:
            status = conn.execute(
                "SELECT status FROM chatgpt_jobs WHERE job_id='collector-held'"
            ).fetchone()["status"]
        assert status == "running"
    finally:
        release_collector.set()
    deadline = time.time() + 3
    while time.time() < deadline:
        result = client.get_job(principal_id="p1", tenant_id="t1", job_id="collector-held")
        if result["status"] == "succeeded":
            break
        time.sleep(0.01)
    assert result["status"] == "succeeded"

def test_deferred_claim_job_remains_a_fifo_blocker_for_its_account(tmp_path):
    client = make_client(tmp_path, max_workers=4, max_inflight=2)
    _insert_queued_send(client, "deferred-first", "deferred-conv-1", "acct1", "2026-11-29T00:00:01Z")
    _insert_queued_send(client, "deferred-later", "deferred-conv-2", "acct1", "2026-11-29T00:00:02Z")
    _insert_queued_send(client, "deferred-other", "deferred-conv-3", "acct2", "2026-11-29T00:00:03Z")
    client._deferred_claim_jobs.add("deferred-first")
    submitted = []
    with patch.object(client._executor, "submit", side_effect=lambda fn, job_id: submitted.append(job_id)):
        client._schedule_queued_jobs()
        assert submitted == ["deferred-other"]
        client._wake_queued_job("deferred-first")
        assert submitted == ["deferred-other", "deferred-first"]
        assert "deferred-later" not in submitted

def test_deferred_create_remains_a_global_fifo_barrier(tmp_path):
    client = make_client(tmp_path, max_workers=4, max_inflight=2)
    _insert_queued_create(client, "deferred-create", "2026-11-29T00:00:01Z")
    _insert_queued_send(client, "deferred-send-after", "deferred-conv-after", "acct2", "2026-11-29T00:00:02Z")
    client._deferred_claim_jobs.add("deferred-create")
    submitted = []
    with patch.object(client._executor, "submit", side_effect=lambda fn, job_id: submitted.append(job_id)):
        client._schedule_queued_jobs()
        assert submitted == []
        client._wake_queued_job("deferred-create")
        assert submitted == ["deferred-create"]
        assert "deferred-send-after" not in submitted

def test_deferred_send_remains_a_predecessor_of_later_create_barrier(tmp_path):
    client = make_client(tmp_path, max_workers=4, max_inflight=2)
    _insert_queued_send(client, "deferred-before-create", "deferred-before-conv", "acct1", "2026-11-29T00:00:01Z")
    _insert_queued_create(client, "create-after-deferred", "2026-11-29T00:00:02Z")
    _insert_queued_send(client, "send-after-create", "send-after-conv", "acct2", "2026-11-29T00:00:03Z")
    client._deferred_claim_jobs.add("deferred-before-create")
    submitted = []
    with patch.object(client._executor, "submit", side_effect=lambda fn, job_id: submitted.append(job_id)):
        client._schedule_queued_jobs()
        assert submitted == []
        # The SQLite claim guard must agree with the scheduler. The later
        # create remains queued and cannot spin through repeated wake-ups.
        assert client._claim_job("create-after-deferred") is None
        client._schedule_queued_jobs()
        assert submitted == []
        client._wake_queued_job("deferred-before-create")
        assert submitted == ["deferred-before-create"]
        assert "create-after-deferred" not in submitted
        assert "send-after-create" not in submitted


def test_multiworker_scheduler_runs_distinct_accounts_and_serializes_each_account(tmp_path):
    client = make_client(
        tmp_path, max_workers=30, max_inflight=3, max_queue_size=32,
    )
    _insert_queued_send(client, "send-a1", "conv-a1", "acct1", "2026-11-29T00:00:01Z")
    _insert_queued_send(client, "send-a1-later", "conv-a2", "acct1", "2026-11-29T00:00:02Z")
    _insert_queued_send(client, "send-a2", "conv-b1", "acct2", "2026-11-29T00:00:03Z")
    _insert_queued_send(client, "send-a4", "conv-d1", "acct4", "2026-11-29T00:00:04Z")
    submitted = []
    with patch.object(client._executor, "submit", side_effect=lambda fn, job_id: submitted.append(job_id)):
        client._schedule_queued_jobs()
        assert submitted == ["send-a1", "send-a2", "send-a4"]
        with client._connect() as conn:
            conn.execute("UPDATE chatgpt_jobs SET status='succeeded' WHERE job_id='send-a1'")
        assert client._release_dispatch_reservation("send-a1") is True
        client._schedule_queued_jobs()
        assert submitted == ["send-a1", "send-a2", "send-a4", "send-a1-later"]
    assert client._executor._max_workers == 30
    assert client.max_inflight == 3


def test_unknown_send_holds_its_account_and_conversation_until_reconciled(tmp_path):
    client = make_client(tmp_path, max_workers=4, max_inflight=2)
    _insert_queued_send(client, "unknown-send", "unknown-conv", "acct1", "2026-11-29T00:00:01Z")
    _insert_queued_send(client, "blocked-same-account", "other-conv-acct1", "acct1", "2026-11-29T00:00:02Z")
    _insert_queued_send(client, "allowed-other-account", "other-conv-acct2", "acct2", "2026-11-29T00:00:03Z")
    with client._connect() as conn:
        conn.execute(
            "UPDATE chatgpt_jobs SET status='failed',outcome_unknown=1 WHERE job_id='unknown-send'"
        )
    submitted = []
    with patch.object(client._executor, "submit", side_effect=lambda fn, job_id: submitted.append(job_id)):
        client._schedule_queued_jobs()
        assert submitted == ["allowed-other-account"]
        with client._connect() as conn:
            conn.execute("UPDATE chatgpt_jobs SET status='succeeded',outcome_unknown=0 WHERE job_id='unknown-send'")
        client._schedule_queued_jobs()
        assert submitted == ["allowed-other-account", "blocked-same-account"]


def test_unknown_create_holds_global_rotation_barrier(tmp_path):
    client = make_client(tmp_path, max_workers=4, max_inflight=2)
    _insert_queued_create(client, "unknown-create", "2026-11-29T00:00:01Z")
    _insert_queued_send(client, "send-after-unknown-create", "conv-after-unknown-create", "acct2", "2026-11-29T00:00:02Z")
    with client._connect() as conn:
        conn.execute(
            "UPDATE chatgpt_jobs SET status='failed',outcome_unknown=1 WHERE job_id='unknown-create'"
        )
    submitted = []
    with patch.object(client._executor, "submit", side_effect=lambda fn, job_id: submitted.append(job_id)):
        client._schedule_queued_jobs()
    assert submitted == []


def test_claim_refuses_send_when_same_account_has_unknown_outcome(tmp_path):
    client = make_client(tmp_path, max_workers=4, max_inflight=2)
    _insert_queued_send(client, "claim-unknown", "claim-unknown-conv", "acct1", "2026-11-29T00:00:01Z")
    _insert_queued_send(client, "claim-after-unknown", "claim-after-unknown-conv", "acct1", "2026-11-29T00:00:02Z")
    with client._connect() as conn:
        conn.execute(
            "UPDATE chatgpt_jobs SET status='failed',outcome_unknown=1 WHERE job_id='claim-unknown'"
        )
    assert client._claim_job("claim-after-unknown") is None


def test_deferred_claim_job_remains_a_fifo_blocker_for_its_account(tmp_path):
    client = make_client(tmp_path, max_workers=4, max_inflight=2)
    _insert_queued_send(client, "deferred-first", "deferred-conv-1", "acct1", "2026-11-29T00:00:01Z")
    _insert_queued_send(client, "deferred-later", "deferred-conv-2", "acct1", "2026-11-29T00:00:02Z")
    _insert_queued_send(client, "deferred-other", "deferred-conv-3", "acct2", "2026-11-29T00:00:03Z")
    client._deferred_claim_jobs.add("deferred-first")
    submitted = []
    with patch.object(client._executor, "submit", side_effect=lambda fn, job_id: submitted.append(job_id)):
        client._schedule_queued_jobs()
        assert submitted == ["deferred-other"]
        client._wake_queued_job("deferred-first")
        assert submitted == ["deferred-other", "deferred-first"]
        assert "deferred-later" not in submitted


def test_deferred_create_remains_a_global_fifo_barrier(tmp_path):
    client = make_client(tmp_path, max_workers=4, max_inflight=2)
    _insert_queued_create(client, "deferred-create", "2026-11-29T00:00:01Z")
    _insert_queued_send(client, "deferred-send-after", "deferred-conv-after", "acct2", "2026-11-29T00:00:02Z")
    client._deferred_claim_jobs.add("deferred-create")
    submitted = []
    with patch.object(client._executor, "submit", side_effect=lambda fn, job_id: submitted.append(job_id)):
        client._schedule_queued_jobs()
        assert submitted == []
        client._wake_queued_job("deferred-create")
        assert submitted == ["deferred-create"]
        assert "deferred-send-after" not in submitted


def test_multiworker_scheduler_keeps_create_as_an_exclusive_fifo_barrier(tmp_path):
    client = make_client(tmp_path, max_workers=8, max_inflight=3)
    _insert_queued_send(client, "before-create", "conv-before", "acct1", "2026-11-29T00:00:01Z")
    _insert_queued_create(client, "create-barrier", "2026-11-29T00:00:02Z")
    _insert_queued_send(client, "after-create", "conv-after", "acct2", "2026-11-29T00:00:03Z")
    submitted = []
    with patch.object(client._executor, "submit", side_effect=lambda fn, job_id: submitted.append(job_id)):
        client._schedule_queued_jobs()
        assert submitted == ["before-create"]
        with client._connect() as conn:
            conn.execute("UPDATE chatgpt_jobs SET status='succeeded' WHERE job_id='before-create'")
        client._release_dispatch_reservation("before-create")
        client._schedule_queued_jobs()
        assert submitted == ["before-create", "create-barrier"]
        with client._connect() as conn:
            conn.execute("UPDATE chatgpt_jobs SET status='succeeded' WHERE job_id='create-barrier'")
        client._release_dispatch_reservation("create-barrier")
        client._schedule_queued_jobs()
        assert submitted == ["before-create", "create-barrier", "after-create"]


def test_job_claim_enforces_same_account_fifo_even_if_scheduler_is_bypassed(tmp_path):
    client = make_client(tmp_path, max_workers=4, max_inflight=2)
    _insert_queued_send(client, "claim-first", "claim-conv-1", "acct1", "2026-11-29T00:00:01Z")
    _insert_queued_send(client, "claim-second", "claim-conv-2", "acct1", "2026-11-29T00:00:02Z")
    assert client._claim_job("claim-second") is None
    first = client._claim_job("claim-first")
    assert first is not None and first["status"] == "running"
    assert client._claim_job("claim-second") is None
    with client._connect() as conn:
        conn.execute("UPDATE chatgpt_jobs SET status='succeeded' WHERE job_id='claim-first'")
    second = client._claim_job("claim-second")
    assert second is not None and second["status"] == "running"


def test_job_claim_keeps_session_create_as_an_exclusive_fifo_barrier(tmp_path):
    client = make_client(tmp_path, max_workers=4, max_inflight=2)
    _insert_queued_send(client, "barrier-send-before", "barrier-conv-before", "acct1", "2026-11-29T00:00:01Z")
    _insert_queued_create(client, "barrier-create", "2026-11-29T00:00:02Z")
    _insert_queued_send(client, "barrier-send-after", "barrier-conv-after", "acct2", "2026-11-29T00:00:03Z")

    assert client._claim_job("barrier-create") is None
    before = client._claim_job("barrier-send-before")
    assert before is not None and before["status"] == "running"
    assert client._claim_job("barrier-create") is None
    assert client._claim_job("barrier-send-after") is None
    with client._connect() as conn:
        conn.execute("UPDATE chatgpt_jobs SET status='succeeded' WHERE job_id='barrier-send-before'")
    create = client._claim_job("barrier-create")
    assert create is not None and create["status"] == "running"
    assert client._claim_job("barrier-send-after") is None
    with client._connect() as conn:
        conn.execute("UPDATE chatgpt_jobs SET status='succeeded' WHERE job_id='barrier-create'")
    after = client._claim_job("barrier-send-after")
    assert after is not None and after["status"] == "running"


def test_shutdown_drains_active_pool_and_restart_recovers_waiting_jobs(tmp_path):
    client = make_client(tmp_path, max_workers=8, max_inflight=2, max_queue_size=12)
    _insert_queued_send(client, "shutdown-a", "shutdown-conv-a", "acct1", "2026-11-29T00:00:01Z")
    _insert_queued_send(client, "shutdown-b", "shutdown-conv-b", "acct2", "2026-11-29T00:00:02Z")
    _insert_queued_send(client, "shutdown-c", "shutdown-conv-c", "acct4", "2026-11-29T00:00:03Z")
    entered = threading.Barrier(2)
    release = threading.Event()

    def first_run(row):
        entered.wait(timeout=4)
        assert release.wait(4)
        return {"conversation_id": row["conversation_id"], "account": "acct1", "receipt_durable": True}

    client._run_operation = first_run
    client._schedule_queued_jobs()
    # Both active sends are executing, while the third remains durable/queued.
    with client._connect() as conn:
        deadline = time.time() + 3
        while time.time() < deadline:
            running = conn.execute("SELECT count(*) FROM chatgpt_jobs WHERE status='running'").fetchone()[0]
            if running == 2:
                break
            time.sleep(0.01)
        assert running == 2

    stopper = threading.Thread(target=client.stop)
    stopper.start()
    deadline = time.time() + 2
    while time.time() < deadline and not client._closed:
        time.sleep(0.01)
    assert client._closed is True
    release.set()
    stopper.join(timeout=5)
    assert not stopper.is_alive()
    with client._connect() as conn:
        states = dict(conn.execute("SELECT job_id,status FROM chatgpt_jobs"))
    assert states == {"shutdown-a": "succeeded", "shutdown-b": "succeeded", "shutdown-c": "queued"}

    def recovered_run(_client, row):
        return {"conversation_id": row["conversation_id"], "account": "acct4", "receipt_durable": True}

    with patch.object(ChatGPTDirectClient, "_run_operation", recovered_run):
        restarted = ChatGPTDirectClient(
            client.database_path,
            repository_root=client.repository_root,
            accounts_dir=client.accounts_dir,
            runtime_dir=client.runtime_dir,
            max_workers=8,
            max_inflight=2,
            max_queue_size=12,
        )
        try:
            deadline = time.time() + 4
            while time.time() < deadline:
                result = restarted.get_job(
                    principal_id="p1", tenant_id="t1", job_id="shutdown-c"
                )
                if result["status"] == "succeeded":
                    break
                time.sleep(0.02)
            assert result["status"] == "succeeded", result
        finally:
            restarted.stop()


def test_four_distinct_account_sends_execute_concurrently_without_live_network(tmp_path):
    client = make_client(tmp_path, max_workers=30, max_inflight=4, max_queue_size=32)
    accounts = ("acct1", "acct2", "acct4", "acct5")
    job_ids = tuple("parallel-" + account for account in accounts)
    for index, (account, job_id) in enumerate(zip(accounts, job_ids), 1):
        _insert_queued_send(
            client, job_id, "parallel-conv-" + account, account,
            f"2026-11-29T00:00:0{index}Z",
        )
    barrier = threading.Barrier(4)
    started = set()
    started_lock = threading.Lock()

    def fake_run(row):
        with started_lock:
            started.add(row["job_id"])
        barrier.wait(timeout=4)
        return {
            "conversation_id": row["conversation_id"],
            "account": row["conversation_id"].replace("parallel-conv-", ""),
            "receipt_durable": True,
        }

    client._run_operation = fake_run
    client._schedule_queued_jobs()
    deadline = time.time() + 6
    while time.time() < deadline:
        with client._connect() as conn:
            states = {
                row["job_id"]: row["status"]
                for row in conn.execute(
                    "SELECT job_id,status FROM chatgpt_jobs WHERE job_id IN (?,?,?,?)",
                    job_ids,
                )
            }
        if len(states) == 4 and all(state == "succeeded" for state in states.values()):
            break
        time.sleep(0.02)
    assert started == set(job_ids)
    assert states == {job_id: "succeeded" for job_id in job_ids}
    assert client._executor._max_workers == 30
    assert client._collector_executor._max_workers == 4
    assert client.max_inflight == 4


def test_direct_send_queue_rejects_non_integer_capacity_and_worker_values(tmp_path):
    for kwargs in (
        {"max_queue_size": 1.5},
        {"max_queue_size": True},
        {"max_workers": 1.0},
        {"max_workers": True},
        {"max_inflight": 1.5},
        {"max_inflight": True},
        {"max_inflight": 5},
    ):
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
        # The scheduler deduplicates wake-ups for the same durable Job.
        assert executor.submissions == [(client._dispatch_job, (job_id,))]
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
    assert function == client._dispatch_job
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
    assert executor.submissions == [(client._dispatch_job, (job_id,))]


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


def test_adapter_pins_cli_auth_root_to_runtime_despite_legacy_env(tmp_path, monkeypatch):
    client = make_client(tmp_path)
    legacy = tmp_path / "legacy-auth"
    legacy.mkdir()
    monkeypatch.setenv("CHATGPT_AUTH_DIR", str(legacy))
    cli = client._load_cli()
    assert cli._auth_base() == str(client.runtime_dir)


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
    completed = {"last": {"conv_id": "new-conversation", "account": "acct2"}}
    def fake_create(*args, **kwargs):
        assert client._cli.ROTATION_PRIMARY == ("acct1", "acct2")
        assert kwargs["account"] == "acct2"
        return 0

    with patch.object(client._cli, "load_rotation", side_effect=[{"operator_disabled": []}, previous, completed]), patch.object(
        client._cli, "create_chat_rotating", side_effect=fake_create
    ) as create, patch.object(client, "_store_owner"):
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
    kwargs = create.call_args.kwargs
    assert kwargs["account"] == "acct2"
    assert kwargs["work_item_context"]["job_id"] == "job-1"
    assert client._cli.ROTATION_PRIMARY is None


def test_auto_create_all_429_returns_known_rate_limit_failure(tmp_path):
    client = make_client(tmp_path)
    previous = {"last": {"conv_id": "old"}}
    cooled = {
        "last": {"conv_id": "old"},
        "unavailable": {
            "acct1": {"reason": "HTTP 429"},
            "acct2": {"reason": "HTTP 429"},
        },
    }
    with patch.object(client._cli, "load_rotation", side_effect=[{"operator_disabled": []}, previous, cooled]), patch.object(
        client._cli, "create_chat_rotating", return_value=1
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
            assert "all active accounts" in str(exc)
        else:
            raise AssertionError("all-account 429 was incorrectly reported as an unknown outcome")
    assert create.call_args.kwargs["account"] is None
    assert create.call_args.kwargs["work_item_context"]["job_id"] == "job-auto-429"


def test_explicit_create_429_returns_known_rate_limit_failure_after_cooldown(tmp_path):
    client = make_client(tmp_path)
    previous = {"last": {"conv_id": "old"}}
    cooled = {
        "last": {"conv_id": "old", "account": "acct2"},
        "unavailable": {"acct2": {"reason": "HTTP 429"}},
    }
    with patch.object(client._cli, "load_rotation", side_effect=[{"operator_disabled": []}, previous, cooled]), patch.object(
        client._cli, "create_chat_rotating", return_value=1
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


def test_explicit_create_requirements_503_is_dependency_unavailable_not_unknown(tmp_path):
    client = make_client(tmp_path)
    previous = {"last": {"conv_id": "old"}}
    failed_preflight = {
        "last": {"conv_id": "old"},
        "unavailable": {
            "acct2": {
                "reason": "HTTP 503 requirements unavailable before conversation POST",
                "ttl": 60,
            }
        },
    }
    with patch.object(
        client._cli,
        "load_rotation",
        side_effect=[{"operator_disabled": []}, previous, failed_preflight],
    ), patch.object(client._cli, "create_chat_rotating", return_value=1):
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
            cooldown = client._cli.load_rotation()["unavailable"]["acct1"]
            assert cooldown["reason"] == "HTTP 429 限速冷却"
            assert cooldown["ttl"] == client._cli.COOLDOWN_429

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
        assert result["error"]["retryable"] is True
        assert api.requirements_calls == 1
        assert api.send_calls == 0
        cooldown = client._cli.load_rotation()["unavailable"]["acct1"]
        assert cooldown["reason"] == "HTTP 429 限速冷却"
        assert cooldown["ttl"] == client._cli.COOLDOWN_429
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
        assert result["error"]["retryable"] is True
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
        ), patch.object(client._cli, "mutate_rotation", side_effect=OSError("disk unavailable")):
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
