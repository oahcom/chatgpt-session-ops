from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import threading
import uuid

import pytest

from src.session_ops.authority import (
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
    ("job_status", "outcome_unknown"),
    [("queued", 0), ("running", 0), ("failed", 1)],
)
@pytest.mark.parametrize("terminal_status", ["completed", "cancelled"])
def test_work_item_cannot_finish_while_submit_job_is_queued_or_running(
    tmp_path, job_status, outcome_unknown, terminal_status
):
    client, principal, work_item, conversation_id = _make_runtime(tmp_path)
    result = _submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    authority = SecureWorkItemStore(client.database_path)
    authority.initialize()
    with _db_connection(client._connect()) as conn:
        conn.execute(
            "UPDATE chatgpt_jobs SET status=?,outcome_unknown=? WHERE job_id=?",
            (job_status, outcome_unknown, result["job_id"]),
        )

    with pytest.raises(InvalidTransition, match="submit Job is unresolved"):
        authority.finish_work_item(principal, work_item.work_item_id, terminal_status)

    with _db_connection(client._connect()) as conn:
        assert conn.execute(
            "SELECT status FROM work_items WHERE work_item_id=?", (work_item.work_item_id,)
        ).fetchone()[0] == "active"
        assert conn.execute(
            "SELECT status FROM chatgpt_jobs WHERE job_id=?", (result["job_id"],)
        ).fetchone()[0] == job_status
    client.stop()


@pytest.mark.parametrize(
    ("job_status", "outcome_unknown"),
    [("queued", 0), ("running", 0), ("failed", 1)],
)
def test_work_item_cannot_pause_while_submit_job_is_unresolved(
    tmp_path, job_status, outcome_unknown
):
    client, principal, work_item, conversation_id = _make_runtime(tmp_path)
    result = _submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    authority = SecureWorkItemStore(client.database_path)
    authority.initialize()
    with _db_connection(client._connect()) as conn:
        conn.execute(
            "UPDATE chatgpt_jobs SET status=?,outcome_unknown=? WHERE job_id=?",
            (job_status, outcome_unknown, result["job_id"]),
        )

    with pytest.raises(InvalidTransition, match="submit Job is unresolved"):
        authority.set_status(principal, work_item.work_item_id, "paused")

    with _db_connection(client._connect()) as conn:
        assert conn.execute(
            "SELECT status FROM work_items WHERE work_item_id=?", (work_item.work_item_id,)
        ).fetchone()[0] == "active"
    client.stop()


def test_known_not_submitted_failure_does_not_block_work_item_status_change(tmp_path):
    client, principal, work_item, conversation_id = _make_runtime(tmp_path)
    result = _submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    authority = SecureWorkItemStore(client.database_path)
    authority.initialize()
    with _db_connection(client._connect()) as conn:
        conn.execute(
            "UPDATE chatgpt_jobs SET status='failed',outcome_unknown=0 WHERE job_id=?",
            (result["job_id"],),
        )

    updated = authority.set_status(principal, work_item.work_item_id, "paused")
    assert updated.status == "paused"
    finished = authority.finish_work_item(principal, work_item.work_item_id, "completed")
    assert finished.status == "completed"
    client.stop()


def test_submit_admission_and_finish_serialize_across_sqlite_connections(tmp_path):
    client, principal, work_item, conversation_id = _make_runtime(tmp_path)
    authority = SecureWorkItemStore(client.database_path)
    authority.initialize()
    barrier = threading.Barrier(2)
    outcomes = {}

    def admit():
        barrier.wait(timeout=5)
        try:
            outcomes["submit"] = _submit(
                client, principal, work_item, conversation_id, str(uuid.uuid4())
            )
        except SessionOpsError as exc:
            outcomes["submit_error"] = exc.code

    def finish():
        barrier.wait(timeout=5)
        try:
            outcomes["finish"] = authority.finish_work_item(
                principal, work_item.work_item_id, "completed"
            )
        except InvalidTransition:
            outcomes["finish_blocked"] = True

    threads = [threading.Thread(target=admit), threading.Thread(target=finish)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
        assert not thread.is_alive(), "concurrent WorkItem mutation did not finish"

    with _db_connection(client._connect()) as conn:
        item_status = conn.execute(
            "SELECT status FROM work_items WHERE work_item_id=?", (work_item.work_item_id,)
        ).fetchone()[0]
        jobs = conn.execute(
            "SELECT status FROM chatgpt_jobs WHERE operation='work_item.submit.v1'"
        ).fetchall()

    if "submit" in outcomes:
        assert outcomes.get("finish_blocked") is True
        assert item_status == "active"
        assert [row["status"] for row in jobs] == ["queued"]
    else:
        assert outcomes.get("submit_error") == "CONFLICT"
        assert "finish" in outcomes
        assert item_status == "completed"
        assert jobs == []
    client.stop()


@pytest.mark.parametrize("job_status,outcome_unknown", [("queued", 0), ("running", 0), ("failed", 1)])
def test_orphan_work_item_submit_job_blocks_owner_status_change(
    tmp_path, job_status, outcome_unknown
):
    client, principal, work_item, _conversation_id = _make_runtime(tmp_path)
    authority = SecureWorkItemStore(client.database_path)
    authority.initialize()
    with _db_connection(client._connect()) as conn:
        conn.execute(
            "INSERT INTO chatgpt_jobs(job_id,tenant_id,principal_id,operation,idempotency_key,status,created_at,outcome_unknown) "
            "VALUES(?,?,?,?,?,?,?,?)",
            ("cgj_" + str(uuid.uuid4()), principal.tenant_id, principal.principal_id,
             "work_item.submit.v1", str(uuid.uuid4()), job_status,
             "2026-11-29T00:00:00Z", outcome_unknown),
        )

    with pytest.raises(InvalidTransition, match="submit Job is unresolved"):
        authority.set_status(principal, work_item.work_item_id, "paused")
    client.stop()


def test_orphan_work_item_submit_job_is_scoped_to_tenant_and_principal(tmp_path):
    client, principal, work_item, _conversation_id = _make_runtime(tmp_path)
    authority = SecureWorkItemStore(client.database_path)
    authority.initialize()
    with _db_connection(client._connect()) as conn:
        conn.execute(
            "INSERT INTO chatgpt_jobs(job_id,tenant_id,principal_id,operation,idempotency_key,status,created_at,outcome_unknown) "
            "VALUES(?,?,?,?,?,?,?,?)",
            ("cgj_" + str(uuid.uuid4()), "other_tenant", "other_principal",
             "work_item.submit.v1", str(uuid.uuid4()), "queued",
             "2026-11-29T00:00:00Z", 0),
        )
    updated = authority.set_status(principal, work_item.work_item_id, "paused")
    assert updated.status == "paused"
    client.stop()


def test_prompt_directory_symlink_is_rejected_before_runtime_use(tmp_path):
    accounts = tmp_path / "accounts"
    for account in ("acct1", "acct2"):
        root = accounts / account
        root.mkdir(parents=True)
        (root / "cookies.json").write_text(
            json.dumps([{"name": "session", "value": "x", "domain": ".chatgpt.com"}]),
            encoding="utf-8",
        )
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
