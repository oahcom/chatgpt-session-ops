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


def test_restart_keeps_durable_evidence_in_finalize_only_state(tmp_path, monkeypatch):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    intent = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    with db_connection(client._connect()) as conn:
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
    with db_connection(restarted._connect()) as conn:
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
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    intent = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    with db_connection(client._connect()) as conn:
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
    client, _principal, _work_item, conversation_id = make_runtime(tmp_path)
    intent = submit(client, _principal, _work_item, conversation_id, str(uuid.uuid4()))
    assert client._claim_job(intent["job_id"])["status"] == "running"
    client.mark_work_item_submit_post_started(intent["job_id"], intent["attempt_id"], str(uuid.uuid4()))

    with db_connection(client._connect()) as conn:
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
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    authority = SecureWorkItemStore(client.database_path)
    authority.initialize()
    unlink_current_link(authority, principal, conversation_id)

    with pytest.raises(SessionOpsError) as exc:
        submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    assert exc.value.code == "NOT_FOUND"
    with db_connection(client._connect()) as conn:
        assert conn.execute("SELECT count(*) FROM chatgpt_jobs").fetchone()[0] == 0
    client.stop()

def test_active_session_link_cannot_be_unlinked_while_submit_is_unresolved(tmp_path):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    intent = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    authority = SecureWorkItemStore(client.database_path)
    authority.initialize()

    link_before_unlink = authority.get_active_link(principal, conversation_id)
    assert link_before_unlink is not None
    with pytest.raises(InvalidTransition, match="submit Job is unresolved"):
        authority.unlink_session(
            principal, conversation_id, expected_link_id=link_before_unlink.link_id
        )

    with db_connection(authority._connect()) as conn:
        link = conn.execute(
            "SELECT link_id FROM session_links WHERE session_id=? AND work_item_id=? AND unlinked_at IS NULL",
            (conversation_id, work_item.work_item_id),
        ).fetchone()
    assert link is not None
    assert client.get_job(principal_id=principal.principal_id, tenant_id=principal.tenant_id, job_id=intent["job_id"])["status"] == "queued"
    client.stop()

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
