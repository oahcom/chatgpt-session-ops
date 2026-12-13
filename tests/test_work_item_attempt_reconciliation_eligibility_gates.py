from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
import threading
import uuid
import pytest
from src.session_ops.authority import AuthorityError, InvalidTransition, Principal, SecureWorkItemStore
from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient, SessionOpsError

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
    authority._record_trusted_landing(session_id=conversation_id, match="confirmed", evidence_complete=True, work_item_id=work_item.work_item_id, attempt_id=provisioning_attempt_id)
    authority.link_session(principal, conversation_id, work_item.work_item_id, provisioning_attempt_id)
    return client, principal, work_item, conversation_id

def unlink_current_link(authority, principal, session_id):
    link = authority.get_active_link(principal, session_id)
    if link is not None:
        authority.unlink_session(principal, session_id, expected_link_id=link.link_id)

def submit(client, principal, work_item, conversation_id, key, prompt="hello"):
    return client.prepare_work_item_submit_intent(
        tenant_id=principal.tenant_id, principal_id=principal.principal_id,
        work_item_id=work_item.work_item_id, conversation_id=conversation_id,
        prompt=prompt, idempotency_key=key, dispatch=False,
    )

def _attempt_authority(tmp_path):
    authority = SecureWorkItemStore(tmp_path / "work-items.sqlite3")
    authority.initialize()
    return authority

def _record_attempt_landing(authority, session_id, work_item_id, attempt_id):
    return authority._record_trusted_landing(session_id=session_id, match="confirmed", evidence_complete=True, work_item_id=work_item_id, attempt_id=attempt_id)

def make_restarted_accepted_submit(tmp_path, monkeypatch):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    intent = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    assert client._claim_job(intent["job_id"]) is not None
    user_message_id = str(uuid.uuid4())
    client.mark_work_item_submit_post_started(intent["job_id"], intent["attempt_id"], user_message_id)
    client.mark_work_item_submit_submitted(intent["job_id"], intent["attempt_id"], user_message_id, 200)
    client._record_job_failure(intent["job_id"], "OUTCOME_UNKNOWN", unknown=True)
    db_path, accounts_dir, runtime_dir = client.database_path, client.accounts_dir, client.runtime_dir
    client.stop()
    monkeypatch.setattr(ChatGPTDirectClient, "_recover_queued_jobs", lambda _self: ())
    restarted = ChatGPTDirectClient(db_path, repository_root=Path(__file__).resolve().parents[1], accounts_dir=accounts_dir, runtime_dir=runtime_dir)
    row = restarted._claim_job(intent["job_id"])
    assert row is not None
    return restarted, intent, row


@pytest.mark.parametrize("eligibility_failure", ["operator_disabled", "health"])
def test_accepted_reconciliation_rechecks_pinned_eligibility_before_get(
    tmp_path, monkeypatch, eligibility_failure,
):
    restarted, intent, row = make_restarted_accepted_submit(tmp_path, monkeypatch)
    calls = []

    class FakeSession:
        def close(self):
            pass

    api = type("FakeAPI", (), {"session": FakeSession(), "account": "acct1"})()
    monkeypatch.setattr(restarted._cli, "ChatGPTAPI", lambda account: api)
    if eligibility_failure == "operator_disabled":
        def disable(state):
            state.setdefault("operator_disabled", []).append("acct1")
        restarted._cli.mutate_rotation(disable)
    else:
        with db_connection(restarted._connect()) as conn:
            updated = conn.execute(
                "INSERT OR REPLACE INTO chatgpt_account_health(account,state,reason,updated_at) VALUES(?,?,?,?)",
                ("acct1", "disabled", "test health gate", "2026-11-30T00:00:00Z"),
            )
            assert updated.rowcount == 1

    monkeypatch.setattr(
        restarted._cli, "reconcile_work_item_submit",
        lambda *_args: calls.append("GET"), raising=False,
    )
    monkeypatch.setattr(
        restarted._cli, "execute_work_item_submit",
        lambda *_args, **_kwargs: calls.append("POST"),
    )
    with db_connection(restarted._connect()) as conn:
        before = dict(conn.execute(
            "SELECT state,user_message_id,submitted_at,http_status FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
            (intent["job_id"],),
        ).fetchone())

    try:
        with pytest.raises(SessionOpsError) as exc:
            restarted._run_work_item_submit(row)
        assert exc.value.code == "OUTCOME_UNKNOWN"
        assert calls == []
        with db_connection(restarted._connect()) as conn:
            after = dict(conn.execute(
                "SELECT state,user_message_id,submitted_at,http_status FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
                (intent["job_id"],),
            ).fetchone())
        assert after == before
    finally:
        restarted.stop()
