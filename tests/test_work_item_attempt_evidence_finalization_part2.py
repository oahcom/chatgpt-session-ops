from __future__ import annotations
import json
import hashlib
from contextlib import contextmanager
import os
import sqlite3
import stat
import threading
import time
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


@contextmanager
def db_connection(conn):
    try:
        with conn:
            yield conn
    finally:
        conn.close()

def make_runtime(tmp_path: Path):
    tmp_path.mkdir(parents=True, exist_ok=True)
    os.chmod(tmp_path, 0o700)
    accounts = tmp_path / "accounts"
    for account in ("acct1", "acct2"):
        root = accounts / account
        root.mkdir(parents=True)
        (root / "cookies.json").write_text(json.dumps([{"name": "session", "value": "x", "domain": ".chatgpt.com"}]), encoding="utf-8")
        (root / "access_token.txt").write_text("x", encoding="utf-8")
    db_path = tmp_path / "work-items.sqlite3"
    client = ChatGPTDirectClient(db_path, repository_root=Path(__file__).resolve().parents[1], accounts_dir=accounts, runtime_dir=tmp_path / "runtime")
    authority = SecureWorkItemStore(db_path)
    authority.initialize()
    principal = Principal(tenant_id="tenant_test", principal_id="principal_test")
    work_item = authority.create_work_item(principal)
    conversation_id = str(uuid.uuid4())
    client._store_owner(conversation_id, principal.tenant_id, principal.principal_id, "acct1")
    provisioning_attempt_id = "att_" + str(uuid.uuid4())
    authority._record_trusted_landing(
        session_id=conversation_id,
        match="confirmed",
        evidence_complete=True,
        work_item_id=work_item.work_item_id,
        attempt_id=provisioning_attempt_id,
    )
    authority.link_session(
        principal, conversation_id, work_item.work_item_id, provisioning_attempt_id
    )
    return client, principal, work_item, conversation_id

def submit(client, principal, work_item, conversation_id, key, prompt="hello"):
    return client.prepare_work_item_submit_intent(
        tenant_id=principal.tenant_id, principal_id=principal.principal_id,
        work_item_id=work_item.work_item_id, conversation_id=conversation_id,
        prompt=prompt, idempotency_key=key, dispatch=False,
    )

def make_durable_evidence(client, result, work_item, conversation_id):
    import hashlib

    account_dir = client.runtime_dir / "accounts" / "acct1"
    account_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    replies = account_dir / "replies"
    replies.mkdir(mode=0o700, parents=True, exist_ok=True)
    archive = replies / ("reply-%s-120000.md" % conversation_id[:8])
    raw = b"verified complete reply archive\n"
    archive.write_bytes(raw)
    archive.chmod(0o600)
    prompt = "hello"
    with db_connection(client._connect()) as conn:
        receipt = conn.execute(
            "SELECT session_link_id,user_message_id FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
            (result["job_id"],),
        ).fetchone()
    session_link_id = receipt["session_link_id"]
    user_message_id = receipt["user_message_id"] or str(uuid.uuid4())
    return type("FakeAPI", (), {"base_dir": str(account_dir)})(), {
        "evidence_version": 1,
        "attempt_operation": "work_item.submit.v1",
        "remote_operation": "session.send",
        "attempt_id": result["attempt_id"],
        "work_item_id": work_item.work_item_id,
        "target_conversation_id": conversation_id,
        "conversation_id": conversation_id,
        "session_link_id": session_link_id,
        "account": "acct1",
        "http_status": 200,
        "send_certainty": "SUBMITTED",
        "user_message_id": user_message_id,
        "assistant_message_id": str(uuid.uuid4()),
        "reply_complete": True,
        "reply_state": "captured",
        "prompt_chars": len(prompt),
        "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
        "reply_chars": 25,
        "reply_sha256": hashlib.sha256(b"verified complete reply").hexdigest(),
        "mapping_sha256": hashlib.sha256(b"mapping").hexdigest(),
        "archive_path": str(archive),
        "archive_sha256": hashlib.sha256(raw).hexdigest(),
        "archive_size": len(raw),
    }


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
