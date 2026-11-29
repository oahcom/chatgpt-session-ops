from __future__ import annotations

import json
import os
import uuid
from pathlib import Path

import pytest

from src.session_ops.authority import InvalidTransition, Principal, SecureWorkItemStore
from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient, SessionOpsError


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
    return client, principal, work_item, conversation_id


def submit(client, principal, work_item, conversation_id, key, prompt="hello"):
    return client.prepare_work_item_submit_intent(tenant_id=principal.tenant_id, principal_id=principal.principal_id, work_item_id=work_item.work_item_id, conversation_id=conversation_id, prompt=prompt, idempotency_key=key)


def test_attempt_and_job_are_created_atomically_and_bound_to_owner(tmp_path):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    key = str(uuid.uuid4())
    result = submit(client, principal, work_item, conversation_id, key)
    assert result["attempt_id"].startswith("att_")
    assert result["attempt_id"][4:] != key
    assert result["job_id"].startswith("cgj_")
    assert len(result["request_digest"]) == 64
    context = client.work_item_attempt_context(result["job_id"])
    assert context["attempt_id"] == result["attempt_id"]
    assert context["work_item_id"] == work_item.work_item_id
    assert context["work_item_created_at"] == work_item.created_at
    assert context["idempotency_key"] == key
    assert context["account"] == "acct1"
    assert context["_prompt_text"] == "hello"
    with client._connect() as conn:
        assert conn.execute("SELECT count(*) FROM chatgpt_jobs").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM chatgpt_work_item_attempts").fetchone()[0] == 1
        assert conn.execute("SELECT requested_account FROM chatgpt_jobs WHERE job_id=?", (result["job_id"],)).fetchone()[0] == "acct1"
    client.stop()


def test_same_key_replays_same_attempt_and_job(tmp_path):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    key = str(uuid.uuid4())
    first = submit(client, principal, work_item, conversation_id, key)
    second = submit(client, principal, work_item, conversation_id, key)
    assert (second["attempt_id"], second["job_id"]) == (first["attempt_id"], first["job_id"])
    with client._connect() as conn:
        assert conn.execute("SELECT count(*) FROM chatgpt_jobs").fetchone()[0] == 1
    client.stop()


def test_same_key_changed_payload_conflicts(tmp_path):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    key = str(uuid.uuid4())
    submit(client, principal, work_item, conversation_id, key, "first")
    with pytest.raises(SessionOpsError) as exc:
        submit(client, principal, work_item, conversation_id, key, "changed")
    assert exc.value.code == "CONFLICT"
    with client._connect() as conn:
        assert conn.execute("SELECT count(*) FROM chatgpt_jobs").fetchone()[0] == 1
    client.stop()


def test_non_owner_cannot_create_attempt(tmp_path):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    stranger = Principal(tenant_id=principal.tenant_id, principal_id="principal_stranger")
    with pytest.raises(SessionOpsError) as exc:
        submit(client, stranger, work_item, conversation_id, str(uuid.uuid4()))
    assert exc.value.code == "NOT_FOUND"
    with client._connect() as conn:
        assert conn.execute("SELECT count(*) FROM chatgpt_jobs").fetchone()[0] == 0
    client.stop()


def test_worker_fails_closed_for_unfinished_work_item_submit(tmp_path):
    client, _principal, _work_item, _conversation_id = make_runtime(tmp_path)
    with pytest.raises(SessionOpsError) as exc:
        client._run_operation({"operation": "work_item.submit.v1"})
    assert exc.value.code == "WORK_ITEM_SUBMIT_DISABLED"
    client.stop()


def test_attempt_insert_failure_rolls_back_job_and_prompt(tmp_path):
    import sqlite3

    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    with client._connect() as conn:
        conn.execute("""
            CREATE TRIGGER reject_attempt BEFORE INSERT ON chatgpt_work_item_attempts
            BEGIN SELECT RAISE(ABORT, 'test rollback'); END
        """)
    with pytest.raises(sqlite3.IntegrityError):
        submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    with client._connect() as conn:
        assert conn.execute("SELECT count(*) FROM chatgpt_jobs").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM chatgpt_work_item_attempts").fetchone()[0] == 0
    assert list(client.prompt_dir.iterdir()) == []
    client.stop()


def test_attempt_is_immutable_and_worker_fails_closed(tmp_path):
    import sqlite3

    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    result = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    with client._connect() as conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE chatgpt_work_item_attempts SET work_item_id='wi_bad' WHERE attempt_id=?",
                (result["attempt_id"],),
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE chatgpt_work_item_attempts SET account='acct2' WHERE attempt_id=?",
                (result["attempt_id"],),
            )
    with pytest.raises(SessionOpsError) as exc:
        client._run_operation({"operation": "work_item.submit.v1"})
    assert exc.value.code == "WORK_ITEM_SUBMIT_DISABLED"
    client.stop()


def test_attempt_context_rejects_job_binding_drift(tmp_path):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    result = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    with client._connect() as conn:
        conn.execute("UPDATE chatgpt_jobs SET operation='session.send' WHERE job_id=?", (result["job_id"],))
    with pytest.raises(SessionOpsError) as exc:
        client.work_item_attempt_context(result["job_id"])
    assert exc.value.code == "CONFLICT"
    client.stop()


def test_attempt_context_rejects_account_drift_on_both_mutable_sides(tmp_path):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    result = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    with client._connect() as conn:
        conn.execute(
            "UPDATE chatgpt_session_owners SET account='acct2' WHERE conversation_id=?",
            (conversation_id,),
        )
        conn.execute(
            "UPDATE chatgpt_jobs SET requested_account='acct2' WHERE job_id=?",
            (result["job_id"],),
        )
    with pytest.raises(SessionOpsError) as exc:
        client.work_item_attempt_context(result["job_id"])
    assert exc.value.code == "CONFLICT"
    client.stop()


@pytest.mark.parametrize("mutation", ["replace", "delete", "symlink", "invalid_utf8"])
def test_attempt_context_rejects_invalid_prompt_file(tmp_path, mutation):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    result = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    with client._connect() as conn:
        prompt_path = Path(conn.execute(
            "SELECT prompt_path FROM chatgpt_jobs WHERE job_id=?", (result["job_id"],)
        ).fetchone()[0])
    if mutation == "replace":
        prompt_path.write_text("tampered prompt", encoding="utf-8")
    elif mutation == "delete":
        prompt_path.unlink()
    elif mutation == "symlink":
        prompt_path.unlink()
        target = prompt_path.with_suffix(".target")
        target.write_text("hello", encoding="utf-8")
        prompt_path.symlink_to(target)
    else:
        prompt_path.write_bytes(b"\xff\xfe")
    with pytest.raises(SessionOpsError) as exc:
        client.work_item_attempt_context(result["job_id"])
    assert exc.value.code == "CONFLICT"
    client.stop()


@pytest.mark.parametrize("status", ["completed", "cancelled", "paused"])
def test_attempt_context_rejects_non_active_work_item(tmp_path, status):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    result = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    with client._connect() as conn:
        conn.execute(
            "UPDATE work_items SET status=? WHERE work_item_id=?",
            (status, work_item.work_item_id),
        )
    with pytest.raises(SessionOpsError) as exc:
        client.work_item_attempt_context(result["job_id"])
    assert exc.value.code == "CONFLICT"
    client.stop()


def test_idempotent_replay_survives_work_item_completion_and_account_disable(tmp_path):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    key = str(uuid.uuid4())
    first = submit(client, principal, work_item, conversation_id, key)
    with client._connect() as conn:
        conn.execute("UPDATE work_items SET status='completed' WHERE work_item_id=?", (work_item.work_item_id,))
        conn.execute(
            "INSERT OR REPLACE INTO chatgpt_account_health(account,state,reason,updated_at) VALUES(?,?,?,?)",
            ("acct1", "operator_disabled", "test replay", "2026-01-01T00:00:00Z"),
        )
    replay = submit(client, principal, work_item, conversation_id, key)
    assert replay["attempt_id"] == first["attempt_id"]
    assert replay["job_id"] == first["job_id"]
    with pytest.raises(SessionOpsError) as exc:
        client.work_item_attempt_context(first["job_id"])
    assert exc.value.code == "CONFLICT"
    client.stop()


def test_partial_prompt_write_failure_removes_created_file(tmp_path, monkeypatch):
    client, _principal, _work_item, _conversation_id = make_runtime(tmp_path)

    class FailingWriter:
        def __init__(self, fd):
            self.fd = fd
            self.closed = False

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            self.close()

        def write(self, _prompt):
            raise OSError("injected short write")

        def close(self):
            if not self.closed:
                os.close(self.fd)
                self.closed = True

    monkeypatch.setattr(os, "fdopen", lambda fd, *_args, **_kwargs: FailingWriter(fd))
    with pytest.raises(OSError, match="injected short write"):
        client._write_prompt("sensitive partial prompt")

    assert list(client.prompt_dir.iterdir()) == []
    client.stop()


def test_existing_session_job_key_conflicts_with_work_item_submit(tmp_path):
    import hashlib

    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    key = str(uuid.uuid4())
    effective_args = {"account": "auto", "conversation_id": conversation_id, "prompt": "hello"}
    payload_hash = hashlib.sha256(json.dumps(
        {"operation": "session.send", "arguments": effective_args},
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")).hexdigest()
    with client._connect() as conn:
        conn.execute(
            "INSERT INTO chatgpt_jobs(job_id,tenant_id,principal_id,operation,idempotency_key,status,conversation_id,requested_account,created_at,payload_hash) "
            "VALUES(?,?,?,?,?,'failed',?,?,?,?)",
            ("cgj_" + str(uuid.uuid4()), principal.tenant_id, principal.principal_id,
             "session.send", key, conversation_id, "auto", "2026-01-01T00:00:00Z", payload_hash),
        )

    with pytest.raises(SessionOpsError) as exc:
        submit(client, principal, work_item, conversation_id, key)
    assert exc.value.code == "CONFLICT"
    with client._connect() as conn:
        assert conn.execute("SELECT count(*) FROM chatgpt_work_item_attempts").fetchone()[0] == 0
    client.stop()


def test_work_item_attempt_key_conflicts_with_existing_enqueue_operation(tmp_path):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    key = str(uuid.uuid4())
    submit(client, principal, work_item, conversation_id, key)

    with pytest.raises(SessionOpsError) as exc:
        client.enqueue(
            tenant_id=principal.tenant_id,
            principal_id=principal.principal_id,
            operation="session.send",
            arguments={"conversation_id": conversation_id, "prompt": "hello"},
            idempotency_key=key,
        )
    assert exc.value.code == "CONFLICT"
    client.stop()


def test_fdopen_failure_closes_descriptor_and_removes_file(tmp_path, monkeypatch):
    client, _principal, _work_item, _conversation_id = make_runtime(tmp_path)
    opened_fds = []

    def fail_fdopen(fd, *_args, **_kwargs):
        opened_fds.append(fd)
        raise OSError("injected fdopen failure")

    monkeypatch.setattr(os, "fdopen", fail_fdopen)
    with pytest.raises(OSError, match="injected fdopen failure"):
        client._write_prompt("sensitive prompt")

    assert list(client.prompt_dir.iterdir()) == []
    assert len(opened_fds) == 1
    with pytest.raises(OSError):
        os.fstat(opened_fds[0])
    client.stop()


def test_prompt_close_failure_removes_partial_file(tmp_path, monkeypatch):
    client, _principal, _work_item, _conversation_id = make_runtime(tmp_path)

    class CloseFailingWriter:
        def __init__(self, fd):
            self.fd = fd
            self.closed = False

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            self.close()

        def write(self, prompt):
            os.write(self.fd, prompt.encode("utf-8"))

        def close(self):
            if not self.closed:
                os.close(self.fd)
                self.closed = True
            raise OSError("injected close failure")

    monkeypatch.setattr(os, "fdopen", lambda fd, *_args, **_kwargs: CloseFailingWriter(fd))
    with pytest.raises(OSError, match="injected close failure"):
        client._write_prompt("partially persisted sensitive prompt")

    assert list(client.prompt_dir.iterdir()) == []
    client.stop()


@pytest.mark.parametrize("job_status", ["queued", "running"])
@pytest.mark.parametrize("terminal_status", ["completed", "cancelled"])
def test_work_item_cannot_finish_while_submit_job_is_queued_or_running(
    tmp_path, job_status, terminal_status
):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    result = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    authority = SecureWorkItemStore(client.database_path)
    authority.initialize()
    with client._connect() as conn:
        conn.execute("UPDATE chatgpt_jobs SET status=? WHERE job_id=?", (job_status, result["job_id"]))

    with pytest.raises(InvalidTransition, match="submit Job is queued or running"):
        authority.finish_work_item(principal, work_item.work_item_id, terminal_status)

    with client._connect() as conn:
        assert conn.execute(
            "SELECT status FROM work_items WHERE work_item_id=?", (work_item.work_item_id,)
        ).fetchone()[0] == "active"
        assert conn.execute(
            "SELECT status FROM chatgpt_jobs WHERE job_id=?", (result["job_id"],)
        ).fetchone()[0] == job_status
    client.stop()


@pytest.mark.parametrize("job_status", ["queued", "running"])
def test_work_item_cannot_pause_while_submit_job_is_queued_or_running(tmp_path, job_status):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    result = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    authority = SecureWorkItemStore(client.database_path)
    authority.initialize()
    with client._connect() as conn:
        conn.execute("UPDATE chatgpt_jobs SET status=? WHERE job_id=?", (job_status, result["job_id"]))

    with pytest.raises(InvalidTransition, match="status cannot change while a submit Job"):
        authority.set_status(principal, work_item.work_item_id, "paused")

    with client._connect() as conn:
        assert conn.execute(
            "SELECT status FROM work_items WHERE work_item_id=?", (work_item.work_item_id,)
        ).fetchone()[0] == "active"
    client.stop()
