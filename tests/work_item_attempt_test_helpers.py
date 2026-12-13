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


def unlink_current_link(authority, principal, session_id):
    link = authority.get_active_link(principal, session_id)
    if link is not None:
        authority.unlink_session(
            principal, session_id, expected_link_id=link.link_id
        )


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


def _attempt_authority(tmp_path):
    authority = SecureWorkItemStore(tmp_path / "work-items.sqlite3")
    authority.initialize()
    return authority


def _record_attempt_landing(authority, session_id, work_item_id, attempt_id):
    return authority._record_trusted_landing(
        session_id=session_id,
        match="confirmed",
        evidence_complete=True,
        work_item_id=work_item_id,
        attempt_id=attempt_id,
    )


def make_restarted_accepted_submit(tmp_path, monkeypatch):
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
    client._record_job_failure(intent["job_id"], "OUTCOME_UNKNOWN", unknown=True)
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
    row = restarted._claim_job(intent["job_id"])
    assert row is not None
    return restarted, intent, row


_QUEUE_SCHEMA_COLUMNS = {
    "chatgpt_jobs": {
        "job_id", "tenant_id", "principal_id", "operation", "status", "outcome_unknown",
    },
    "chatgpt_work_item_attempts": {
        "attempt_id", "job_id", "work_item_id", "operation", "tenant_id",
        "principal_id", "account", "conversation_id",
    },
    "chatgpt_work_item_submit_receipts": {
        "job_id", "attempt_id", "work_item_id", "tenant_id", "principal_id",
        "account", "conversation_id", "session_link_id", "state",
    },
}


def _make_authority_queue_schema(conn, present=None, missing_column=None):
    present = set(_QUEUE_SCHEMA_COLUMNS) if present is None else set(present)
    for table, columns in _QUEUE_SCHEMA_COLUMNS.items():
        if table not in present:
            continue
        actual = sorted(columns - ({missing_column[1]} if missing_column and missing_column[0] == table else set()))
        conn.execute("CREATE TABLE %s (%s)" % (
            table, ", ".join("%s TEXT" % column for column in actual)
        ))
    conn.execute(
        "CREATE TABLE session_links (link_id TEXT, session_id TEXT, work_item_id TEXT)"
    )


def _call_in_flight(conn):
    return SecureWorkItemStore._has_in_flight_work_item_submit(
        conn, "wi_00000000-0000-4000-8000-000000000000", "tenant_test", "principal_test"
    )

