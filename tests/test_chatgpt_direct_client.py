import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from unittest.mock import patch

from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient, SessionOpsError


def make_client(tmp_path):
    accounts = tmp_path / "accounts"
    for account in ("acct1", "acct2", "acct4"):
        root = accounts / account
        root.mkdir(parents=True)
        (root / "cookies.json").write_text("{}", encoding="utf-8")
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


def test_active_accounts_excludes_disabled_accounts(tmp_path):
    client = make_client(tmp_path)
    assert client._active_accounts() == ("acct1", "acct2")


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


def test_default_send_queue_is_one_active_plus_eight_waiting(tmp_path):
    client = make_client(tmp_path)
    assert client.max_workers == 1
    assert client._executor._max_workers == 1
    # Capacity includes the active job, leaving eight durable waiting slots.
    assert client.max_queue_size == 9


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


def test_create_requirements_failure_is_retryable_and_not_outcome_unknown(tmp_path):
    client = make_client(tmp_path)

    class DeferredExecutor:
        def submit(self, function, *args):
            return None

    client._executor.shutdown(wait=True)
    client._executor = DeferredExecutor()

    class FakeApi:
        account = "acct1"
        last_send_certainty = "NOT_SUBMITTED"
        last_send_stage = "requirements"

    api = FakeApi()
    client._cli = type("FakeCli", (), {
        "ChatGPTAPI": staticmethod(lambda account: api),
        "send_prompt": staticmethod(lambda *args, **kwargs: (0, None, None)),
    })()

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

    class FakeApi:
        account = "acct1"
        last_send_certainty = "NOT_SUBMITTED"
        last_send_stage = "requirements"

    api = FakeApi()

    def fail_before_post(*args, **kwargs):
        raise RuntimeError("requirements token unavailable")

    client._cli = type("FakeCli", (), {
        "ChatGPTAPI": staticmethod(lambda account: api),
        "send_prompt": staticmethod(fail_before_post),
    })()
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

    class FakeApi:
        account = "acct1"
        last_send_certainty = "UNKNOWN"
        last_send_stage = "conversation_post"

    api = FakeApi()
    client._cli = type("FakeCli", (), {
        "ChatGPTAPI": staticmethod(lambda account: api),
        "send_prompt": staticmethod(lambda *args, **kwargs: (0, None, None)),
    })()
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


def test_two_client_instances_can_only_claim_one_queued_job(tmp_path):
    client1 = make_client(tmp_path)
    client2 = ChatGPTDirectClient(
        tmp_path / "mcp.sqlite3",
        repository_root=Path(__file__).resolve().parents[1],
        accounts_dir=tmp_path / "accounts",
        runtime_dir=tmp_path / "runtime",
    )

    class DeferredExecutor:
        def submit(self, function, *args):
            return None

    client1._executor.shutdown(wait=True)
    client2._executor.shutdown(wait=True)
    client1._executor = DeferredExecutor()
    client2._executor = DeferredExecutor()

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
        def live_tail(self, conversation_id, tries=2):
            return "tail", "mapping"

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


def _run_auto_create_terminal_result(tmp_path, exit_code, terminal_cause, outcomes=None):
    client = make_client(tmp_path)

    class DeferredExecutor:
        def submit(self, function, *args):
            return None

    client._executor.shutdown(wait=True)
    client._executor = DeferredExecutor()

    class FakeCli:
        ROTATION_PRIMARY = ()

        @staticmethod
        def load_rotation():
            return {"last": None}

        @staticmethod
        def create_chat_rotating(prompt_path, result_out=None):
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

    class FakeApi:
        account = "acct1"
        last_send_certainty = "NOT_SUBMITTED"
        last_send_stage = "requirements"
        last_status = 429

    api = FakeApi()
    client._cli = type("FakeCli", (), {
        "ChatGPTAPI": staticmethod(lambda account: api),
        "send_prompt": staticmethod(lambda *args, **kwargs: (429, None, None)),
    })()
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

        client._executor = DeferredExecutor()

        class FakeApi:
            account = "acct1"
            last_send_certainty = None
            last_status = 401

        api = FakeApi()
        client._cli = type("FakeCli", (), {
            "ChatGPTAPI": staticmethod(lambda account: api),
            "send_prompt": staticmethod(lambda *args, **kwargs: (401, None, None)),
        })()
        arguments = {"account": "acct1"}
        if operation == "session.send":
            client._store_owner("conv-1", "t1", "p1", "acct1")
            arguments.update({"conversation_id": "conv-1", "prompt": "test"})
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


def test_auto_create_success_with_truncated_reply_still_registers_owner(tmp_path):
    client = make_client(tmp_path)
    conversation_id = "12345678-1234-4234-8234-123456789abc"

    class DeferredExecutor:
        def submit(self, function, *args):
            return None

    client._executor.shutdown(wait=True)
    client._executor = DeferredExecutor()

    class FakeCli:
        ROTATION_PRIMARY = ("acct1",)

        @staticmethod
        def load_rotation():
            return {"last": None}

        @staticmethod
        def create_chat_rotating(prompt_path, result_out=None):
            result_out.update({
                "terminal_cause": "SUCCESS",
                "conversation_id": conversation_id,
                "account": "acct1",
                "send_truncated": True,
                "outcomes": {"acct1": 200},
            })
            return 3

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


def test_direct_clients_share_process_wide_cli_state_lock(tmp_path):
    first = make_client(tmp_path / "first")
    second = make_client(tmp_path / "second")
    try:
        assert first._rotation_lock is second._rotation_lock
    finally:
        first._executor.shutdown(wait=True)
        second._executor.shutdown(wait=True)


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

        client._executor = DeferredExecutor()

        class FakeApi:
            account = "acct1"
            last_send_certainty = "NOT_SUBMITTED"
            last_send_stage = "conversation_post"
            last_status = status

        api = FakeApi()
        class FakeCli:
            ROTATION_PRIMARY = ("acct1",)
            ChatGPTAPI = staticmethod(lambda account: api)
            send_prompt = staticmethod(lambda *args, **kwargs: (status, None, None))
            record_conv = staticmethod(lambda *args, **kwargs: None)

        client._cli = FakeCli()
        arguments = {"account": "acct1"}
        if operation == "session.send":
            client._store_owner("conv-1", "t1", "p1", "acct1")
            arguments.update({"conversation_id": "conv-1", "prompt": "test"})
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

    class LegacyApi:
        account = "acct1"
        last_status = 0
        # Deliberately no last_send_certainty attribute: this models an older
        # adapter whose POST may have been written before the transport error.

    api = LegacyApi()

    class FakeCli:
        ROTATION_PRIMARY = ()

        @staticmethod
        def ChatGPTAPI(account):
            return api

        @staticmethod
        def send_prompt(*args, **kwargs):
            raise RuntimeError("connection dropped after conversation POST began")

    client._cli = FakeCli()
    queued = client.enqueue(
        principal_id="p1", tenant_id="t1", operation="session.create",
        arguments={"account": "acct1", "prompt": "test"},
        idempotency_key="legacy-status-zero-after-post",
    )
    client._execute_job(queued["job_id"])
    job = client.get_job(
        principal_id="p1", tenant_id="t1", job_id=queued["job_id"]
    )

    assert job["status"] == "failed"
    assert job["outcome_unknown"] is True
    assert job["error"] == {"code": "OUTCOME_UNKNOWN", "retryable": False}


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

    class FakeCli:
        ROTATION_PRIMARY = ("acct1",)

        @staticmethod
        def ChatGPTAPI(account):
            return api

        @staticmethod
        def send_prompt(*args, **kwargs):
            return 403, None, None

    client._cli = FakeCli()
    arguments = {"account": "acct1"}
    if operation == "session.send":
        client._store_owner("conv-403", "t1", "p1", "acct1")
        arguments.update({"conversation_id": "conv-403", "prompt": "test"})

    queued = client.enqueue(
        principal_id="p1", tenant_id="t1", operation=operation,
        arguments=arguments, idempotency_key=f"requirements-403-{operation}",
    )
    with patch.dict(os.environ, {}, clear=False):
        client._execute_job(queued["job_id"])

    job = client.get_job(
        principal_id="p1", tenant_id="t1", job_id=queued["job_id"]
    )
    assert job["status"] == "failed"
    assert job["error"]["code"] == "PERMISSION_DENIED"
    assert job["outcome_unknown"] is False
    assert job["error"]["retryable"] is False


def test_pinned_session_create_requirements_http_403_is_permission_denied(tmp_path):
    _assert_requirements_403_is_permission_denied(tmp_path, "session.create")


def test_pinned_session_send_requirements_http_403_is_permission_denied(tmp_path):
    _assert_requirements_403_is_permission_denied(tmp_path, "session.send")
