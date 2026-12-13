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


def test_restart_reconciles_accepted_work_item_without_reposting(tmp_path, monkeypatch):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    intent = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    assert client._claim_job(intent["job_id"]) is not None
    user_message_id = str(uuid.uuid4())
    client.mark_work_item_submit_post_started(
        intent["job_id"], intent["attempt_id"], user_message_id
    )
    client.mark_work_item_submit_submitted(
        intent["job_id"], intent["attempt_id"], user_message_id, 200
    )
    db_path = client.database_path
    accounts_dir = client.accounts_dir
    runtime_dir = client.runtime_dir
    client.stop()

    monkeypatch.setattr(ChatGPTDirectClient, "_recover_queued_jobs", lambda _self: ())
    restarted = ChatGPTDirectClient(
        db_path,
        repository_root=Path(__file__).resolve().parents[1],
        accounts_dir=accounts_dir,
        runtime_dir=runtime_dir,
    )
    try:
        with db_connection(restarted._connect()) as conn:
            job = conn.execute(
                "SELECT status,outcome_unknown FROM chatgpt_jobs WHERE job_id=?",
                (intent["job_id"],),
            ).fetchone()
            receipt = conn.execute(
                "SELECT state,user_message_id,submitted_at,http_status "
                "FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
                (intent["job_id"],),
            ).fetchone()
        assert job["status"] == "queued"
        assert job["outcome_unknown"] == 0
        assert receipt["state"] == "POST_STARTED"
        assert receipt["user_message_id"] == user_message_id
        assert receipt["submitted_at"]
        assert receipt["http_status"] == 200

        row = restarted._claim_job(intent["job_id"])
        assert row is not None
        api, evidence = make_durable_evidence(
            restarted, intent, work_item, conversation_id
        )

        class FakeSession:
            def close(self):
                pass

        api.session = FakeSession()
        api.account = "acct1"
        calls = []

        def reconcile(*args):
            calls.append(("GET_RECONCILE", args[7], args[8]))
            return evidence

        def forbidden_post(*_args, **_kwargs):
            calls.append(("POST",))
            raise AssertionError("accepted Attempt must never issue another POST")

        monkeypatch.setattr(restarted._cli, "ChatGPTAPI", lambda account: api)
        monkeypatch.setattr(restarted._cli, "reconcile_work_item_submit", reconcile, raising=False)
        monkeypatch.setattr(restarted._cli, "execute_work_item_submit", forbidden_post)
        restarted._run_work_item_submit(row)

        assert calls == [("GET_RECONCILE", user_message_id, 200)]
        with db_connection(restarted._connect()) as conn:
            job = conn.execute(
                "SELECT status,outcome_unknown FROM chatgpt_jobs WHERE job_id=?",
                (intent["job_id"],),
            ).fetchone()
            receipt = conn.execute(
                "SELECT state FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
                (intent["job_id"],),
            ).fetchone()
        assert job["status"] == "succeeded"
        assert job["outcome_unknown"] == 0
        assert receipt["state"] == "FINALIZED"
    finally:
        restarted.stop()

def test_collector_error_after_http_acceptance_switches_to_get_reconciliation(tmp_path, monkeypatch):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    intent = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    row = client._claim_job(intent["job_id"])
    assert row is not None

    class FakeSession:
        def close(self):
            pass

    api = type("FakeAPI", (), {
        "session": FakeSession(),
        "base_dir": str(client.runtime_dir / "accounts" / "acct1"),
        "account": "acct1",
    })()
    monkeypatch.setattr(client._cli, "ChatGPTAPI", lambda account: api)
    user_message_id = str(uuid.uuid4())
    calls = []

    def fake_execute(*_args, before_post=None, on_submitted=None, **_kwargs):
        calls.append("EXECUTE_POST")
        before_post(user_message_id)
        on_submitted(user_message_id, 200, {})
        raise client._cli.WorkItemSubmitEvidenceError(
            "OUTCOME_UNKNOWN", "SSE collector ended after accepted response headers", True
        )

    def fake_reconcile(*_args):
        calls.append("GET_RECONCILE")
        _fake_api, evidence = make_durable_evidence(
            client, intent, work_item, conversation_id
        )
        return evidence

    monkeypatch.setattr(client._cli, "execute_work_item_submit", fake_execute)
    monkeypatch.setattr(client._cli, "reconcile_work_item_submit", fake_reconcile, raising=False)
    client._run_work_item_submit(row)

    assert calls == ["EXECUTE_POST", "GET_RECONCILE"]
    with db_connection(client._connect()) as conn:
        job = conn.execute(
            "SELECT status,outcome_unknown FROM chatgpt_jobs WHERE job_id=?",
            (intent["job_id"],),
        ).fetchone()
        receipt = conn.execute(
            "SELECT state,user_message_id,submitted_at,http_status "
            "FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
            (intent["job_id"],),
        ).fetchone()
    assert job["status"] == "succeeded"
    assert job["outcome_unknown"] == 0
    assert receipt["state"] == "FINALIZED"
    assert receipt["user_message_id"] == user_message_id
    assert receipt["submitted_at"]
    assert receipt["http_status"] == 200
    client.stop()

def test_restart_retries_accepted_reconciliation_after_prior_unknown_failure(tmp_path, monkeypatch):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    intent = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    user_message_id = str(uuid.uuid4())

    def fail_after_accepted_post(row):
        client.mark_work_item_submit_post_started(
            intent["job_id"], intent["attempt_id"], user_message_id
        )
        client.mark_work_item_submit_submitted(
            intent["job_id"], intent["attempt_id"], user_message_id, 200
        )
        raise SessionOpsError("OUTCOME_UNKNOWN", "simulated accepted collector failure")

    monkeypatch.setattr(client, "_run_work_item_submit", fail_after_accepted_post)
    client._execute_job(intent["job_id"])
    with db_connection(client._connect()) as conn:
        failed_job = conn.execute(
            "SELECT status,outcome_unknown,prompt_path FROM chatgpt_jobs WHERE job_id=?",
            (intent["job_id"],),
        ).fetchone()
    assert failed_job["status"] == "failed"
    assert failed_job["outcome_unknown"] == 1
    assert failed_job["prompt_path"]
    assert Path(failed_job["prompt_path"]).is_file(), "accepted recovery must retain its exact prompt file"
    db_path = client.database_path
    accounts_dir = client.accounts_dir
    runtime_dir = client.runtime_dir
    client.stop()

    monkeypatch.setattr(ChatGPTDirectClient, "_recover_queued_jobs", lambda _self: ())
    restarted = ChatGPTDirectClient(
        db_path,
        repository_root=Path(__file__).resolve().parents[1],
        accounts_dir=accounts_dir,
        runtime_dir=runtime_dir,
    )
    try:
        with db_connection(restarted._connect()) as conn:
            job = conn.execute(
                "SELECT status,outcome_unknown FROM chatgpt_jobs WHERE job_id=?",
                (intent["job_id"],),
            ).fetchone()
            receipt = conn.execute(
                "SELECT state,user_message_id,submitted_at,http_status "
                "FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
                (intent["job_id"],),
            ).fetchone()
        assert job["status"] == "queued"
        assert job["outcome_unknown"] == 0
        assert receipt["state"] == "OUTCOME_UNKNOWN"
        assert receipt["user_message_id"] == user_message_id
        assert receipt["submitted_at"]
        assert receipt["http_status"] == 200

        row = restarted._claim_job(intent["job_id"])
        assert row is not None
        api, evidence = make_durable_evidence(
            restarted, intent, work_item, conversation_id
        )

        class FakeSession:
            def close(self):
                pass

        api.session = FakeSession()
        api.account = "acct1"
        calls = []

        def reconcile(*args):
            calls.append(("GET_RECONCILE", args[7], args[8]))
            return evidence

        def forbidden_post(*_args, **_kwargs):
            calls.append(("POST",))
            raise AssertionError("accepted Attempt must never issue another POST")

        monkeypatch.setattr(restarted._cli, "ChatGPTAPI", lambda account: api)
        monkeypatch.setattr(restarted._cli, "reconcile_work_item_submit", reconcile, raising=False)
        monkeypatch.setattr(restarted._cli, "execute_work_item_submit", forbidden_post)
        restarted._run_work_item_submit(row)

        assert calls == [("GET_RECONCILE", user_message_id, 200)]
        with db_connection(restarted._connect()) as conn:
            job = conn.execute(
                "SELECT status,outcome_unknown FROM chatgpt_jobs WHERE job_id=?",
                (intent["job_id"],),
            ).fetchone()
            receipt = conn.execute(
                "SELECT state FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
                (intent["job_id"],),
            ).fetchone()
        assert job["status"] == "succeeded"
        assert job["outcome_unknown"] == 0
        assert receipt["state"] == "FINALIZED"
    finally:
        restarted.stop()

def test_same_key_replay_retries_accepted_reconciliation_after_incomplete_get_without_post(
    tmp_path, monkeypatch
):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    idempotency_key = str(uuid.uuid4())
    intent = submit(client, principal, work_item, conversation_id, idempotency_key)
    assert client._claim_job(intent["job_id"]) is not None

    user_message_id = str(uuid.uuid4())
    client.mark_work_item_submit_post_started(
        intent["job_id"], intent["attempt_id"], user_message_id
    )
    client.mark_work_item_submit_submitted(
        intent["job_id"], intent["attempt_id"], user_message_id, 200
    )
    client._record_job_failure(intent["job_id"], "OUTCOME_UNKNOWN", unknown=True)

    scheduled = []
    monkeypatch.setattr(
        client, "_dispatch_queued_work_item_job",
        lambda job_id: scheduled.append(job_id) or True,
    )

    def replay_same_key():
        return client.prepare_work_item_submit_intent(
            tenant_id=principal.tenant_id,
            principal_id=principal.principal_id,
            work_item_id=work_item.work_item_id,
            conversation_id=conversation_id,
            prompt="hello",
            idempotency_key=idempotency_key,
            dispatch=True,
        )

    first_replay = replay_same_key()
    assert first_replay["status"] == "queued"
    assert first_replay["scheduled"] is True
    row = client._claim_job(intent["job_id"])
    assert row is not None

    class FakeSession:
        def close(self):
            pass

    api1 = type("FakeAPI", (), {"session": FakeSession(), "account": "acct1"})()
    calls = []

    def incomplete_get(*_args):
        calls.append("GET")
        raise client._cli.WorkItemSubmitEvidenceError(
            "OUTCOME_UNKNOWN", "GET mapping is incomplete", True
        )

    def forbidden_post(*_args, **_kwargs):
        calls.append("POST")
        raise AssertionError("accepted checkpoint must never issue another POST")

    monkeypatch.setattr(client._cli, "ChatGPTAPI", lambda account: api1)
    monkeypatch.setattr(
        client._cli, "reconcile_work_item_submit", incomplete_get, raising=False
    )
    monkeypatch.setattr(client._cli, "execute_work_item_submit", forbidden_post)
    with pytest.raises(SessionOpsError) as exc:
        client._run_work_item_submit(row)
    assert exc.value.code == "OUTCOME_UNKNOWN"
    client._record_job_failure(intent["job_id"], exc.value.code, unknown=True)

    second_replay = replay_same_key()
    assert second_replay["status"] == "queued"
    assert second_replay["scheduled"] is True
    row = client._claim_job(intent["job_id"])
    assert row is not None

    api2, evidence = make_durable_evidence(
        client, intent, work_item, conversation_id
    )
    api2.account = "acct1"
    api2.session = FakeSession()

    def terminal_get(*_args):
        calls.append("GET")
        return evidence

    monkeypatch.setattr(client._cli, "ChatGPTAPI", lambda account: api2)
    monkeypatch.setattr(
        client._cli, "reconcile_work_item_submit", terminal_get, raising=False
    )
    client._run_work_item_submit(row)

    assert calls == ["GET", "GET"]
    assert scheduled == [intent["job_id"], intent["job_id"]]
    with db_connection(client._connect()) as conn:
        job = conn.execute(
            "SELECT status,outcome_unknown FROM chatgpt_jobs WHERE job_id=?",
            (intent["job_id"],),
        ).fetchone()
        receipt = conn.execute(
            "SELECT state,user_message_id,submitted_at,http_status "
            "FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
            (intent["job_id"],),
        ).fetchone()
    assert job["status"] == "succeeded"
    assert job["outcome_unknown"] == 0
    assert receipt["state"] == "FINALIZED"
    assert receipt["user_message_id"] == user_message_id
    assert receipt["submitted_at"]
    assert receipt["http_status"] == 200
    client.stop()

def test_restart_recovers_evidence_durable_job_by_finalization_only(tmp_path):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    result, _api, _evidence = prepare_durable_evidence(client, principal, work_item, conversation_id)
    client.stop()

    restarted = ChatGPTDirectClient(
        tmp_path / "work-items.sqlite3",
        repository_root=Path(__file__).resolve().parents[1],
        accounts_dir=tmp_path / "accounts",
        runtime_dir=tmp_path / "runtime",
    )
    restarted._executor.shutdown(wait=True)
    with db_connection(restarted._connect()) as conn:
        job = conn.execute(
            "SELECT status,result_json,outcome_unknown FROM chatgpt_jobs WHERE job_id=?",
            (result["job_id"],),
        ).fetchone()
        receipt = conn.execute(
            "SELECT state FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
            (result["job_id"],),
        ).fetchone()
        links = conn.execute(
            "SELECT count(*) FROM session_links WHERE session_id=? AND unlinked_at IS NULL",
            (conversation_id,),
        ).fetchone()[0]
    assert job["status"] == "succeeded"
    assert job["outcome_unknown"] == 0
    assert json.loads(job["result_json"])["attempt_id"] == result["attempt_id"]
    assert receipt["state"] == "FINALIZED"
    assert links == 1
    restarted.stop()
