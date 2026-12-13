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


def test_prompt_directory_symlink_is_rejected_before_runtime_use(tmp_path):
    accounts = tmp_path / "accounts"
    for account in ("acct1", "acct2"):
        root = accounts / account
        root.mkdir(parents=True)
        (root / "cookies.json").write_text(json.dumps([{"name": "session", "value": "x", "domain": ".chatgpt.com"}]), encoding="utf-8")
        (root / "access_token.txt").write_text("x", encoding="utf-8")
    runtime = tmp_path / "runtime"
    runtime.mkdir(mode=0o700)
    outside = tmp_path / "outside-prompts"
    outside.mkdir(mode=0o700)
    (runtime / "prompts").symlink_to(outside, target_is_directory=True)

    with pytest.raises(SessionOpsError) as exc:
        ChatGPTDirectClient(
            tmp_path / "work-items.sqlite3",
            repository_root=Path(__file__).resolve().parents[1],
            accounts_dir=accounts,
            runtime_dir=runtime,
        )
    assert exc.value.code == "DEPENDENCY_UNAVAILABLE"
    assert list(outside.iterdir()) == []

@pytest.mark.parametrize(
    "schema_kind", ["one_table", "missing_required_column", "missing_attempt_column"]
)
def test_incomplete_chatgpt_queue_schema_fails_closed(tmp_path, schema_kind):
    database_path = tmp_path / (schema_kind + ".sqlite3")
    conn = sqlite3.connect(database_path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        if schema_kind == "one_table":
            conn.execute("CREATE TABLE chatgpt_jobs (job_id TEXT)")
        elif schema_kind == "missing_required_column":
            conn.execute("CREATE TABLE chatgpt_jobs (job_id TEXT, operation TEXT)")
            conn.execute(
                "CREATE TABLE chatgpt_work_item_attempts "
                "(job_id TEXT, work_item_id TEXT, operation TEXT)"
            )
        else:
            conn.execute(
                "CREATE TABLE chatgpt_jobs "
                "(job_id TEXT, operation TEXT, status TEXT, outcome_unknown INTEGER)"
            )
            conn.execute(
                "CREATE TABLE chatgpt_work_item_attempts (job_id TEXT, work_item_id TEXT)"
            )
        conn.execute("BEGIN IMMEDIATE")
        with pytest.raises(AuthorityError, match="queue schema is incomplete"):
            SecureWorkItemStore._has_in_flight_work_item_submit(
                conn, "wi_00000000-0000-4000-8000-000000000000", "tenant_test", "principal_test"
            )
        conn.execute("ROLLBACK")
    finally:
        conn.close()

@pytest.mark.parametrize("drift_side", ["owner", "job"])
def test_idempotent_replay_rejects_account_drift(tmp_path, drift_side):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    key = str(uuid.uuid4())
    first = submit(client, principal, work_item, conversation_id, key)
    with db_connection(client._connect()) as conn:
        if drift_side == "owner":
            conn.execute(
                "UPDATE chatgpt_session_owners SET account='acct2' WHERE conversation_id=?",
                (conversation_id,),
            )
        else:
            conn.execute(
                "UPDATE chatgpt_jobs SET requested_account='acct2' WHERE job_id=?",
                (first["job_id"],),
            )
    with pytest.raises(SessionOpsError) as exc:
        submit(client, principal, work_item, conversation_id, key)
    assert exc.value.code == "CONFLICT"
    client.stop()

def test_job_claim_and_work_item_pause_serialize_across_sqlite_connections(tmp_path):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    result = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    authority = SecureWorkItemStore(client.database_path)
    authority.initialize()
    barrier = threading.Barrier(2)
    outcomes = {}

    def claim():
        barrier.wait(timeout=5)
        outcomes["claimed"] = client._claim_job(result["job_id"])

    def pause():
        barrier.wait(timeout=5)
        try:
            authority.set_status(principal, work_item.work_item_id, "paused")
        except InvalidTransition:
            outcomes["pause_blocked"] = True

    threads = [threading.Thread(target=claim), threading.Thread(target=pause)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
        assert not thread.is_alive(), "concurrent WorkItem mutation did not finish"

    assert outcomes["claimed"] is not None
    assert outcomes.get("pause_blocked") is True
    with db_connection(client._connect()) as conn:
        assert conn.execute(
            "SELECT status FROM work_items WHERE work_item_id=?", (work_item.work_item_id,)
        ).fetchone()[0] == "active"
        assert conn.execute(
            "SELECT status FROM chatgpt_jobs WHERE job_id=?", (result["job_id"],)
        ).fetchone()[0] == "running"
    client.stop()

def test_work_item_job_claim_validates_attempt_in_same_transaction(tmp_path):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    intent = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))

    claimed = client._claim_job(intent["job_id"])

    assert claimed["status"] == "running"
    assert claimed["_work_item_attempt"]["attempt_id"] == intent["attempt_id"]
    assert claimed["_work_item_attempt"]["_prompt_text"] == "hello"
    client.stop()

def test_work_item_job_claim_fails_closed_on_binding_mismatch_without_send(tmp_path):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    intent = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    with db_connection(client._connect()) as conn:
        prompt_path = conn.execute(
            "SELECT prompt_path FROM chatgpt_jobs WHERE job_id=?", (intent["job_id"],)
        ).fetchone()[0]
        conn.execute(
            "UPDATE chatgpt_jobs SET conversation_id=? WHERE job_id=?",
            (str(uuid.uuid4()), intent["job_id"]),
        )

    assert client._claim_job(intent["job_id"]) is None
    with db_connection(client._connect()) as conn:
        job = conn.execute(
            "SELECT status, outcome_unknown, error_json, prompt_path FROM chatgpt_jobs WHERE job_id=?",
            (intent["job_id"],),
        ).fetchone()
    assert job["status"] == "failed"
    assert job["outcome_unknown"] == 0
    assert json.loads(job["error_json"])["code"] == "CONFLICT"
    assert job["prompt_path"] is None
    assert not Path(prompt_path).exists()
    client.stop()

def test_restart_marks_interrupted_work_item_submit_unknown_without_resend(tmp_path):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    intent = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    with db_connection(client._connect()) as conn:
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
    client.stop()

    restarted = ChatGPTDirectClient(
        tmp_path / "work-items.sqlite3",
        repository_root=Path(__file__).resolve().parents[1],
        accounts_dir=tmp_path / "accounts",
        runtime_dir=tmp_path / "runtime",
    )
    authority = SecureWorkItemStore(restarted.database_path)
    authority.initialize()
    with db_connection(restarted._connect()) as conn:
        job = conn.execute(
            "SELECT status, outcome_unknown, error_json FROM chatgpt_jobs WHERE job_id=?",
            (intent["job_id"],),
        ).fetchone()
        receipt_state = conn.execute(
            "SELECT state FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
            (intent["job_id"],),
        ).fetchone()[0]
    assert job["status"] == "failed"
    assert job["outcome_unknown"] == 1
    assert json.loads(job["error_json"])["code"] == "OUTCOME_UNKNOWN"
    assert receipt_state == "OUTCOME_UNKNOWN"
    with pytest.raises(InvalidTransition):
        authority.finish_work_item(principal, work_item.work_item_id, "completed")
    restarted.stop()

def test_submit_receipt_is_created_with_attempt_and_is_immutable(tmp_path):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    result = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    with db_connection(client._connect()) as conn:
        receipt = conn.execute(
            "SELECT attempt_id,job_id,work_item_id,tenant_id,principal_id,account,conversation_id,state "
            "FROM chatgpt_work_item_submit_receipts WHERE attempt_id=?",
            (result["attempt_id"],),
        ).fetchone()
        assert tuple(receipt) == (
            result["attempt_id"], result["job_id"], work_item.work_item_id,
            principal.tenant_id, principal.principal_id, "acct1", conversation_id, "PREPARED",
        )
        with pytest.raises(sqlite3.IntegrityError, match="cannot be deleted"):
            conn.execute(
                "DELETE FROM chatgpt_work_item_submit_receipts WHERE attempt_id=?",
                (result["attempt_id"],),
            )
        with pytest.raises(sqlite3.IntegrityError, match="invalid WorkItem submit receipt state transition"):
            conn.execute(
                "UPDATE chatgpt_work_item_submit_receipts SET state='FINALIZED' WHERE attempt_id=?",
                (result["attempt_id"],),
            )
    client.stop()

def test_post_started_checkpoint_is_committed_before_remote_io_and_single_use(tmp_path):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    intent = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    assert client._claim_job(intent["job_id"])["status"] == "running"

    first = client.mark_work_item_submit_post_started(intent["job_id"], intent["attempt_id"], str(uuid.uuid4()))
    assert first == {
        "attempt_id": intent["attempt_id"], "job_id": intent["job_id"], "state": "POST_STARTED"
    }
    with pytest.raises(SessionOpsError) as exc:
        client.mark_work_item_submit_post_started(
            intent["job_id"], intent["attempt_id"], str(uuid.uuid4())
        )
    assert exc.value.code == "OUTCOME_UNKNOWN"
    with db_connection(client._connect()) as conn:
        receipt = conn.execute(
            "SELECT state,post_started_at FROM chatgpt_work_item_submit_receipts WHERE attempt_id=?",
            (intent["attempt_id"],),
        ).fetchone()
    assert receipt["state"] == "POST_STARTED"
    assert receipt["post_started_at"]
    client.stop()

def test_post_started_checkpoint_rejects_another_attempt_id(tmp_path):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    intent = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    client._claim_job(intent["job_id"])

    with pytest.raises(SessionOpsError) as exc:
        client.mark_work_item_submit_post_started(intent["job_id"], "att_" + str(uuid.uuid4()), str(uuid.uuid4()))
    assert exc.value.code == "NOT_FOUND"
    with db_connection(client._connect()) as conn:
        state = conn.execute(
            "SELECT state FROM chatgpt_work_item_submit_receipts WHERE attempt_id=?",
            (intent["attempt_id"],),
        ).fetchone()[0]
    assert state == "PREPARED"
    client.stop()

def test_post_started_receipt_is_unknown_and_never_reclaimed_or_cleaned(tmp_path):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    intent = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    with db_connection(client._connect()) as conn:
        prompt_path = conn.execute(
            "SELECT prompt_path FROM chatgpt_jobs WHERE job_id=?", (intent["job_id"],)
        ).fetchone()[0]
        conn.execute(
            "UPDATE chatgpt_work_item_submit_receipts "
            "SET state='POST_STARTED',post_started_at='2026-11-29T00:00:00Z' "
            "WHERE attempt_id=?",
            (intent["attempt_id"],),
        )

    assert client._claim_job(intent["job_id"]) is None
    with db_connection(client._connect()) as conn:
        job = conn.execute(
            "SELECT status,outcome_unknown,prompt_path,error_json FROM chatgpt_jobs WHERE job_id=?",
            (intent["job_id"],),
        ).fetchone()
    assert job["status"] == "failed"
    assert job["outcome_unknown"] == 1
    assert job["prompt_path"] == prompt_path
    assert Path(prompt_path).is_file()
    assert json.loads(job["error_json"])["code"] == "OUTCOME_UNKNOWN"

    authority = SecureWorkItemStore(client.database_path)
    authority.initialize()
    with pytest.raises(InvalidTransition):
        authority.finish_work_item(principal, work_item.work_item_id, "completed")
    client.stop()

def test_evidence_durable_receipt_blocks_finish_until_atomic_finalization(tmp_path):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    intent = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    with db_connection(client._connect()) as conn:
        prompt_path = conn.execute(
            "SELECT prompt_path FROM chatgpt_jobs WHERE job_id=?", (intent["job_id"],)
        ).fetchone()[0]
        conn.execute(
            "UPDATE chatgpt_work_item_submit_receipts "
            "SET state='POST_STARTED',post_started_at='2026-11-29T00:00:00Z' "
            "WHERE attempt_id=?",
            (intent["attempt_id"],),
        )
        conn.execute(
            "UPDATE chatgpt_work_item_submit_receipts SET state='EVIDENCE_DURABLE',"
            "evidence_json='{}',evidence_sha256=?,archive_path='/private/reply.md',"
            "archive_sha256=?,archive_size=1,evidence_durable_at='2026-11-29T00:00:01Z' "
            "WHERE attempt_id=?",
            ("a" * 64, "b" * 64, intent["attempt_id"]),
        )

    assert client._claim_job(intent["job_id"]) is None
    with db_connection(client._connect()) as conn:
        job = conn.execute(
            "SELECT status,outcome_unknown,prompt_path,error_json FROM chatgpt_jobs WHERE job_id=?",
            (intent["job_id"],),
        ).fetchone()
    assert job["status"] == "failed"
    assert job["outcome_unknown"] == 0
    assert job["prompt_path"] == prompt_path
    assert Path(prompt_path).is_file()
    assert json.loads(job["error_json"])["code"] == "FINALIZATION_PENDING"

    authority = SecureWorkItemStore(client.database_path)
    authority.initialize()
    with pytest.raises(InvalidTransition):
        authority.finish_work_item(principal, work_item.work_item_id, "completed")
    client.stop()

def test_restart_requeues_prepared_work_item_submit_before_post(tmp_path, monkeypatch):
    client, _principal, _work_item, conversation_id = make_runtime(tmp_path)
    intent = submit(client, _principal, _work_item, conversation_id, str(uuid.uuid4()))
    with db_connection(client._connect()) as conn:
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
    with db_connection(restarted._connect()) as conn:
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
