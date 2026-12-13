from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import uuid

import pytest

from src.session_ops.authority import (
    AuthorityError,
    InvalidTransition,
    Principal,
    SecureWorkItemStore,
)
from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient, SessionOpsError


@contextmanager
def _db_connection(conn):
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def _make_runtime(tmp_path: Path):
    tmp_path.mkdir(parents=True, exist_ok=True)
    os.chmod(tmp_path, 0o700)
    accounts = tmp_path / "accounts"
    for account in ("acct1", "acct2"):
        root = accounts / account
        root.mkdir(parents=True)
        (root / "cookies.json").write_text(
            json.dumps([{"name": "session", "value": "x", "domain": ".chatgpt.com"}]),
            encoding="utf-8",
        )
        (root / "access_token.txt").write_text("x", encoding="utf-8")
    db_path = tmp_path / "work-items.sqlite3"
    client = ChatGPTDirectClient(
        db_path,
        repository_root=Path(__file__).resolve().parents[1],
        accounts_dir=accounts,
        runtime_dir=tmp_path / "runtime",
    )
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


def _unlink_current_link(authority, principal, session_id):
    link = authority.get_active_link(principal, session_id)
    if link is not None:
        authority.unlink_session(
            principal, session_id, expected_link_id=link.link_id
        )


def _submit(client, principal, work_item, conversation_id, key, prompt="hello"):
    return client.prepare_work_item_submit_intent(
        tenant_id=principal.tenant_id,
        principal_id=principal.principal_id,
        work_item_id=work_item.work_item_id,
        conversation_id=conversation_id,
        prompt=prompt,
        idempotency_key=key,
        dispatch=False,
    )




def test_restart_requeues_prepared_work_item_submit_before_post(tmp_path, monkeypatch):
    client, _principal, _work_item, conversation_id = _make_runtime(tmp_path)
    intent = _submit(client, _principal, _work_item, conversation_id, str(uuid.uuid4()))
    with _db_connection(client._connect()) as conn:
        prompt_path = conn.execute(
            "SELECT prompt_path FROM chatgpt_jobs WHERE job_id=?", (intent["job_id"],)
        ).fetchone()[0]
        conn.execute(
            "UPDATE chatgpt_jobs SET status='running',started_at=? WHERE job_id=?",
            ("2026-11-29T00:00:00Z", intent["job_id"]),
        )
    client.stop()

    monkeypatch.setattr(ChatGPTDirectClient, "_recover_queued_jobs", lambda _self: None)
    restarted = ChatGPTDirectClient(
        tmp_path / "work-items.sqlite3",
        repository_root=Path(__file__).resolve().parents[1],
        accounts_dir=tmp_path / "accounts",
        runtime_dir=tmp_path / "runtime",
    )
    with _db_connection(restarted._connect()) as conn:
        job = conn.execute(
            "SELECT status,outcome_unknown,prompt_path FROM chatgpt_jobs WHERE job_id=?",
            (intent["job_id"],),
        ).fetchone()
        receipt_state = conn.execute(
            "SELECT state FROM chatgpt_work_item_submit_receipts WHERE attempt_id=?",
            (intent["attempt_id"],),
        ).fetchone()[0]
    assert job["status"] == "queued"
    assert job["outcome_unknown"] == 0
    assert job["prompt_path"] == prompt_path
    assert Path(prompt_path).is_file()
    assert receipt_state == "PREPARED"
    restarted.stop()


def test_restart_keeps_durable_evidence_in_finalize_only_state(tmp_path, monkeypatch):
    client, principal, work_item, conversation_id = _make_runtime(tmp_path)
    intent = _submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    with _db_connection(client._connect()) as conn:
        prompt_path = conn.execute(
            "SELECT prompt_path FROM chatgpt_jobs WHERE job_id=?", (intent["job_id"],)
        ).fetchone()[0]
        conn.execute(
            "UPDATE chatgpt_jobs SET status='running',started_at=? WHERE job_id=?",
            ("2026-11-29T00:00:00Z", intent["job_id"]),
        )
        conn.execute(
            "UPDATE chatgpt_work_item_submit_receipts "
            "SET state='POST_STARTED',post_started_at='2026-11-29T00:00:01Z' "
            "WHERE attempt_id=?",
            (intent["attempt_id"],),
        )
        conn.execute(
            "UPDATE chatgpt_work_item_submit_receipts SET state='EVIDENCE_DURABLE',"
            "evidence_json='{}',evidence_sha256=?,archive_path='/private/reply.md',"
            "archive_sha256=?,archive_size=1,evidence_durable_at='2026-11-29T00:00:02Z' "
            "WHERE attempt_id=?",
            ("a" * 64, "b" * 64, intent["attempt_id"]),
        )
    client.stop()

    monkeypatch.setattr(ChatGPTDirectClient, "_recover_queued_jobs", lambda _self: None)
    restarted = ChatGPTDirectClient(
        tmp_path / "work-items.sqlite3",
        repository_root=Path(__file__).resolve().parents[1],
        accounts_dir=tmp_path / "accounts",
        runtime_dir=tmp_path / "runtime",
    )
    with _db_connection(restarted._connect()) as conn:
        job = conn.execute(
            "SELECT status,outcome_unknown,prompt_path,error_json FROM chatgpt_jobs WHERE job_id=?",
            (intent["job_id"],),
        ).fetchone()
        receipt_state = conn.execute(
            "SELECT state FROM chatgpt_work_item_submit_receipts WHERE attempt_id=?",
            (intent["attempt_id"],),
        ).fetchone()[0]
    assert job["status"] == "failed"
    assert job["outcome_unknown"] == 0
    assert job["prompt_path"] == prompt_path
    assert Path(prompt_path).is_file()
    assert json.loads(job["error_json"])["code"] == "FINALIZATION_PENDING"
    assert json.loads(job["error_json"])["retryable"] is True
    assert receipt_state == "EVIDENCE_DURABLE"

    authority = SecureWorkItemStore(restarted.database_path)
    authority.initialize()
    with pytest.raises(InvalidTransition):
        authority.finish_work_item(principal, work_item.work_item_id, "completed")
    restarted.stop()


def test_missing_submit_receipt_fails_closed_on_work_item_finish(tmp_path):
    client, principal, work_item, conversation_id = _make_runtime(tmp_path)
    intent = _submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    with _db_connection(client._connect()) as conn:
        conn.execute("DROP TRIGGER trg_work_item_submit_receipt_no_delete")
        conn.execute(
            "DELETE FROM chatgpt_work_item_submit_receipts WHERE attempt_id=?",
            (intent["attempt_id"],),
        )

    authority = SecureWorkItemStore(client.database_path)
    authority.initialize()
    with pytest.raises(AuthorityError, match="submit receipt is missing or inconsistent"):
        authority.finish_work_item(principal, work_item.work_item_id, "completed")
    client.stop()


def test_post_started_marker_reentry_after_prompt_tamper_remains_outcome_unknown(tmp_path):
    client, _principal, _work_item, conversation_id = _make_runtime(tmp_path)
    intent = _submit(client, _principal, _work_item, conversation_id, str(uuid.uuid4()))
    assert client._claim_job(intent["job_id"])["status"] == "running"
    client.mark_work_item_submit_post_started(intent["job_id"], intent["attempt_id"], str(uuid.uuid4()))

    with _db_connection(client._connect()) as conn:
        prompt_path = conn.execute(
            "SELECT prompt_path FROM chatgpt_jobs WHERE job_id=?", (intent["job_id"],)
        ).fetchone()[0]
    Path(prompt_path).write_text("tampered after POST_STARTED", encoding="utf-8")
    Path(prompt_path).chmod(0o600)

    with pytest.raises(SessionOpsError) as exc:
        client.mark_work_item_submit_post_started(intent["job_id"], intent["attempt_id"], str(uuid.uuid4()))
    assert exc.value.code == "OUTCOME_UNKNOWN"
    client.stop()


def test_work_item_submit_requires_an_active_session_link(tmp_path):
    client, principal, work_item, conversation_id = _make_runtime(tmp_path)
    authority = SecureWorkItemStore(client.database_path)
    authority.initialize()
    _unlink_current_link(authority, principal, conversation_id)

    with pytest.raises(SessionOpsError) as exc:
        _submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    assert exc.value.code == "NOT_FOUND"
    with _db_connection(client._connect()) as conn:
        assert conn.execute("SELECT count(*) FROM chatgpt_jobs").fetchone()[0] == 0
    client.stop()


def test_active_session_link_cannot_be_unlinked_while_submit_is_unresolved(tmp_path):
    client, principal, work_item, conversation_id = _make_runtime(tmp_path)
    intent = _submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    authority = SecureWorkItemStore(client.database_path)
    authority.initialize()

    link_before_unlink = authority.get_active_link(principal, conversation_id)
    assert link_before_unlink is not None
    with pytest.raises(InvalidTransition, match="submit Job is unresolved"):
        authority.unlink_session(
            principal, conversation_id, expected_link_id=link_before_unlink.link_id
        )

    with _db_connection(authority._connect()) as conn:
        link = conn.execute(
            "SELECT link_id FROM session_links WHERE session_id=? AND work_item_id=? AND unlinked_at IS NULL",
            (conversation_id, work_item.work_item_id),
        ).fetchone()
    assert link is not None
    assert client.get_job(principal_id=principal.principal_id, tenant_id=principal.tenant_id, job_id=intent["job_id"])["status"] == "queued"
    client.stop()

