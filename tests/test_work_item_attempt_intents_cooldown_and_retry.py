from __future__ import annotations

import json
import hashlib
from contextlib import contextmanager
import os
import sqlite3
import stat
import threading
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.session_ops.authority import (
    AuthorityError,
    InvalidTransition,
    Principal,
    SecureWorkItemStore,
)
from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient, SessionOpsError
from src.session_ops.mcp_auth import AuthContext
from src.session_ops.mcp_server import MCPToolService

from tests.work_item_attempt_intents_helpers import (
    _QUEUE_SCHEMA_COLUMNS,
    _attempt_authority,
    _call_in_flight,
    _make_authority_queue_schema,
    _record_attempt_landing,
    db_connection,
    make_durable_evidence,
    make_restarted_accepted_submit,
    make_runtime,
    prepare_durable_evidence,
    prepare_post_started_evidence,
    submit,
    unlink_current_link,
)


def test_existing_receipt_trigger_is_migrated_to_forbid_post_started_downgrade(tmp_path):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    intent = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    row = client._claim_job(intent["job_id"])
    assert row is not None
    client.mark_work_item_submit_post_started(intent["job_id"], intent["attempt_id"], str(uuid.uuid4()))
    db_path = client.database_path
    accounts_dir = client.accounts_dir
    runtime_dir = client.runtime_dir
    with db_connection(client._connect()) as conn:
        conn.execute("DROP TRIGGER trg_work_item_submit_receipt_state_transition")
        conn.execute(
            "CREATE TRIGGER trg_work_item_submit_receipt_state_transition "
            "BEFORE UPDATE OF state ON chatgpt_work_item_submit_receipts "
            "WHEN OLD.state='POST_STARTED' AND NEW.state='NOT_SUBMITTED' "
            "BEGIN SELECT RAISE(ABORT, 'legacy downgrade allowed'); END"
        )
    client.stop()

    restarted = ChatGPTDirectClient(
        db_path, repository_root=Path(__file__).resolve().parents[1],
        accounts_dir=accounts_dir, runtime_dir=runtime_dir,
    )
    try:
        with db_connection(restarted._connect()) as conn:
            with pytest.raises(sqlite3.IntegrityError, match="invalid WorkItem submit receipt state transition"):
                conn.execute(
                    "UPDATE chatgpt_work_item_submit_receipts SET state='NOT_SUBMITTED' WHERE job_id=?",
                    (intent["job_id"],),
                )
    finally:
        restarted.stop()

def test_worker_dispatches_private_work_item_attempt_without_public_mcp_registration(
    tmp_path, monkeypatch,
):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    intent = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    called = []

    def fail_before_post(row):
        called.append(row["_work_item_attempt"]["attempt_id"])
        raise SessionOpsError("NOT_SUBMITTED", "test preflight rejection")

    monkeypatch.setattr(client, "_run_work_item_submit", fail_before_post)
    client._execute_job(intent["job_id"])

    with db_connection(client._connect()) as conn:
        job = conn.execute(
            "SELECT status,error_json,outcome_unknown FROM chatgpt_jobs WHERE job_id=?",
            (intent["job_id"],),
        ).fetchone()
        receipt = conn.execute(
            "SELECT state FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
            (intent["job_id"],),
        ).fetchone()
    assert called == [intent["attempt_id"]]
    assert job["status"] == "failed"
    assert json.loads(job["error_json"])["code"] == "NOT_SUBMITTED"
    assert job["outcome_unknown"] == 0
    assert receipt["state"] == "NOT_SUBMITTED"
    with pytest.raises(SessionOpsError) as exc:
        client._run_operation({"operation": "work_item.submit.v1"})
    assert exc.value.code == "WORK_ITEM_SUBMIT_DISABLED"
    client.stop()

def test_failure_cannot_downgrade_post_started_even_if_caller_claims_known_failure(tmp_path):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    try:
        intent = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
        row = client._claim_job(intent["job_id"])
        assert row is not None
        client.mark_work_item_submit_post_started(intent["job_id"], intent["attempt_id"], str(uuid.uuid4()))
        client._record_job_failure(intent["job_id"], "RESOURCE_EXHAUSTED", unknown=False)
        with db_connection(client._connect()) as conn:
            job = conn.execute(
                "SELECT outcome_unknown,error_json FROM chatgpt_jobs WHERE job_id=?",
                (intent["job_id"],),
            ).fetchone()
            receipt = conn.execute(
                "SELECT state FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
                (intent["job_id"],),
            ).fetchone()
        assert job["outcome_unknown"] == 1
        assert json.loads(job["error_json"])["code"] == "OUTCOME_UNKNOWN"
        assert receipt["state"] == "OUTCOME_UNKNOWN"
    finally:
        client.stop()

def test_prepared_receipt_overrides_caller_unknown_hint(tmp_path):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    try:
        intent = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
        assert client._claim_job(intent["job_id"]) is not None
        client._record_job_failure(intent["job_id"], "OUTCOME_UNKNOWN", unknown=True)
        with db_connection(client._connect()) as conn:
            job = conn.execute(
                "SELECT outcome_unknown,error_json FROM chatgpt_jobs WHERE job_id=?",
                (intent["job_id"],),
            ).fetchone()
            receipt = conn.execute(
                "SELECT state FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
                (intent["job_id"],),
            ).fetchone()
        assert job["outcome_unknown"] == 0
        assert json.loads(job["error_json"])["code"] == "NOT_SUBMITTED"
        assert receipt["state"] == "NOT_SUBMITTED"
    finally:
        client.stop()

def test_post_started_failure_is_persisted_as_unknown_without_requeue(tmp_path):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    intent = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    assert client._claim_job(intent["job_id"]) is not None
    client.mark_work_item_submit_post_started(intent["job_id"], intent["attempt_id"], str(uuid.uuid4()))

    client._record_job_failure(intent["job_id"], "OUTCOME_UNKNOWN", unknown=True)

    with db_connection(client._connect()) as conn:
        job = conn.execute("SELECT status,outcome_unknown FROM chatgpt_jobs WHERE job_id=?", (intent["job_id"],)).fetchone()
        receipt = conn.execute("SELECT state FROM chatgpt_work_item_submit_receipts WHERE job_id=?", (intent["job_id"],)).fetchone()
    assert job["status"] == "failed" and job["outcome_unknown"] == 1
    assert receipt["state"] == "OUTCOME_UNKNOWN"
    client.stop()

def test_ambiguous_cli_post_is_not_retried_after_restart(tmp_path, monkeypatch):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    intent = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    row = client._claim_job(intent["job_id"])
    assert row is not None
    calls = []

    class FakeSession:
        def close(self):
            pass

    api = type("FakeAPI", (), {"session": FakeSession()})()
    monkeypatch.setattr(client._cli, "ChatGPTAPI", lambda account: api)

    class AmbiguousPost(Exception):
        code = "OUTCOME_UNKNOWN"

    def fake_execute(*_args, before_post=None, **_kwargs):
        calls.append("POST")
        before_post(str(uuid.uuid4()))
        raise AmbiguousPost("connection dropped after POST may have reached ChatGPT")

    monkeypatch.setattr(client._cli, "execute_work_item_submit", fake_execute)
    with pytest.raises(SessionOpsError) as exc:
        client._run_work_item_submit(row)
    assert exc.value.code == "OUTCOME_UNKNOWN"
    client._record_job_failure(intent["job_id"], "OUTCOME_UNKNOWN", unknown=True)
    client.stop()

    restarted = ChatGPTDirectClient(
        tmp_path / "work-items.sqlite3",
        repository_root=Path(__file__).resolve().parents[1],
        accounts_dir=tmp_path / "accounts",
        runtime_dir=tmp_path / "runtime",
    )
    monkeypatch.setattr(
        restarted._cli,
        "execute_work_item_submit",
        lambda *_args, **_kwargs: calls.append("POST_REPLAY"),
    )
    restarted._executor.shutdown(wait=True)
    with db_connection(restarted._connect()) as conn:
        job = conn.execute(
            "SELECT status,outcome_unknown FROM chatgpt_jobs WHERE job_id=?",
            (intent["job_id"],),
        ).fetchone()
        receipt = conn.execute(
            "SELECT state FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
            (intent["job_id"],),
        ).fetchone()
    assert calls == ["POST"]
    assert job["status"] == "failed" and job["outcome_unknown"] == 1
    assert receipt["state"] == "OUTCOME_UNKNOWN"
    restarted.stop()

def test_failure_after_durable_evidence_becomes_finalize_only_pending(tmp_path):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    result, _api, _evidence = prepare_durable_evidence(client, principal, work_item, conversation_id)

    client._record_job_failure(result["job_id"], "OUTCOME_UNKNOWN", unknown=True)
    with db_connection(client._connect()) as conn:
        job = conn.execute("SELECT status,error_json,outcome_unknown FROM chatgpt_jobs WHERE job_id=?", (result["job_id"],)).fetchone()
        receipt = conn.execute("SELECT state FROM chatgpt_work_item_submit_receipts WHERE job_id=?", (result["job_id"],)).fetchone()
    assert job["status"] == "failed" and job["outcome_unknown"] == 0
    assert json.loads(job["error_json"])["code"] == "FINALIZATION_PENDING"
    assert json.loads(job["error_json"])["retryable"] is True
    assert receipt["state"] == "EVIDENCE_DURABLE"
    finalized = client._finalize_work_item_job(result["job_id"])
    assert finalized and finalized["attempt_id"] == result["attempt_id"]
    client.stop()

@pytest.mark.parametrize("receipt_state", ["POST_STARTED", "OUTCOME_UNKNOWN"])
def test_uncertain_work_item_submit_states_are_never_retryable(tmp_path, receipt_state):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    try:
        intent = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
        assert client._claim_job(intent["job_id"]) is not None
        client.mark_work_item_submit_post_started(intent["job_id"], intent["attempt_id"], str(uuid.uuid4()))
        if receipt_state == "OUTCOME_UNKNOWN":
            client._record_job_failure(
                intent["job_id"], "OUTCOME_UNKNOWN", unknown=True, retryable=True
            )
        else:
            client._record_job_failure(
                intent["job_id"], "LOCAL_FAILURE", unknown=False, retryable=True
            )
        with db_connection(client._connect()) as conn:
            job = conn.execute(
                "SELECT status,error_json,outcome_unknown FROM chatgpt_jobs WHERE job_id=?",
                (intent["job_id"],),
            ).fetchone()
            receipt = conn.execute(
                "SELECT state FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
                (intent["job_id"],),
            ).fetchone()
        assert job["status"] == "failed"
        assert job["outcome_unknown"] == 1
        assert json.loads(job["error_json"])["retryable"] is False
        assert receipt["state"] == "OUTCOME_UNKNOWN"
    finally:
        client.stop()

def test_durable_evidence_finalization_retry_is_local_only_and_retryable(tmp_path, monkeypatch):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    idempotency_key = str(uuid.uuid4())
    intent = submit(client, principal, work_item, conversation_id, idempotency_key)
    row = client._claim_job(intent["job_id"])
    api, evidence = make_durable_evidence(client, intent, work_item, conversation_id)
    calls = []

    class FakeSession:
        def close(self):
            pass

    api.session = FakeSession()
    monkeypatch.setattr(client._cli, "ChatGPTAPI", lambda account: api)

    def fake_execute(*_args, before_post=None, on_submitted=None, **_kwargs):
        calls.append("POST")
        assert callable(before_post)
        user_message_id = evidence["user_message_id"]
        before_post(user_message_id)
        assert callable(on_submitted)
        on_submitted(user_message_id, 200, {})
        return evidence

    monkeypatch.setattr(client._cli, "execute_work_item_submit", fake_execute)
    original_finalize = SecureWorkItemStore.finalize_work_item_submit
    finalization_calls = []

    def fail_first_finalization(store, principal_arg, job_id, attempt_id):
        finalization_calls.append(job_id)
        if len(finalization_calls) == 1:
            raise RuntimeError("simulated transient local finalization failure")
        return original_finalize(store, principal_arg, job_id, attempt_id)

    monkeypatch.setattr(
        SecureWorkItemStore,
        "finalize_work_item_submit",
        fail_first_finalization,
    )

    try:
        with pytest.raises(SessionOpsError) as exc:
            client._run_work_item_submit(row)
        assert exc.value.code == "FINALIZATION_PENDING"
        assert exc.value.retryable is True

        with db_connection(client._connect()) as conn:
            job = conn.execute(
                "SELECT status,error_json,outcome_unknown FROM chatgpt_jobs WHERE job_id=?",
                (intent["job_id"],),
            ).fetchone()
            receipt = conn.execute(
                "SELECT state FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
                (intent["job_id"],),
            ).fetchone()
        assert job["status"] == "failed"
        assert job["outcome_unknown"] == 0
        assert json.loads(job["error_json"])["code"] == "FINALIZATION_PENDING"
        assert json.loads(job["error_json"])["retryable"] is True
        assert receipt["state"] == "EVIDENCE_DURABLE"

        # Concurrent same-key replays may enqueue more than one local
        # finalizer, but none may route back through the conversation POST.
        scheduled = []
        monkeypatch.setattr(
            client._executor,
            "submit",
            lambda fn, *args, **kwargs: scheduled.append((fn, args)),
        )
        replay_results = []
        replay_errors = []
        replay_barrier = threading.Barrier(3)

        def replay_same_key():
            try:
                replay_barrier.wait()
                replay_results.append(client.prepare_work_item_submit_intent(
                    tenant_id=principal.tenant_id,
                    principal_id=principal.principal_id,
                    work_item_id=work_item.work_item_id,
                    conversation_id=conversation_id,
                    prompt="hello",
                    idempotency_key=idempotency_key,
                    dispatch=True,
                ))
            except Exception as replay_error:
                replay_errors.append(replay_error)

        replay_threads = [threading.Thread(target=replay_same_key) for _ in range(2)]
        for thread in replay_threads:
            thread.start()
        replay_barrier.wait()
        for thread in replay_threads:
            thread.join(timeout=5)
        assert all(not thread.is_alive() for thread in replay_threads)
        assert replay_errors == []
        assert len(replay_results) == 2
        assert all(result["attempt_id"] == intent["attempt_id"] for result in replay_results)
        assert all(result["job_id"] == intent["job_id"] for result in replay_results)
        assert all(result["scheduled"] is True for result in replay_results)
        assert len(scheduled) == 2
        assert all(fn == client._finalize_work_item_job for fn, _args in scheduled)
        assert all(args == (intent["job_id"],) for _fn, args in scheduled)

        # Execute both local finalizers concurrently to prove the authority
        # transaction is idempotent and the POST count remains exactly one.
        finalize_barrier = threading.Barrier(3)
        finalize_results = []
        finalize_errors = []

        def run_finalizer(fn, args):
            try:
                finalize_barrier.wait()
                finalize_results.append(fn(*args))
            except Exception as finalize_error:
                finalize_errors.append(finalize_error)

        finalize_threads = [
            threading.Thread(target=run_finalizer, args=task) for task in scheduled
        ]
        for thread in finalize_threads:
            thread.start()
        finalize_barrier.wait()
        for thread in finalize_threads:
            thread.join(timeout=5)
        assert all(not thread.is_alive() for thread in finalize_threads)
        assert finalize_errors == []

        with db_connection(client._connect()) as conn:
            job = conn.execute(
                "SELECT status,error_json,outcome_unknown FROM chatgpt_jobs WHERE job_id=?",
                (intent["job_id"],),
            ).fetchone()
            receipt = conn.execute(
                "SELECT state FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
                (intent["job_id"],),
            ).fetchone()
        assert job["status"] == "succeeded"
        assert job["outcome_unknown"] == 0
        assert receipt["state"] == "FINALIZED"
        assert calls == ["POST"]
        assert finalization_calls.count(intent["job_id"]) == 3
    finally:
        client.stop()

def test_cli_returned_submitted_evidence_persistence_failure_is_unknown(tmp_path, monkeypatch):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    intent = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    row = client._claim_job(intent["job_id"])
    api, evidence = make_durable_evidence(client, intent, work_item, conversation_id)

    class FakeSession:
        def close(self):
            pass

    api.session = FakeSession()
    monkeypatch.setattr(client._cli, "ChatGPTAPI", lambda account: api)
    def fake_execute(*args, before_post=None, on_submitted=None, **kwargs):
        assert callable(before_post)
        user_message_id = evidence["user_message_id"]
        before_post(user_message_id)
        if on_submitted is not None:
            on_submitted(user_message_id, 200, {})
        return evidence
    monkeypatch.setattr(client._cli, "execute_work_item_submit", fake_execute)
    monkeypatch.setattr(
        client, "persist_work_item_submit_evidence",
        lambda *a, **kw: (_ for _ in ()).throw(SessionOpsError("CONFLICT", "simulated local persistence failure")),
    )

    with pytest.raises(SessionOpsError) as exc:
        client._run_work_item_submit(row)
    assert exc.value.code == "OUTCOME_UNKNOWN"
    client._record_job_failure(intent["job_id"], exc.value.code, unknown=True)
    with db_connection(client._connect()) as conn:
        job = conn.execute("SELECT status,outcome_unknown FROM chatgpt_jobs WHERE job_id=?", (intent["job_id"],)).fetchone()
        receipt = conn.execute("SELECT state FROM chatgpt_work_item_submit_receipts WHERE job_id=?", (intent["job_id"],)).fetchone()
    assert job["status"] == "failed" and job["outcome_unknown"] == 1
    assert receipt["state"] == "OUTCOME_UNKNOWN"
    client.stop()

def test_mark_work_item_submit_submitted_checkpoint_is_persisted_and_immutable(tmp_path):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    intent = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    assert client._claim_job(intent["job_id"]) is not None
    user_message_id = str(uuid.uuid4())
    client.mark_work_item_submit_post_started(
        intent["job_id"], intent["attempt_id"], user_message_id
    )
    checkpoint = client.mark_work_item_submit_submitted(
        intent["job_id"], intent["attempt_id"], user_message_id, 200
    )
    assert checkpoint["state"] == "SUBMITTED"
    with db_connection(client._connect()) as conn:
        receipt = conn.execute(
            "SELECT state,user_message_id,submitted_at,http_status "
            "FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
            (intent["job_id"],),
        ).fetchone()
        reconciliation = conn.execute(
            "SELECT account_id,user_message_id,submitted_at,http_status,state,next_probe_at "
            "FROM chatgpt_job_reconciliations WHERE job_id=?",
            (intent["job_id"],),
        ).fetchone()
        job = conn.execute("SELECT phase,status FROM chatgpt_jobs WHERE job_id=?", (intent["job_id"],)).fetchone()
        assert receipt["state"] == "POST_STARTED"
        assert receipt["user_message_id"] == user_message_id
        assert receipt["submitted_at"]
        assert receipt["http_status"] == 200
        assert reconciliation["account_id"] == "acct1"
        assert reconciliation["user_message_id"] == user_message_id
        assert reconciliation["submitted_at"] == receipt["submitted_at"]
        assert reconciliation["http_status"] == 200
        assert reconciliation["state"] == "pending"
        assert reconciliation["next_probe_at"] == receipt["submitted_at"]
        assert job["phase"] == "RECONCILE_PENDING"
        assert job["status"] == "running"
        with pytest.raises(sqlite3.IntegrityError, match="acceptance checkpoint is immutable"):
            conn.execute(
                "UPDATE chatgpt_work_item_submit_receipts SET user_message_id=? WHERE job_id=?",
                (str(uuid.uuid4()), intent["job_id"]),
            )
    client.stop()

def test_pinned_account_is_revalidated_before_post_checkpoint(tmp_path, monkeypatch):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    intent = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    assert client._claim_job(intent["job_id"]) is not None

    def disabled(_account):
        raise SessionOpsError("RESOURCE_EXHAUSTED", "account disabled after admission")

    monkeypatch.setattr(client, "_validate_create_account", disabled)
    with pytest.raises(SessionOpsError) as exc:
        client.mark_work_item_submit_post_started(intent["job_id"], intent["attempt_id"], str(uuid.uuid4()))
    assert exc.value.code == "NOT_SUBMITTED"
    with db_connection(client._connect()) as conn:
        receipt = conn.execute("SELECT state FROM chatgpt_work_item_submit_receipts WHERE job_id=?", (intent["job_id"],)).fetchone()
    assert receipt["state"] == "PREPARED"
    client.stop()

def test_account_health_writer_cannot_interleave_post_checkpoint_transaction(tmp_path, monkeypatch):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    intent = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    assert client._claim_job(intent["job_id"]) is not None
    original_validate = client._validate_create_account
    observed = {}
    rotation_writer_started = threading.Event()
    rotation_writer_done = threading.Event()
    rotation_writer_thread = []

    def disable_rotation_account():
        rotation_writer_started.set()

        def disable(state):
            state["operator_disabled"] = sorted(
                set(state.get("operator_disabled", [])) | {"acct1"}
            )

        client._cli.mutate_rotation(disable)
        rotation_writer_done.set()

    def validate_while_writer_attempts_disable(account):
        rotation_writer = threading.Thread(target=disable_rotation_account, daemon=True)
        rotation_writer_thread.append(rotation_writer)
        rotation_writer.start()
        assert rotation_writer_started.wait(5)
        assert not rotation_writer_done.wait(0.05)
        competing = sqlite3.connect(client.database_path, timeout=0, isolation_level=None)
        try:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                competing.execute(
                    "UPDATE chatgpt_account_health SET state='disabled' WHERE account=?",
                    (account,),
                )
            observed["writer_blocked"] = True
        finally:
            competing.close()
        return original_validate(account)

    monkeypatch.setattr(client, "_validate_create_account", validate_while_writer_attempts_disable)
    client.mark_work_item_submit_post_started(intent["job_id"], intent["attempt_id"], str(uuid.uuid4()))
    assert rotation_writer_done.wait(5)
    rotation_writer_thread[0].join(timeout=5)
    assert not rotation_writer_thread[0].is_alive()
    with db_connection(client._connect()) as conn:
        receipt = conn.execute("SELECT state FROM chatgpt_work_item_submit_receipts WHERE job_id=?", (intent["job_id"],)).fetchone()
    assert observed["writer_blocked"] is True
    assert receipt["state"] == "POST_STARTED"
    assert "acct1" in client._cli.load_rotation()["operator_disabled"]
    client.stop()
