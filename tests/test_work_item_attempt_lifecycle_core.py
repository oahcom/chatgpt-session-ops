from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
import stat
import threading
import time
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
    client, principal, work_item, conversation_id = _make_runtime(tmp_path)
    key = str(uuid.uuid4())
    first = _submit(client, principal, work_item, conversation_id, key)
    with _db_connection(client._connect()) as conn:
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
        _submit(client, principal, work_item, conversation_id, key)
    assert exc.value.code == "CONFLICT"
    client.stop()


def test_job_claim_and_work_item_pause_serialize_across_sqlite_connections(tmp_path):
    client, principal, work_item, conversation_id = _make_runtime(tmp_path)
    result = _submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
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
    with _db_connection(client._connect()) as conn:
        assert conn.execute(
            "SELECT status FROM work_items WHERE work_item_id=?", (work_item.work_item_id,)
        ).fetchone()[0] == "active"
        assert conn.execute(
            "SELECT status FROM chatgpt_jobs WHERE job_id=?", (result["job_id"],)
        ).fetchone()[0] == "running"
    client.stop()


def test_work_item_job_claim_validates_attempt_in_same_transaction(tmp_path):
    client, principal, work_item, conversation_id = _make_runtime(tmp_path)
    intent = _submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))

    claimed = client._claim_job(intent["job_id"])

    assert claimed["status"] == "running"
    assert claimed["_work_item_attempt"]["attempt_id"] == intent["attempt_id"]
    assert claimed["_work_item_attempt"]["_prompt_text"] == "hello"
    client.stop()


def test_work_item_job_claim_fails_closed_on_binding_mismatch_without_send(tmp_path):
    client, principal, work_item, conversation_id = _make_runtime(tmp_path)
    intent = _submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    with _db_connection(client._connect()) as conn:
        prompt_path = conn.execute(
            "SELECT prompt_path FROM chatgpt_jobs WHERE job_id=?", (intent["job_id"],)
        ).fetchone()[0]
        conn.execute(
            "UPDATE chatgpt_jobs SET conversation_id=? WHERE job_id=?",
            (str(uuid.uuid4()), intent["job_id"]),
        )

    assert client._claim_job(intent["job_id"]) is None
    with _db_connection(client._connect()) as conn:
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
    client, principal, work_item, conversation_id = _make_runtime(tmp_path)
    intent = _submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    with _db_connection(client._connect()) as conn:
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
    with _db_connection(restarted._connect()) as conn:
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
    client, principal, work_item, conversation_id = _make_runtime(tmp_path)
    result = _submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    with _db_connection(client._connect()) as conn:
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
    client, principal, work_item, conversation_id = _make_runtime(tmp_path)
    intent = _submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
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
    with _db_connection(client._connect()) as conn:
        receipt = conn.execute(
            "SELECT state,post_started_at FROM chatgpt_work_item_submit_receipts WHERE attempt_id=?",
            (intent["attempt_id"],),
        ).fetchone()
    assert receipt["state"] == "POST_STARTED"
    assert receipt["post_started_at"]
    client.stop()


def test_post_started_checkpoint_rejects_another_attempt_id(tmp_path):
    client, principal, work_item, conversation_id = _make_runtime(tmp_path)
    intent = _submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    client._claim_job(intent["job_id"])

    with pytest.raises(SessionOpsError) as exc:
        client.mark_work_item_submit_post_started(intent["job_id"], "att_" + str(uuid.uuid4()), str(uuid.uuid4()))
    assert exc.value.code == "NOT_FOUND"
    with _db_connection(client._connect()) as conn:
        state = conn.execute(
            "SELECT state FROM chatgpt_work_item_submit_receipts WHERE attempt_id=?",
            (intent["attempt_id"],),
        ).fetchone()[0]
    assert state == "PREPARED"
    client.stop()


def test_post_started_receipt_is_unknown_and_never_reclaimed_or_cleaned(tmp_path):
    client, principal, work_item, conversation_id = _make_runtime(tmp_path)
    intent = _submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    with _db_connection(client._connect()) as conn:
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
    with _db_connection(client._connect()) as conn:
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
    client, principal, work_item, conversation_id = _make_runtime(tmp_path)
    intent = _submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    with _db_connection(client._connect()) as conn:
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
    with _db_connection(client._connect()) as conn:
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
