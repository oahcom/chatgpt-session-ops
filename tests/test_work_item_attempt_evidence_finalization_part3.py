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

def prepare_post_started_evidence(client, principal, work_item, conversation_id):
    result = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    assert client._claim_job(result["job_id"]) is not None
    client.mark_work_item_submit_post_started(result["job_id"], result["attempt_id"], str(uuid.uuid4()))
    api, evidence = make_durable_evidence(client, result, work_item, conversation_id)
    client.mark_work_item_submit_submitted(
        result["job_id"], result["attempt_id"], evidence["user_message_id"], 200
    )
    return result, api, evidence

def prepare_durable_evidence(client, principal, work_item, conversation_id):
    result, api, evidence = prepare_post_started_evidence(
        client, principal, work_item, conversation_id
    )
    client.persist_work_item_submit_evidence(result["job_id"], result["attempt_id"], api, evidence)
    return result, api, evidence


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

def test_receipt_session_link_migration_backfills_only_unambiguous_history(tmp_path):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    intent = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    with db_connection(client._connect()) as conn:
        link_id = conn.execute(
            "SELECT link_id FROM session_links WHERE session_id=? AND work_item_id=? AND unlinked_at IS NULL",
            (conversation_id, work_item.work_item_id),
        ).fetchone()["link_id"]
        conn.execute("UPDATE chatgpt_jobs SET status='failed',error_json=? WHERE job_id=?",
                     (json.dumps({"code": "test_hold"}), intent["job_id"]))
        conn.execute("DROP TRIGGER trg_work_item_submit_receipt_identity_immutable")
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("ALTER TABLE chatgpt_work_item_submit_receipts DROP COLUMN session_link_id")
    client.stop()

    restarted = ChatGPTDirectClient(
        tmp_path / "work-items.sqlite3",
        repository_root=Path(__file__).resolve().parents[1],
        accounts_dir=tmp_path / "accounts",
        runtime_dir=tmp_path / "runtime",
    )
    context = restarted.work_item_attempt_context(intent["job_id"])
    assert context["session_link_id"] == link_id
    restarted.stop()

def test_receipt_session_link_migration_does_not_guess_ambiguous_history(tmp_path):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    idempotency_key = str(uuid.uuid4())
    intent = submit(client, principal, work_item, conversation_id, idempotency_key)
    with db_connection(client._connect()) as conn:
        conn.execute(
            "INSERT INTO session_links(link_id,session_id,work_item_id,linked_at,unlinked_at) VALUES(?,?,?,?,?)",
            ("sl_" + str(uuid.uuid4()), conversation_id, work_item.work_item_id,
             "2025-01-01T00:00:00Z", "2025-01-02T00:00:00Z"),
        )
        conn.execute("UPDATE chatgpt_jobs SET status='failed',error_json=? WHERE job_id=?",
                     (json.dumps({"code": "test_hold"}), intent["job_id"]))
        conn.execute("DROP TRIGGER trg_work_item_submit_receipt_identity_immutable")
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("ALTER TABLE chatgpt_work_item_submit_receipts DROP COLUMN session_link_id")
    client.stop()

    restarted = ChatGPTDirectClient(
        tmp_path / "work-items.sqlite3",
        repository_root=Path(__file__).resolve().parents[1],
        accounts_dir=tmp_path / "accounts",
        runtime_dir=tmp_path / "runtime",
    )
    with db_connection(restarted._connect()) as conn:
        value = conn.execute(
            "SELECT session_link_id FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
            (intent["job_id"],),
        ).fetchone()[0]
    assert value is None
    with pytest.raises(SessionOpsError, match="receipt is missing or inconsistent"):
        restarted.work_item_attempt_context(intent["job_id"])
    with db_connection(restarted._connect()) as conn:
        before = (
            conn.execute("SELECT count(*) FROM chatgpt_jobs").fetchone()[0],
            conn.execute("SELECT count(*) FROM chatgpt_work_item_submit_receipts").fetchone()[0],
        )
    with pytest.raises(SessionOpsError, match="immutable WorkItem Attempt"):
        submit(restarted, principal, work_item, conversation_id, idempotency_key)
    with db_connection(restarted._connect()) as conn:
        after = (
            conn.execute("SELECT count(*) FROM chatgpt_jobs").fetchone()[0],
            conn.execute("SELECT count(*) FROM chatgpt_work_item_submit_receipts").fetchone()[0],
        )
    assert after == before

    authority = SecureWorkItemStore(restarted.database_path)
    authority.initialize()
    with db_connection(restarted._connect()) as conn:
        before_finalization = (
            conn.execute("SELECT status,error_json,outcome_unknown FROM chatgpt_jobs WHERE job_id=?", (intent["job_id"],)).fetchone(),
            conn.execute("SELECT state FROM chatgpt_work_item_submit_receipts WHERE job_id=?", (intent["job_id"],)).fetchone(),
        )
    with pytest.raises(AuthorityError, match="identity mismatch"):
        authority.finalize_work_item_submit(principal, intent["job_id"], intent["attempt_id"])
    with db_connection(restarted._connect()) as conn:
        after_finalization = (
            conn.execute("SELECT status,error_json,outcome_unknown FROM chatgpt_jobs WHERE job_id=?", (intent["job_id"],)).fetchone(),
            conn.execute("SELECT state FROM chatgpt_work_item_submit_receipts WHERE job_id=?", (intent["job_id"],)).fetchone(),
        )
    assert tuple(before_finalization[0]) == tuple(after_finalization[0])
    assert tuple(before_finalization[1]) == tuple(after_finalization[1])
    restarted.stop()

def test_directclient_work_item_path_runs_cli_checkpoint_receipt_and_atomic_finalizer(tmp_path, monkeypatch):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    intent = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    api, evidence = make_durable_evidence(client, intent, work_item, conversation_id)
    checkpoints = []

    class FakeSession:
        def close(self):
            checkpoints.append("closed")

    api.session = FakeSession()
    monkeypatch.setattr(client._cli, "ChatGPTAPI", lambda account: api)

    def fake_execute(*args, before_post=None, on_submitted=None, **kwargs):
        assert args[1] == intent["attempt_id"]
        assert args[2] == work_item.work_item_id
        assert args[3] == conversation_id
        assert args[4] == evidence["session_link_id"]
        assert args[6] == "hello"
        before_post(evidence["user_message_id"])
        if on_submitted is not None:
            on_submitted(evidence["user_message_id"], 200, {})
        checkpoints.append("cli-returned")
        return evidence

    monkeypatch.setattr(client._cli, "execute_work_item_submit", fake_execute)
    client._execute_job(intent["job_id"])

    assert checkpoints == ["cli-returned", "closed"]
    with db_connection(client._connect()) as conn:
        job = conn.execute("SELECT status FROM chatgpt_jobs WHERE job_id=?", (intent["job_id"],)).fetchone()
        receipt = conn.execute("SELECT state FROM chatgpt_work_item_submit_receipts WHERE job_id=?", (intent["job_id"],)).fetchone()
    assert job["status"] == "succeeded"
    assert receipt["state"] == "FINALIZED"
    client.stop()
