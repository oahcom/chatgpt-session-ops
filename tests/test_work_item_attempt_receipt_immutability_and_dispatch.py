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

