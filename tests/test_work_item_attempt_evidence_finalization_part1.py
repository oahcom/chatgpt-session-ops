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


@pytest.mark.parametrize(
    "mutation",
    ["symlink", "hardlink", "file_mode", "directory_mode", "directory_symlink", "content"],
)
def test_submit_evidence_rejects_unsafe_archive_metadata_and_replacement(
    tmp_path, mutation
):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    result, api, evidence = prepare_post_started_evidence(
        client, principal, work_item, conversation_id
    )
    archive = Path(evidence["archive_path"])
    replies = archive.parent
    if mutation == "symlink":
        target = tmp_path / "outside-reply.md"
        target.write_bytes(archive.read_bytes())
        target.chmod(0o600)
        archive.unlink()
        archive.symlink_to(target)
    elif mutation == "hardlink":
        os.link(archive, replies / "second-name.md")
    elif mutation == "file_mode":
        archive.chmod(0o644)
    elif mutation == "directory_mode":
        replies.chmod(0o755)
    elif mutation == "directory_symlink":
        real_replies = replies.with_name("replies-real")
        replies.rename(real_replies)
        replies.symlink_to(real_replies, target_is_directory=True)
    elif mutation == "content":
        archive.write_bytes(b"tampered archive bytes")

    with pytest.raises(SessionOpsError) as exc:
        client.persist_work_item_submit_evidence(
            result["job_id"], result["attempt_id"], api, evidence
        )
    assert exc.value.code == "CONFLICT"
    with db_connection(client._connect()) as conn:
        receipt = conn.execute(
            "SELECT state FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
            (result["job_id"],),
        ).fetchone()
    assert receipt["state"] == "POST_STARTED"
    client.stop()

def test_submit_evidence_rejects_archive_owned_by_another_user(tmp_path, monkeypatch):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    result, api, evidence = prepare_post_started_evidence(
        client, principal, work_item, conversation_id
    )
    archive_fd = None
    real_open = os.open
    real_fstat = os.fstat

    def fake_open(path, flags, *args, **kwargs):
        nonlocal archive_fd
        fd = real_open(path, flags, *args, **kwargs)
        if kwargs.get("dir_fd") is not None and path == Path(evidence["archive_path"]).name:
            archive_fd = fd
        return fd

    def fake_fstat(fd):
        result_stat = real_fstat(fd)
        if fd == archive_fd:
            return SimpleNamespace(
                st_mode=result_stat.st_mode,
                st_uid=result_stat.st_uid + 1,
                st_nlink=result_stat.st_nlink,
                st_size=result_stat.st_size,
            )
        return result_stat

    monkeypatch.setattr(os, "open", fake_open)
    monkeypatch.setattr(os, "fstat", fake_fstat)
    with pytest.raises(SessionOpsError, match="archive metadata is unsafe"):
        client.persist_work_item_submit_evidence(
            result["job_id"], result["attempt_id"], api, evidence
        )
    client.stop()

def test_durable_submit_receipt_evidence_cannot_be_rewritten_even_with_new_digest(tmp_path):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    result, _api, evidence = prepare_durable_evidence(
        client, principal, work_item, conversation_id
    )
    tampered = dict(evidence, reply_sha256=hashlib.sha256(b"forged reply").hexdigest())
    encoded = json.dumps(tampered, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
    with pytest.raises(sqlite3.IntegrityError, match="evidence is immutable"):
        with db_connection(client._connect()) as conn:
            conn.execute(
                "UPDATE chatgpt_work_item_submit_receipts SET evidence_json=?,evidence_sha256=? "
                "WHERE job_id=?",
                (encoded, digest, result["job_id"]),
            )
    client.stop()

def test_landing_attempt_uniqueness_migration_fails_closed_on_legacy_duplicates(tmp_path):
    client, _principal, work_item, conversation_id = make_runtime(tmp_path)
    attempt_id = "att_" + str(uuid.uuid4())
    authority = SecureWorkItemStore(client.database_path)
    with db_connection(authority._connect()) as conn:
        conn.execute("DROP INDEX IF EXISTS ux_authority_landing_attempt_identity")
        for suffix in ("one", "two"):
            conn.execute(
                "INSERT INTO authority_landing_events "
                "(event_id,session_id,work_item_id,attempt_id,link_id,match,evidence_complete,created_at) "
                "VALUES(?,?,?,?,NULL,'confirmed',1,?)",
                ("legacy-" + suffix, conversation_id, work_item.work_item_id, attempt_id, suffix),
            )
    with pytest.raises(AuthorityError, match="manual reconciliation is required"):
        SecureWorkItemStore(client.database_path).initialize()
    client.stop()

def test_submit_finalization_and_owner_finish_race_preserves_consistent_job_state(tmp_path):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    result, _api, _evidence = prepare_durable_evidence(
        client, principal, work_item, conversation_id
    )
    authority = SecureWorkItemStore(client.database_path)
    authority.initialize()
    barrier = threading.Barrier(2)
    errors = []

    def finalize():
        barrier.wait(timeout=5)
        try:
            client._finalize_work_item_job(result["job_id"])
        except Exception as exc:
            errors.append(exc)

    def finish():
        barrier.wait(timeout=5)
        try:
            authority.finish_work_item(principal, work_item.work_item_id, "completed")
        except InvalidTransition:
            pass
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=finalize), threading.Thread(target=finish)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert all(not thread.is_alive() for thread in threads)
    assert errors == []
    with db_connection(client._connect()) as conn:
        job = conn.execute(
            "SELECT status FROM chatgpt_jobs WHERE job_id=?", (result["job_id"],)
        ).fetchone()
        receipt = conn.execute(
            "SELECT state FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
            (result["job_id"],),
        ).fetchone()
        item = conn.execute(
            "SELECT status FROM work_items WHERE work_item_id=?",
            (work_item.work_item_id,),
        ).fetchone()
    assert job["status"] == "succeeded"
    assert receipt["state"] == "FINALIZED"
    assert item["status"] in ("active", "completed")
    client.stop()

def test_durable_evidence_finalizes_link_audit_and_job_atomically(tmp_path):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    result, _api, _evidence = prepare_durable_evidence(client, principal, work_item, conversation_id)

    with db_connection(client._connect()) as conn:
        existing_link = conn.execute(
            "SELECT link_id FROM session_links WHERE session_id=? AND work_item_id=? AND unlinked_at IS NULL",
            (conversation_id, work_item.work_item_id),
        ).fetchone()["link_id"]
    finalized = client._finalize_work_item_job(result["job_id"])
    replayed = client._finalize_work_item_job(result["job_id"])
    assert finalized["link_id"] == existing_link
    assert replayed["link_id"] == finalized["link_id"]
    with db_connection(client._connect()) as conn:
        job = conn.execute("SELECT status,result_json FROM chatgpt_jobs WHERE job_id=?", (result["job_id"],)).fetchone()
        receipt = conn.execute("SELECT state FROM chatgpt_work_item_submit_receipts WHERE job_id=?", (result["job_id"],)).fetchone()
        landing = conn.execute("SELECT consumed_at,link_id FROM authority_landing_events WHERE attempt_id=?", (result["attempt_id"],)).fetchone()
        links = conn.execute("SELECT count(*) FROM session_links WHERE work_item_id=? AND unlinked_at IS NULL", (work_item.work_item_id,)).fetchone()[0]
        audits = conn.execute("SELECT count(*) FROM authority_audit_events WHERE action='work_item.submit' AND request_id=?", (result["job_id"],)).fetchone()[0]
    assert job["status"] == "succeeded"
    assert json.loads(job["result_json"])["link_id"] == finalized["link_id"]
    assert receipt["state"] == "FINALIZED"
    assert landing["consumed_at"] is not None
    assert landing["link_id"] == finalized["link_id"]
    assert links == 1
    assert audits == 1
    client.stop()

def test_finalization_transaction_rolls_back_receipt_audit_and_job_together(tmp_path, monkeypatch):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    result, _api, _evidence = prepare_durable_evidence(client, principal, work_item, conversation_id)
    from src.session_ops.authority import SecureWorkItemStore

    authority = SecureWorkItemStore(client.database_path)
    authority.initialize()
    with db_connection(client._connect()) as conn:
        existing_link_id = conn.execute(
            "SELECT link_id FROM session_links WHERE session_id=? AND work_item_id=? AND unlinked_at IS NULL",
            (conversation_id, work_item.work_item_id),
        ).fetchone()["link_id"]
    monkeypatch.setattr(authority, "_audit", lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("audit fault")))
    with pytest.raises(RuntimeError, match="audit fault"):
        authority.finalize_work_item_submit(principal, result["job_id"], result["attempt_id"])
    with db_connection(client._connect()) as conn:
        assert conn.execute("SELECT state FROM chatgpt_work_item_submit_receipts WHERE job_id=?", (result["job_id"],)).fetchone()[0] == "EVIDENCE_DURABLE"
        assert conn.execute("SELECT count(*) FROM authority_landing_events WHERE attempt_id=?", (result["attempt_id"],)).fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM session_links WHERE work_item_id=? AND unlinked_at IS NULL", (work_item.work_item_id,)).fetchone()[0] == 1
        assert conn.execute("SELECT status FROM chatgpt_jobs WHERE job_id=?", (result["job_id"],)).fetchone()[0] == "running"
    monkeypatch.undo()
    finalized = client._finalize_work_item_job(result["job_id"])
    assert finalized and finalized["link_id"] == existing_link_id
    client.stop()

def test_finalization_uses_the_exact_link_captured_before_post_even_if_later_unlinked(tmp_path):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    result, _api, _evidence = prepare_durable_evidence(client, principal, work_item, conversation_id)
    with db_connection(client._connect()) as conn:
        original_link = conn.execute(
            "SELECT link_id FROM session_links WHERE session_id=? AND work_item_id=? AND unlinked_at IS NULL",
            (conversation_id, work_item.work_item_id),
        ).fetchone()["link_id"]
        conn.execute(
            "UPDATE session_links SET unlinked_at='9999-12-31T23:59:59Z' "
            "WHERE link_id=? AND unlinked_at IS NULL",
            (original_link,),
        )

    finalized = client._finalize_work_item_job(result["job_id"])
    with db_connection(client._connect()) as conn:
        job = conn.execute("SELECT status,result_json FROM chatgpt_jobs WHERE job_id=?", (result["job_id"],)).fetchone()
        receipt = conn.execute("SELECT state FROM chatgpt_work_item_submit_receipts WHERE job_id=?", (result["job_id"],)).fetchone()
        landing = conn.execute(
            "SELECT consumed_at,link_id FROM authority_landing_events WHERE attempt_id=? AND work_item_id=?",
            (result["attempt_id"], work_item.work_item_id),
        ).fetchone()
        active_links = conn.execute(
            "SELECT count(*) FROM session_links WHERE session_id=? AND unlinked_at IS NULL",
            (conversation_id,),
        ).fetchone()[0]
    assert finalized["link_id"] == original_link
    assert job["status"] == "succeeded"
    assert json.loads(job["result_json"])["link_id"] == original_link
    assert receipt["state"] == "FINALIZED"
    assert landing["consumed_at"] is not None
    assert landing["link_id"] == original_link
    assert active_links == 0
    # Startup validation accepts the explicit historical link reference.
    from src.session_ops.authority import SecureWorkItemStore
    SecureWorkItemStore(client.database_path).initialize()
    client.stop()
