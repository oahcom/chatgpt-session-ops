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


def test_direct_client_connection_context_closes_handle_on_exit(tmp_path):
    client, _principal, _work_item, _conversation_id = make_runtime(tmp_path)
    conn = client._connect()
    try:
        with conn:
            conn.execute("SELECT 1").fetchone()
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            conn.execute("SELECT 1")
    finally:
        client.stop()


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


def test_directclient_closes_read_only_sqlite_connections(tmp_path):
    if not Path("/proc/self/fd").is_dir():
        pytest.skip("file-descriptor accounting requires procfs")
    client, _principal, _work_item, _conversation_id = make_runtime(tmp_path)
    try:
        before = len(os.listdir("/proc/self/fd"))
        for _ in range(100):
            assert client._account_health("acct1") == ("active", "")
        after = len(os.listdir("/proc/self/fd"))
        assert after <= before + 1
    finally:
        client.stop()


def test_mcp_work_item_submit_reaches_real_direct_client_worker_admission(tmp_path, monkeypatch):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    authority = SecureWorkItemStore(client.database_path)
    authority.initialize()
    scheduled = []

    def capture_submit(fn, job_id):
        assert fn == client._execute_job
        with db_connection(client._connect()) as conn:
            job = conn.execute(
                "SELECT status,operation FROM chatgpt_jobs WHERE job_id=?", (job_id,)
            ).fetchone()
            receipt = conn.execute(
                "SELECT state FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
                (job_id,),
            ).fetchone()
        assert job["status"] == "queued"
        assert job["operation"] == "work_item.submit.v1"
        assert receipt["state"] == "PREPARED"
        scheduled.append(job_id)

    monkeypatch.setattr(client._executor, "submit", capture_submit)
    service = MCPToolService(authority, session_ops=client, work_item_submit_enabled=True)
    auth = AuthContext(
        principal=principal,
        scopes=("session_ops.work_item.write", "session_ops.chatgpt.session.write"),
        issuer="https://identity.example.test/realms/test",
        subject=principal.principal_id,
        realm_namespace="test",
    )
    try:
        result = service.dispatch(
            "work_item.submit",
            {
                "work_item_id": work_item.work_item_id,
                "session_id": conversation_id,
                "prompt": "execute the assigned task",
                "idempotency_key": str(uuid.uuid4()),
            },
            auth,
            request_id="work-item-submit-integration",
        )
        assert result["ok"] is True
        assert result["data"]["operation"] == "work_item.submit.v1"
        assert result["data"]["status"] == "queued"
        assert result["data"]["scheduled"] is True
        assert result["data"]["conversation_id"] == conversation_id
        assert result["data"]["job_id"] == scheduled[0]
        assert result["data"]["attempt_id"].startswith("att_")
        assert "prompt" not in result["data"]
    finally:
        client.stop()


def test_new_work_item_intent_is_scheduled_only_after_durable_commit(tmp_path):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    scheduled = []

    def capture_submit(fn, job_id):
        assert fn == client._execute_job
        with db_connection(client._connect()) as conn:
            job = conn.execute(
                "SELECT status,operation FROM chatgpt_jobs WHERE job_id=?", (job_id,)
            ).fetchone()
            receipt = conn.execute(
                "SELECT state FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
                (job_id,),
            ).fetchone()
        assert job["status"] == "queued"
        assert job["operation"] == "work_item.submit.v1"
        assert receipt["state"] == "PREPARED"
        scheduled.append(job_id)

    key = str(uuid.uuid4())
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(client._executor, "submit", capture_submit)
        result = client.prepare_work_item_submit_intent(
            tenant_id=principal.tenant_id, principal_id=principal.principal_id,
            work_item_id=work_item.work_item_id, conversation_id=conversation_id,
            prompt="hello", idempotency_key=key, dispatch=True,
        )

    assert result["scheduled"] is True
    assert scheduled == [result["job_id"]]
    client.stop()


def test_executor_shutdown_race_keeps_committed_work_item_job_queued(tmp_path):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    key = str(uuid.uuid4())
    with pytest.MonkeyPatch.context() as mp:
        def reject_submit(*_args, **_kwargs):
            raise RuntimeError("cannot schedule new futures after shutdown")
        mp.setattr(client._executor, "submit", reject_submit)
        result = client.prepare_work_item_submit_intent(
            tenant_id=principal.tenant_id, principal_id=principal.principal_id,
            work_item_id=work_item.work_item_id, conversation_id=conversation_id,
            prompt="hello", idempotency_key=key, dispatch=True,
        )
    assert result["status"] == "queued"
    assert result["scheduled"] is False
    with db_connection(client._connect()) as conn:
        row = conn.execute(
            "SELECT status FROM chatgpt_jobs WHERE job_id=?", (result["job_id"],)
        ).fetchone()
    assert row["status"] == "queued"
    client.stop()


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
    with db_connection(client._connect()) as conn:
        assert conn.execute("SELECT count(*) FROM chatgpt_jobs").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM chatgpt_work_item_attempts").fetchone()[0] == 1
        assert conn.execute("SELECT requested_account FROM chatgpt_jobs WHERE job_id=?", (result["job_id"],)).fetchone()[0] == "acct1"
    client.stop()


@pytest.mark.parametrize("receipt_state", ["POST_STARTED", "EVIDENCE_DURABLE", "OUTCOME_UNKNOWN"])
def test_new_idempotency_key_cannot_bypass_unresolved_attempt(tmp_path, receipt_state):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    try:
        first = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
        row = client._claim_job(first["job_id"])
        assert row is not None
        client.mark_work_item_submit_post_started(first["job_id"], first["attempt_id"], str(uuid.uuid4()))
        if receipt_state == "EVIDENCE_DURABLE":
            api, evidence = make_durable_evidence(client, first, work_item, conversation_id)
            client.mark_work_item_submit_submitted(
                first["job_id"], first["attempt_id"], evidence["user_message_id"], 200
            )
            client.persist_work_item_submit_evidence(
                first["job_id"], first["attempt_id"], api, evidence
            )
        elif receipt_state == "OUTCOME_UNKNOWN":
            client._record_job_failure(first["job_id"], "OUTCOME_UNKNOWN", unknown=True)
        with pytest.raises(SessionOpsError, match="unresolved submit Attempt") as exc:
            submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
        assert exc.value.code == "CONFLICT"
    finally:
        client.stop()


def test_same_key_replays_same_attempt_and_job(tmp_path):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    key = str(uuid.uuid4())
    first = submit(client, principal, work_item, conversation_id, key)
    second = submit(client, principal, work_item, conversation_id, key)
    assert (second["attempt_id"], second["job_id"]) == (first["attempt_id"], first["job_id"])
    with db_connection(client._connect()) as conn:
        assert conn.execute("SELECT count(*) FROM chatgpt_jobs").fetchone()[0] == 1
    client.stop()


def test_same_key_changed_payload_conflicts(tmp_path):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    key = str(uuid.uuid4())
    submit(client, principal, work_item, conversation_id, key, "first")
    with pytest.raises(SessionOpsError) as exc:
        submit(client, principal, work_item, conversation_id, key, "changed")
    assert exc.value.code == "CONFLICT"
    with db_connection(client._connect()) as conn:
        assert conn.execute("SELECT count(*) FROM chatgpt_jobs").fetchone()[0] == 1
    client.stop()


def test_non_owner_cannot_create_attempt(tmp_path):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    stranger = Principal(tenant_id=principal.tenant_id, principal_id="principal_stranger")
    with pytest.raises(SessionOpsError) as exc:
        submit(client, stranger, work_item, conversation_id, str(uuid.uuid4()))
    assert exc.value.code == "NOT_FOUND"
    with db_connection(client._connect()) as conn:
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
    with db_connection(client._connect()) as conn:
        conn.execute("""
            CREATE TRIGGER reject_attempt BEFORE INSERT ON chatgpt_work_item_attempts
            BEGIN SELECT RAISE(ABORT, 'test rollback'); END
        """)
    with pytest.raises(sqlite3.IntegrityError):
        submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    with db_connection(client._connect()) as conn:
        assert conn.execute("SELECT count(*) FROM chatgpt_jobs").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM chatgpt_work_item_attempts").fetchone()[0] == 0
    assert list(client.prompt_dir.iterdir()) == []
    client.stop()


def test_attempt_is_immutable_and_worker_fails_closed(tmp_path):
    import sqlite3

    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    result = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    with db_connection(client._connect()) as conn:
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
    with db_connection(client._connect()) as conn:
        conn.execute("UPDATE chatgpt_jobs SET operation='session.send' WHERE job_id=?", (result["job_id"],))
    with pytest.raises(SessionOpsError) as exc:
        client.work_item_attempt_context(result["job_id"])
    assert exc.value.code == "CONFLICT"
    client.stop()


@pytest.mark.parametrize("drift_side", ["owner", "job", "both"])
def test_attempt_context_rejects_account_drift_on_each_mutable_side(tmp_path, drift_side):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    result = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    with db_connection(client._connect()) as conn:
        if drift_side in ("owner", "both"):
            conn.execute(
                "UPDATE chatgpt_session_owners SET account='acct2' WHERE conversation_id=?",
                (conversation_id,),
            )
        if drift_side in ("job", "both"):
            conn.execute(
                "UPDATE chatgpt_jobs SET requested_account='acct2' WHERE job_id=?",
                (result["job_id"],),
            )
    with pytest.raises(SessionOpsError) as exc:
        client.work_item_attempt_context(result["job_id"])
    assert exc.value.code == "CONFLICT"
    client.stop()


@pytest.mark.parametrize(
    "mutation", ["replace", "delete", "symlink", "invalid_utf8", "bad_filename"]
)
def test_attempt_context_rejects_invalid_prompt_file(tmp_path, mutation):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    result = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    with db_connection(client._connect()) as conn:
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
    elif mutation == "bad_filename":
        with db_connection(client._connect()) as conn:
            conn.execute(
                "UPDATE chatgpt_jobs SET prompt_path=? WHERE job_id=?",
                (str(client.prompt_dir / ("a" * 32 + "Xtxt")), result["job_id"]),
            )
    else:
        prompt_path.write_bytes(b"\xff\xfe")
    with pytest.raises(SessionOpsError) as exc:
        client.work_item_attempt_context(result["job_id"])
    assert exc.value.code == "CONFLICT"
    client.stop()


def test_claim_rejects_invalid_prompt_as_known_not_submitted(tmp_path):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    result = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    with db_connection(client._connect()) as conn:
        prompt_path = Path(conn.execute(
            "SELECT prompt_path FROM chatgpt_jobs WHERE job_id=?", (result["job_id"],)
        ).fetchone()[0])
    prompt_path.unlink()

    assert client._claim_job(result["job_id"]) is None
    with db_connection(client._connect()) as conn:
        job = conn.execute(
            "SELECT status, outcome_unknown, error_json, prompt_path "
            "FROM chatgpt_jobs WHERE job_id=?", (result["job_id"],)
        ).fetchone()
    assert job["status"] == "failed"
    assert job["outcome_unknown"] == 0
    assert json.loads(job["error_json"])["code"] == "CONFLICT"
    assert job["prompt_path"] is None
    client.stop()


def test_invalid_attempt_path_never_deletes_file_outside_private_prompt_dir(tmp_path):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    result = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    outside_file = tmp_path / "preserve-this-file.txt"
    outside_file.write_text("user data must survive", encoding="utf-8")
    with db_connection(client._connect()) as conn:
        conn.execute(
            "UPDATE chatgpt_jobs SET prompt_path=? WHERE job_id=?",
            (str(outside_file), result["job_id"]),
        )

    assert client._claim_job(result["job_id"]) is None
    assert outside_file.read_text(encoding="utf-8") == "user data must survive"
    with db_connection(client._connect()) as conn:
        job = conn.execute(
            "SELECT status, outcome_unknown, prompt_path FROM chatgpt_jobs WHERE job_id=?",
            (result["job_id"],),
        ).fetchone()
    assert job["status"] == "failed"
    assert job["outcome_unknown"] == 0
    assert job["prompt_path"] is None
    client.stop()


def test_post_started_marker_is_single_use_even_if_session_binding_changes(tmp_path):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    result = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    claimed = client._claim_job(result["job_id"])
    assert claimed is not None
    marker = client.mark_work_item_submit_post_started(
        result["job_id"], result["attempt_id"], str(uuid.uuid4())
    )
    assert marker["state"] == "POST_STARTED"

    with db_connection(client._connect()) as conn:
        conn.execute(
            "UPDATE chatgpt_session_owners SET account='acct2' WHERE conversation_id=?",
            (conversation_id,),
        )

    with pytest.raises(SessionOpsError) as exc:
        client.mark_work_item_submit_post_started(result["job_id"], result["attempt_id"], str(uuid.uuid4()))
    assert exc.value.code == "OUTCOME_UNKNOWN"
    with db_connection(client._connect()) as conn:
        receipt = conn.execute(
            "SELECT state FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
            (result["job_id"],),
        ).fetchone()
    assert receipt["state"] == "POST_STARTED"
    client.stop()


def test_prompt_cleanup_refuses_symlinked_prompt_directory(tmp_path):
    client, _principal, _work_item, _conversation_id = make_runtime(tmp_path)
    outside = tmp_path / "outside-prompts"
    outside.mkdir(mode=0o700)
    target = outside / ("a" * 32 + ".txt")
    target.write_text("must survive", encoding="utf-8")
    original = tmp_path / "original-prompts"
    client.prompt_dir.rename(original)
    client.prompt_dir.symlink_to(outside, target_is_directory=True)

    assert client._cleanup_prompt_file(str(client.prompt_dir / target.name)) is False

    assert target.read_text(encoding="utf-8") == "must survive"
    client.stop()


@pytest.mark.parametrize("status", ["completed", "cancelled", "paused"])
def test_attempt_context_rejects_non_active_work_item(tmp_path, status):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    result = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    with db_connection(client._connect()) as conn:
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
    with db_connection(client._connect()) as conn:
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
    with db_connection(client._connect()) as conn:
        conn.execute(
            "INSERT INTO chatgpt_jobs(job_id,tenant_id,principal_id,operation,idempotency_key,status,conversation_id,requested_account,created_at,payload_hash) "
            "VALUES(?,?,?,?,?,'failed',?,?,?,?)",
            ("cgj_" + str(uuid.uuid4()), principal.tenant_id, principal.principal_id,
             "session.send", key, conversation_id, "auto", "2026-01-01T00:00:00Z", payload_hash),
        )

    with pytest.raises(SessionOpsError) as exc:
        submit(client, principal, work_item, conversation_id, key)
    assert exc.value.code == "CONFLICT"
    with db_connection(client._connect()) as conn:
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


@pytest.mark.parametrize(
    ("job_status", "outcome_unknown"),
    [("queued", 0), ("running", 0), ("failed", 1)],
)
@pytest.mark.parametrize("terminal_status", ["completed", "cancelled"])
def test_work_item_cannot_finish_while_submit_job_is_queued_or_running(
    tmp_path, job_status, outcome_unknown, terminal_status
):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    result = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    authority = SecureWorkItemStore(client.database_path)
    authority.initialize()
    with db_connection(client._connect()) as conn:
        conn.execute(
            "UPDATE chatgpt_jobs SET status=?,outcome_unknown=? WHERE job_id=?",
            (job_status, outcome_unknown, result["job_id"]),
        )

    with pytest.raises(InvalidTransition, match="submit Job is unresolved"):
        authority.finish_work_item(principal, work_item.work_item_id, terminal_status)

    with db_connection(client._connect()) as conn:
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
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    result = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    authority = SecureWorkItemStore(client.database_path)
    authority.initialize()
    with db_connection(client._connect()) as conn:
        conn.execute(
            "UPDATE chatgpt_jobs SET status=?,outcome_unknown=? WHERE job_id=?",
            (job_status, outcome_unknown, result["job_id"]),
        )

    with pytest.raises(InvalidTransition, match="submit Job is unresolved"):
        authority.set_status(principal, work_item.work_item_id, "paused")

    with db_connection(client._connect()) as conn:
        assert conn.execute(
            "SELECT status FROM work_items WHERE work_item_id=?", (work_item.work_item_id,)
        ).fetchone()[0] == "active"
    client.stop()


def test_known_not_submitted_failure_does_not_block_work_item_status_change(tmp_path):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    result = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    authority = SecureWorkItemStore(client.database_path)
    authority.initialize()
    with db_connection(client._connect()) as conn:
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
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    authority = SecureWorkItemStore(client.database_path)
    authority.initialize()
    barrier = threading.Barrier(2)
    outcomes = {}

    def admit():
        barrier.wait(timeout=5)
        try:
            outcomes["submit"] = submit(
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

    with db_connection(client._connect()) as conn:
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
    client, principal, work_item, _conversation_id = make_runtime(tmp_path)
    authority = SecureWorkItemStore(client.database_path)
    authority.initialize()
    with db_connection(client._connect()) as conn:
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
    client, principal, work_item, _conversation_id = make_runtime(tmp_path)
    authority = SecureWorkItemStore(client.database_path)
    authority.initialize()
    with db_connection(client._connect()) as conn:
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


def test_restart_reconciles_accepted_work_item_without_reposting(tmp_path, monkeypatch):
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
    try:
        with db_connection(restarted._connect()) as conn:
            job = conn.execute(
                "SELECT status,outcome_unknown FROM chatgpt_jobs WHERE job_id=?",
                (intent["job_id"],),
            ).fetchone()
            receipt = conn.execute(
                "SELECT state,user_message_id,submitted_at,http_status "
                "FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
                (intent["job_id"],),
            ).fetchone()
        assert job["status"] == "queued"
        assert job["outcome_unknown"] == 0
        assert receipt["state"] == "POST_STARTED"
        assert receipt["user_message_id"] == user_message_id
        assert receipt["submitted_at"]
        assert receipt["http_status"] == 200

        row = restarted._claim_job(intent["job_id"])
        assert row is not None
        api, evidence = make_durable_evidence(
            restarted, intent, work_item, conversation_id
        )

        class FakeSession:
            def close(self):
                pass

        api.session = FakeSession()
        api.account = "acct1"
        calls = []

        def reconcile(*args):
            calls.append(("GET_RECONCILE", args[7], args[8]))
            return evidence

        def forbidden_post(*_args, **_kwargs):
            calls.append(("POST",))
            raise AssertionError("accepted Attempt must never issue another POST")

        monkeypatch.setattr(restarted._cli, "ChatGPTAPI", lambda account: api)
        monkeypatch.setattr(restarted._cli, "reconcile_work_item_submit", reconcile, raising=False)
        monkeypatch.setattr(restarted._cli, "execute_work_item_submit", forbidden_post)
        restarted._run_work_item_submit(row)

        assert calls == [("GET_RECONCILE", user_message_id, 200)]
        with db_connection(restarted._connect()) as conn:
            job = conn.execute(
                "SELECT status,outcome_unknown FROM chatgpt_jobs WHERE job_id=?",
                (intent["job_id"],),
            ).fetchone()
            receipt = conn.execute(
                "SELECT state FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
                (intent["job_id"],),
            ).fetchone()
        assert job["status"] == "succeeded"
        assert job["outcome_unknown"] == 0
        assert receipt["state"] == "FINALIZED"
    finally:
        restarted.stop()


def test_collector_error_after_http_acceptance_switches_to_get_reconciliation(tmp_path, monkeypatch):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    intent = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    row = client._claim_job(intent["job_id"])
    assert row is not None

    class FakeSession:
        def close(self):
            pass

    api = type("FakeAPI", (), {
        "session": FakeSession(),
        "base_dir": str(client.runtime_dir / "accounts" / "acct1"),
        "account": "acct1",
    })()
    monkeypatch.setattr(client._cli, "ChatGPTAPI", lambda account: api)
    user_message_id = str(uuid.uuid4())
    calls = []

    def fake_execute(*_args, before_post=None, on_submitted=None, **_kwargs):
        calls.append("EXECUTE_POST")
        before_post(user_message_id)
        on_submitted(user_message_id, 200, {})
        raise client._cli.WorkItemSubmitEvidenceError(
            "OUTCOME_UNKNOWN", "SSE collector ended after accepted response headers", True
        )

    def fake_reconcile(*_args):
        calls.append("GET_RECONCILE")
        _fake_api, evidence = make_durable_evidence(
            client, intent, work_item, conversation_id
        )
        return evidence

    monkeypatch.setattr(client._cli, "execute_work_item_submit", fake_execute)
    monkeypatch.setattr(client._cli, "reconcile_work_item_submit", fake_reconcile, raising=False)
    client._run_work_item_submit(row)

    assert calls == ["EXECUTE_POST", "GET_RECONCILE"]
    with db_connection(client._connect()) as conn:
        job = conn.execute(
            "SELECT status,outcome_unknown FROM chatgpt_jobs WHERE job_id=?",
            (intent["job_id"],),
        ).fetchone()
        receipt = conn.execute(
            "SELECT state,user_message_id,submitted_at,http_status "
            "FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
            (intent["job_id"],),
        ).fetchone()
    assert job["status"] == "succeeded"
    assert job["outcome_unknown"] == 0
    assert receipt["state"] == "FINALIZED"
    assert receipt["user_message_id"] == user_message_id
    assert receipt["submitted_at"]
    assert receipt["http_status"] == 200
    client.stop()


def test_restart_retries_accepted_reconciliation_after_prior_unknown_failure(tmp_path, monkeypatch):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    intent = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    user_message_id = str(uuid.uuid4())

    def fail_after_accepted_post(row):
        client.mark_work_item_submit_post_started(
            intent["job_id"], intent["attempt_id"], user_message_id
        )
        client.mark_work_item_submit_submitted(
            intent["job_id"], intent["attempt_id"], user_message_id, 200
        )
        raise SessionOpsError("OUTCOME_UNKNOWN", "simulated accepted collector failure")

    monkeypatch.setattr(client, "_run_work_item_submit", fail_after_accepted_post)
    client._execute_job(intent["job_id"])
    with db_connection(client._connect()) as conn:
        failed_job = conn.execute(
            "SELECT status,outcome_unknown,prompt_path FROM chatgpt_jobs WHERE job_id=?",
            (intent["job_id"],),
        ).fetchone()
    assert failed_job["status"] == "failed"
    assert failed_job["outcome_unknown"] == 1
    assert failed_job["prompt_path"]
    assert Path(failed_job["prompt_path"]).is_file(), "accepted recovery must retain its exact prompt file"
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
    try:
        with db_connection(restarted._connect()) as conn:
            job = conn.execute(
                "SELECT status,outcome_unknown FROM chatgpt_jobs WHERE job_id=?",
                (intent["job_id"],),
            ).fetchone()
            receipt = conn.execute(
                "SELECT state,user_message_id,submitted_at,http_status "
                "FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
                (intent["job_id"],),
            ).fetchone()
        assert job["status"] == "queued"
        assert job["outcome_unknown"] == 0
        assert receipt["state"] == "OUTCOME_UNKNOWN"
        assert receipt["user_message_id"] == user_message_id
        assert receipt["submitted_at"]
        assert receipt["http_status"] == 200

        row = restarted._claim_job(intent["job_id"])
        assert row is not None
        api, evidence = make_durable_evidence(
            restarted, intent, work_item, conversation_id
        )

        class FakeSession:
            def close(self):
                pass

        api.session = FakeSession()
        api.account = "acct1"
        calls = []

        def reconcile(*args):
            calls.append(("GET_RECONCILE", args[7], args[8]))
            return evidence

        def forbidden_post(*_args, **_kwargs):
            calls.append(("POST",))
            raise AssertionError("accepted Attempt must never issue another POST")

        monkeypatch.setattr(restarted._cli, "ChatGPTAPI", lambda account: api)
        monkeypatch.setattr(restarted._cli, "reconcile_work_item_submit", reconcile, raising=False)
        monkeypatch.setattr(restarted._cli, "execute_work_item_submit", forbidden_post)
        restarted._run_work_item_submit(row)

        assert calls == [("GET_RECONCILE", user_message_id, 200)]
        with db_connection(restarted._connect()) as conn:
            job = conn.execute(
                "SELECT status,outcome_unknown FROM chatgpt_jobs WHERE job_id=?",
                (intent["job_id"],),
            ).fetchone()
            receipt = conn.execute(
                "SELECT state FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
                (intent["job_id"],),
            ).fetchone()
        assert job["status"] == "succeeded"
        assert job["outcome_unknown"] == 0
        assert receipt["state"] == "FINALIZED"
    finally:
        restarted.stop()


def test_same_key_replay_retries_accepted_reconciliation_after_incomplete_get_without_post(
    tmp_path, monkeypatch
):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    idempotency_key = str(uuid.uuid4())
    intent = submit(client, principal, work_item, conversation_id, idempotency_key)
    assert client._claim_job(intent["job_id"]) is not None

    user_message_id = str(uuid.uuid4())
    client.mark_work_item_submit_post_started(
        intent["job_id"], intent["attempt_id"], user_message_id
    )
    client.mark_work_item_submit_submitted(
        intent["job_id"], intent["attempt_id"], user_message_id, 200
    )
    client._record_job_failure(intent["job_id"], "OUTCOME_UNKNOWN", unknown=True)

    scheduled = []
    monkeypatch.setattr(
        client, "_dispatch_queued_work_item_job",
        lambda job_id: scheduled.append(job_id) or True,
    )

    def replay_same_key():
        return client.prepare_work_item_submit_intent(
            tenant_id=principal.tenant_id,
            principal_id=principal.principal_id,
            work_item_id=work_item.work_item_id,
            conversation_id=conversation_id,
            prompt="hello",
            idempotency_key=idempotency_key,
            dispatch=True,
        )

    first_replay = replay_same_key()
    assert first_replay["status"] == "queued"
    assert first_replay["scheduled"] is True
    row = client._claim_job(intent["job_id"])
    assert row is not None

    class FakeSession:
        def close(self):
            pass

    api1 = type("FakeAPI", (), {"session": FakeSession(), "account": "acct1"})()
    calls = []

    def incomplete_get(*_args):
        calls.append("GET")
        raise client._cli.WorkItemSubmitEvidenceError(
            "OUTCOME_UNKNOWN", "GET mapping is incomplete", True
        )

    def forbidden_post(*_args, **_kwargs):
        calls.append("POST")
        raise AssertionError("accepted checkpoint must never issue another POST")

    monkeypatch.setattr(client._cli, "ChatGPTAPI", lambda account: api1)
    monkeypatch.setattr(
        client._cli, "reconcile_work_item_submit", incomplete_get, raising=False
    )
    monkeypatch.setattr(client._cli, "execute_work_item_submit", forbidden_post)
    with pytest.raises(SessionOpsError) as exc:
        client._run_work_item_submit(row)
    assert exc.value.code == "OUTCOME_UNKNOWN"
    client._record_job_failure(intent["job_id"], exc.value.code, unknown=True)

    second_replay = replay_same_key()
    assert second_replay["status"] == "queued"
    assert second_replay["scheduled"] is True
    row = client._claim_job(intent["job_id"])
    assert row is not None

    api2, evidence = make_durable_evidence(
        client, intent, work_item, conversation_id
    )
    api2.account = "acct1"
    api2.session = FakeSession()

    def terminal_get(*_args):
        calls.append("GET")
        return evidence

    monkeypatch.setattr(client._cli, "ChatGPTAPI", lambda account: api2)
    monkeypatch.setattr(
        client._cli, "reconcile_work_item_submit", terminal_get, raising=False
    )
    client._run_work_item_submit(row)

    assert calls == ["GET", "GET"]
    assert scheduled == [intent["job_id"], intent["job_id"]]
    with db_connection(client._connect()) as conn:
        job = conn.execute(
            "SELECT status,outcome_unknown FROM chatgpt_jobs WHERE job_id=?",
            (intent["job_id"],),
        ).fetchone()
        receipt = conn.execute(
            "SELECT state,user_message_id,submitted_at,http_status "
            "FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
            (intent["job_id"],),
        ).fetchone()
    assert job["status"] == "succeeded"
    assert job["outcome_unknown"] == 0
    assert receipt["state"] == "FINALIZED"
    assert receipt["user_message_id"] == user_message_id
    assert receipt["submitted_at"]
    assert receipt["http_status"] == 200
    client.stop()


def test_restart_recovers_evidence_durable_job_by_finalization_only(tmp_path):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    result, _api, _evidence = prepare_durable_evidence(client, principal, work_item, conversation_id)
    client.stop()

    restarted = ChatGPTDirectClient(
        tmp_path / "work-items.sqlite3",
        repository_root=Path(__file__).resolve().parents[1],
        accounts_dir=tmp_path / "accounts",
        runtime_dir=tmp_path / "runtime",
    )
    restarted._executor.shutdown(wait=True)
    with db_connection(restarted._connect()) as conn:
        job = conn.execute(
            "SELECT status,result_json,outcome_unknown FROM chatgpt_jobs WHERE job_id=?",
            (result["job_id"],),
        ).fetchone()
        receipt = conn.execute(
            "SELECT state FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
            (result["job_id"],),
        ).fetchone()
        links = conn.execute(
            "SELECT count(*) FROM session_links WHERE session_id=? AND unlinked_at IS NULL",
            (conversation_id,),
        ).fetchone()[0]
    assert job["status"] == "succeeded"
    assert job["outcome_unknown"] == 0
    assert json.loads(job["result_json"])["attempt_id"] == result["attempt_id"]
    assert receipt["state"] == "FINALIZED"
    assert links == 1
    restarted.stop()


def test_receipt_session_link_migration_backfills_only_unambiguous_history(tmp_path):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    intent = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    with db_connection(client._connect()) as conn:
        link_id = conn.execute(
            "SELECT link_id FROM session_links WHERE session_id=? AND work_item_id=? AND unlinked_at IS NULL",
            (conversation_id, work_item.work_item_id),
        ).fetchone()["link_id"]
        conn.execute("UPDATE chatgpt_jobs SET status='failed',error_json=? WHERE job_id=?",
                     (json.dumps({"code": "test_hold"}), intent["job_id"]))
        conn.execute("DROP TRIGGER trg_work_item_submit_receipt_identity_immutable")
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("ALTER TABLE chatgpt_work_item_submit_receipts DROP COLUMN session_link_id")
    client.stop()

    restarted = ChatGPTDirectClient(
        tmp_path / "work-items.sqlite3",
        repository_root=Path(__file__).resolve().parents[1],
        accounts_dir=tmp_path / "accounts",
        runtime_dir=tmp_path / "runtime",
    )
    context = restarted.work_item_attempt_context(intent["job_id"])
    assert context["session_link_id"] == link_id
    restarted.stop()


def test_receipt_session_link_migration_does_not_guess_ambiguous_history(tmp_path):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    idempotency_key = str(uuid.uuid4())
    intent = submit(client, principal, work_item, conversation_id, idempotency_key)
    with db_connection(client._connect()) as conn:
        conn.execute(
            "INSERT INTO session_links(link_id,session_id,work_item_id,linked_at,unlinked_at) VALUES(?,?,?,?,?)",
            ("sl_" + str(uuid.uuid4()), conversation_id, work_item.work_item_id,
             "2025-01-01T00:00:00Z", "2025-01-02T00:00:00Z"),
        )
        conn.execute("UPDATE chatgpt_jobs SET status='failed',error_json=? WHERE job_id=?",
                     (json.dumps({"code": "test_hold"}), intent["job_id"]))
        conn.execute("DROP TRIGGER trg_work_item_submit_receipt_identity_immutable")
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("ALTER TABLE chatgpt_work_item_submit_receipts DROP COLUMN session_link_id")
    client.stop()

    restarted = ChatGPTDirectClient(
        tmp_path / "work-items.sqlite3",
        repository_root=Path(__file__).resolve().parents[1],
        accounts_dir=tmp_path / "accounts",
        runtime_dir=tmp_path / "runtime",
    )
    with db_connection(restarted._connect()) as conn:
        value = conn.execute(
            "SELECT session_link_id FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
            (intent["job_id"],),
        ).fetchone()[0]
    assert value is None
    with pytest.raises(SessionOpsError, match="receipt is missing or inconsistent"):
        restarted.work_item_attempt_context(intent["job_id"])
    with db_connection(restarted._connect()) as conn:
        before = (
            conn.execute("SELECT count(*) FROM chatgpt_jobs").fetchone()[0],
            conn.execute("SELECT count(*) FROM chatgpt_work_item_submit_receipts").fetchone()[0],
        )
    with pytest.raises(SessionOpsError, match="immutable WorkItem Attempt"):
        submit(restarted, principal, work_item, conversation_id, idempotency_key)
    with db_connection(restarted._connect()) as conn:
        after = (
            conn.execute("SELECT count(*) FROM chatgpt_jobs").fetchone()[0],
            conn.execute("SELECT count(*) FROM chatgpt_work_item_submit_receipts").fetchone()[0],
        )
    assert after == before

    authority = SecureWorkItemStore(restarted.database_path)
    authority.initialize()
    with db_connection(restarted._connect()) as conn:
        before_finalization = (
            conn.execute("SELECT status,error_json,outcome_unknown FROM chatgpt_jobs WHERE job_id=?", (intent["job_id"],)).fetchone(),
            conn.execute("SELECT state FROM chatgpt_work_item_submit_receipts WHERE job_id=?", (intent["job_id"],)).fetchone(),
        )
    with pytest.raises(AuthorityError, match="identity mismatch"):
        authority.finalize_work_item_submit(principal, intent["job_id"], intent["attempt_id"])
    with db_connection(restarted._connect()) as conn:
        after_finalization = (
            conn.execute("SELECT status,error_json,outcome_unknown FROM chatgpt_jobs WHERE job_id=?", (intent["job_id"],)).fetchone(),
            conn.execute("SELECT state FROM chatgpt_work_item_submit_receipts WHERE job_id=?", (intent["job_id"],)).fetchone(),
        )
    assert tuple(before_finalization[0]) == tuple(after_finalization[0])
    assert tuple(before_finalization[1]) == tuple(after_finalization[1])
    restarted.stop()


def test_directclient_work_item_path_runs_cli_checkpoint_receipt_and_atomic_finalizer(tmp_path, monkeypatch):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    intent = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    api, evidence = make_durable_evidence(client, intent, work_item, conversation_id)
    checkpoints = []

    class FakeSession:
        def close(self):
            checkpoints.append("closed")

    api.session = FakeSession()
    monkeypatch.setattr(client._cli, "ChatGPTAPI", lambda account: api)

    def fake_execute(*args, before_post=None, on_submitted=None, **kwargs):
        assert args[1] == intent["attempt_id"]
        assert args[2] == work_item.work_item_id
        assert args[3] == conversation_id
        assert args[4] == evidence["session_link_id"]
        assert args[6] == "hello"
        before_post(evidence["user_message_id"])
        if on_submitted is not None:
            on_submitted(evidence["user_message_id"], 200, {})
        checkpoints.append("cli-returned")
        return evidence

    monkeypatch.setattr(client._cli, "execute_work_item_submit", fake_execute)
    client._execute_job(intent["job_id"])

    assert checkpoints == ["cli-returned", "closed"]
    with db_connection(client._connect()) as conn:
        job = conn.execute("SELECT status FROM chatgpt_jobs WHERE job_id=?", (intent["job_id"],)).fetchone()
        receipt = conn.execute("SELECT state FROM chatgpt_work_item_submit_receipts WHERE job_id=?", (intent["job_id"],)).fetchone()
    assert job["status"] == "succeeded"
    assert receipt["state"] == "FINALIZED"
    client.stop()


@pytest.mark.parametrize(
    "crossed_post_checkpoint,expected_code,expected_receipt,expect_cooldown",
    [
        (False, "RESOURCE_EXHAUSTED", "NOT_SUBMITTED", True),
        (True, "OUTCOME_UNKNOWN", "OUTCOME_UNKNOWN", True),
    ],
)
@pytest.mark.parametrize("retry_after_behavior", ["valid", "missing", "malformed", "raises"])
def test_work_item_429_distinguishes_preflight_from_ambiguous_conversation_post(
    tmp_path, monkeypatch, crossed_post_checkpoint, expected_code,
    expected_receipt, expect_cooldown, retry_after_behavior,
):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    intent = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    row = client._claim_job(intent["job_id"])
    assert row is not None

    class FakeSession:
        def close(self):
            pass

    api = type("FakeAPI", (), {"session": FakeSession()})()
    if retry_after_behavior == "valid":
        api._retry_after = lambda fallback, body=None: 75
    elif retry_after_behavior == "malformed":
        api._retry_after = lambda fallback, body=None: "not-a-number"
    elif retry_after_behavior == "raises":
        def invalid_retry_after(fallback, body=None):
            raise RuntimeError("malformed Retry-After metadata")
        api._retry_after = invalid_retry_after
    api.last_body = '{"message":"rate limited"}'
    monkeypatch.setattr(client._cli, "ChatGPTAPI", lambda account: api)

    def fake_execute(*_args, before_post=None, **_kwargs):
        if crossed_post_checkpoint:
            before_post(str(uuid.uuid4()))
            code = "OUTCOME_UNKNOWN"
        else:
            code = "NOT_SUBMITTED"
        raise client._cli.WorkItemSubmitEvidenceError(
            code, "HTTP 429", code == "OUTCOME_UNKNOWN", status=429,
        )

    monkeypatch.setattr(client._cli, "execute_work_item_submit", fake_execute)
    with pytest.raises(SessionOpsError) as exc:
        client._run_work_item_submit(row)
    assert exc.value.code == expected_code

    rotation = client._cli.load_rotation()
    assert "acct1" not in rotation["unavailable"]
    if expect_cooldown:
        expected_ttl = 75 if retry_after_behavior == "valid" else client._cli.COOLDOWN_429
        assert client._get_submit_cooldown_until("acct1") >= client._cli.time.time() + expected_ttl - 2 and client._get_harvest_cooldown_until("acct1") <= client._cli.time.time()
    assert "acct2" not in rotation["unavailable"]

    client._record_job_failure(
        intent["job_id"], exc.value.code,
        unknown=(exc.value.code == "OUTCOME_UNKNOWN"),
    )
    with db_connection(client._connect()) as conn:
        job = conn.execute(
            "SELECT status,error_json,outcome_unknown FROM chatgpt_jobs WHERE job_id=?",
            (intent["job_id"],),
        ).fetchone()
        receipt = conn.execute(
            "SELECT state FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
            (intent["job_id"],),
        ).fetchone()
    assert job["status"] == "failed"
    assert json.loads(job["error_json"])["code"] == expected_code
    assert job["outcome_unknown"] == int(expected_code == "OUTCOME_UNKNOWN")
    assert receipt["state"] == expected_receipt
    client.stop()


def test_work_item_429_quarantine_preserves_retry_after_when_cooldown_write_fails(
    tmp_path, monkeypatch,
):
    client, _, _, _ = make_runtime(tmp_path)
    quarantines = []

    # LockTimeout is swallowed by mutate_rotation and can surface as an
    # empty state mapping rather than an exception; this is the critical path.
    mutations = []
    monkeypatch.setattr(client._cli, "mutate_rotation", lambda _m: mutations.append(True))
    monkeypatch.setattr(
        client,
        "_quarantine_account",
        lambda account, reason, **kwargs: quarantines.append(
            (account, reason, kwargs)
        ),
    )
    monkeypatch.setattr(client, "_connect", lambda: (_ for _ in ()).throw(OSError("sqlite unavailable")))
    try:
        assert client._cooldown_bound_account_after_429(
            "acct1", cooldown_seconds=75, scope="submit"
        ) is False
        assert len(quarantines) == 1
        account, reason, kwargs = quarantines[0]
        assert account == "acct1"
        assert "cooldown persistence failed" in reason
        assert kwargs["cooldown_seconds"] == 75
        assert not mutations and client._get_submit_cooldown_until("acct1") > client._cli.time.time()
    finally:
        client.stop()


def test_work_item_429_quarantine_preserves_retry_after_on_real_rotation_lock_timeout(
    tmp_path, monkeypatch,
):
    client, _, _, _ = make_runtime(tmp_path)
    quarantines = []
    cli = client._cli
    original_file_lock = cli._file_lock
    lock_attempts = []

    @contextmanager
    def fail_rotation_file_lock(path, *args, **kwargs):
        if os.fspath(path) == os.fspath(cli.ROTATION_FILE):
            lock_attempts.append(os.fspath(path))
            raise cli.LockTimeout("injected rotation-file lock timeout")
        with original_file_lock(path, *args, **kwargs):
            yield

    # Keep mutate_rotation and _update_json real. Fail only the underlying
    # rotation-file lock so mutate_rotation exercises its swallowed-timeout
    # path and returns an empty normalized mapping.
    monkeypatch.setattr(cli, "_file_lock", fail_rotation_file_lock)
    monkeypatch.setattr(
        client,
        "_quarantine_account",
        lambda account, reason, **kwargs: quarantines.append(
            (account, reason, kwargs)
        ),
    )
    try:
        assert client._cooldown_bound_account_after_429(
            "acct1", cooldown_seconds=3600, scope="submit"
        ) is True
        assert not lock_attempts and not quarantines and client._get_submit_cooldown_until("acct1") > client._cli.time.time()
    finally:
        client.stop()



def test_work_item_admission_rejects_pinned_account_in_429_cooldown(tmp_path, monkeypatch):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    try:
        assert client._cooldown_bound_account_after_429("acct1", scope="submit"); ms = monkeypatch.setattr
        it = submit(client, principal, work_item, conversation_id, str(uuid.uuid4())); row = client._claim_job(it["job_id"]); assert row
        ms(client._cli, "ChatGPTAPI", lambda account: SimpleNamespace(session=SimpleNamespace(close=lambda: None)))
        ms(client._cli, "execute_work_item_submit", lambda *a, **k: (_ for _ in ()).throw(AssertionError()))
        with pytest.raises(SessionOpsError) as exc:
            client._run_work_item_submit(row)
        assert exc.value.code == "RESOURCE_EXHAUSTED"
        with db_connection(client._connect()) as conn:
            assert conn.execute("SELECT state FROM chatgpt_work_item_submit_receipts WHERE job_id=?", (it["job_id"],)).fetchone()[0] == "PREPARED"
    finally:
        client.stop()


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


def test_post_started_failure_is_persisted_as_unknown_without_requeue(tmp_path):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    intent = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    assert client._claim_job(intent["job_id"]) is not None
    client.mark_work_item_submit_post_started(intent["job_id"], intent["attempt_id"], str(uuid.uuid4()))

    client._record_job_failure(intent["job_id"], "OUTCOME_UNKNOWN", unknown=True)

    with db_connection(client._connect()) as conn:
        job = conn.execute("SELECT status,outcome_unknown FROM chatgpt_jobs WHERE job_id=?", (intent["job_id"],)).fetchone()
        receipt = conn.execute("SELECT state FROM chatgpt_work_item_submit_receipts WHERE job_id=?", (intent["job_id"],)).fetchone()
    assert job["status"] == "failed" and job["outcome_unknown"] == 1
    assert receipt["state"] == "OUTCOME_UNKNOWN"
    client.stop()


def test_ambiguous_cli_post_is_not_retried_after_restart(tmp_path, monkeypatch):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    intent = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    row = client._claim_job(intent["job_id"])
    assert row is not None
    calls = []

    class FakeSession:
        def close(self):
            pass

    api = type("FakeAPI", (), {"session": FakeSession()})()
    monkeypatch.setattr(client._cli, "ChatGPTAPI", lambda account: api)

    class AmbiguousPost(Exception):
        code = "OUTCOME_UNKNOWN"

    def fake_execute(*_args, before_post=None, **_kwargs):
        calls.append("POST")
        before_post(str(uuid.uuid4()))
        raise AmbiguousPost("connection dropped after POST may have reached ChatGPT")

    monkeypatch.setattr(client._cli, "execute_work_item_submit", fake_execute)
    with pytest.raises(SessionOpsError) as exc:
        client._run_work_item_submit(row)
    assert exc.value.code == "OUTCOME_UNKNOWN"
    client._record_job_failure(intent["job_id"], "OUTCOME_UNKNOWN", unknown=True)
    client.stop()

    restarted = ChatGPTDirectClient(
        tmp_path / "work-items.sqlite3",
        repository_root=Path(__file__).resolve().parents[1],
        accounts_dir=tmp_path / "accounts",
        runtime_dir=tmp_path / "runtime",
    )
    monkeypatch.setattr(
        restarted._cli,
        "execute_work_item_submit",
        lambda *_args, **_kwargs: calls.append("POST_REPLAY"),
    )
    restarted._executor.shutdown(wait=True)
    with db_connection(restarted._connect()) as conn:
        job = conn.execute(
            "SELECT status,outcome_unknown FROM chatgpt_jobs WHERE job_id=?",
            (intent["job_id"],),
        ).fetchone()
        receipt = conn.execute(
            "SELECT state FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
            (intent["job_id"],),
        ).fetchone()
    assert calls == ["POST"]
    assert job["status"] == "failed" and job["outcome_unknown"] == 1
    assert receipt["state"] == "OUTCOME_UNKNOWN"
    restarted.stop()


def test_failure_after_durable_evidence_becomes_finalize_only_pending(tmp_path):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    result, _api, _evidence = prepare_durable_evidence(client, principal, work_item, conversation_id)

    client._record_job_failure(result["job_id"], "OUTCOME_UNKNOWN", unknown=True)
    with db_connection(client._connect()) as conn:
        job = conn.execute("SELECT status,error_json,outcome_unknown FROM chatgpt_jobs WHERE job_id=?", (result["job_id"],)).fetchone()
        receipt = conn.execute("SELECT state FROM chatgpt_work_item_submit_receipts WHERE job_id=?", (result["job_id"],)).fetchone()
    assert job["status"] == "failed" and job["outcome_unknown"] == 0
    assert json.loads(job["error_json"])["code"] == "FINALIZATION_PENDING"
    assert json.loads(job["error_json"])["retryable"] is True
    assert receipt["state"] == "EVIDENCE_DURABLE"
    finalized = client._finalize_work_item_job(result["job_id"])
    assert finalized and finalized["attempt_id"] == result["attempt_id"]
    client.stop()


@pytest.mark.parametrize("receipt_state", ["POST_STARTED", "OUTCOME_UNKNOWN"])
def test_uncertain_work_item_submit_states_are_never_retryable(tmp_path, receipt_state):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    try:
        intent = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
        assert client._claim_job(intent["job_id"]) is not None
        client.mark_work_item_submit_post_started(intent["job_id"], intent["attempt_id"], str(uuid.uuid4()))
        if receipt_state == "OUTCOME_UNKNOWN":
            client._record_job_failure(
                intent["job_id"], "OUTCOME_UNKNOWN", unknown=True, retryable=True
            )
        else:
            client._record_job_failure(
                intent["job_id"], "LOCAL_FAILURE", unknown=False, retryable=True
            )
        with db_connection(client._connect()) as conn:
            job = conn.execute(
                "SELECT status,error_json,outcome_unknown FROM chatgpt_jobs WHERE job_id=?",
                (intent["job_id"],),
            ).fetchone()
            receipt = conn.execute(
                "SELECT state FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
                (intent["job_id"],),
            ).fetchone()
        assert job["status"] == "failed"
        assert job["outcome_unknown"] == 1
        assert json.loads(job["error_json"])["retryable"] is False
        assert receipt["state"] == "OUTCOME_UNKNOWN"
    finally:
        client.stop()


def test_durable_evidence_finalization_retry_is_local_only_and_retryable(tmp_path, monkeypatch):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    idempotency_key = str(uuid.uuid4())
    intent = submit(client, principal, work_item, conversation_id, idempotency_key)
    row = client._claim_job(intent["job_id"])
    api, evidence = make_durable_evidence(client, intent, work_item, conversation_id)
    calls = []

    class FakeSession:
        def close(self):
            pass

    api.session = FakeSession()
    monkeypatch.setattr(client._cli, "ChatGPTAPI", lambda account: api)

    def fake_execute(*_args, before_post=None, on_submitted=None, **_kwargs):
        calls.append("POST")
        assert callable(before_post)
        user_message_id = evidence["user_message_id"]
        before_post(user_message_id)
        assert callable(on_submitted)
        on_submitted(user_message_id, 200, {})
        return evidence

    monkeypatch.setattr(client._cli, "execute_work_item_submit", fake_execute)
    original_finalize = SecureWorkItemStore.finalize_work_item_submit
    finalization_calls = []

    def fail_first_finalization(store, principal_arg, job_id, attempt_id):
        finalization_calls.append(job_id)
        if len(finalization_calls) == 1:
            raise RuntimeError("simulated transient local finalization failure")
        return original_finalize(store, principal_arg, job_id, attempt_id)

    monkeypatch.setattr(
        SecureWorkItemStore,
        "finalize_work_item_submit",
        fail_first_finalization,
    )

    try:
        with pytest.raises(SessionOpsError) as exc:
            client._run_work_item_submit(row)
        assert exc.value.code == "FINALIZATION_PENDING"
        assert exc.value.retryable is True

        with db_connection(client._connect()) as conn:
            job = conn.execute(
                "SELECT status,error_json,outcome_unknown FROM chatgpt_jobs WHERE job_id=?",
                (intent["job_id"],),
            ).fetchone()
            receipt = conn.execute(
                "SELECT state FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
                (intent["job_id"],),
            ).fetchone()
        assert job["status"] == "failed"
        assert job["outcome_unknown"] == 0
        assert json.loads(job["error_json"])["code"] == "FINALIZATION_PENDING"
        assert json.loads(job["error_json"])["retryable"] is True
        assert receipt["state"] == "EVIDENCE_DURABLE"

        # Concurrent same-key replays may enqueue more than one local
        # finalizer, but none may route back through the conversation POST.
        scheduled = []
        monkeypatch.setattr(
            client._executor,
            "submit",
            lambda fn, *args, **kwargs: scheduled.append((fn, args)),
        )
        replay_results = []
        replay_errors = []
        replay_barrier = threading.Barrier(3)

        def replay_same_key():
            try:
                replay_barrier.wait()
                replay_results.append(client.prepare_work_item_submit_intent(
                    tenant_id=principal.tenant_id,
                    principal_id=principal.principal_id,
                    work_item_id=work_item.work_item_id,
                    conversation_id=conversation_id,
                    prompt="hello",
                    idempotency_key=idempotency_key,
                    dispatch=True,
                ))
            except Exception as replay_error:
                replay_errors.append(replay_error)

        replay_threads = [threading.Thread(target=replay_same_key) for _ in range(2)]
        for thread in replay_threads:
            thread.start()
        replay_barrier.wait()
        for thread in replay_threads:
            thread.join(timeout=5)
        assert all(not thread.is_alive() for thread in replay_threads)
        assert replay_errors == []
        assert len(replay_results) == 2
        assert all(result["attempt_id"] == intent["attempt_id"] for result in replay_results)
        assert all(result["job_id"] == intent["job_id"] for result in replay_results)
        assert all(result["scheduled"] is True for result in replay_results)
        assert len(scheduled) == 2
        assert all(fn == client._finalize_work_item_job for fn, _args in scheduled)
        assert all(args == (intent["job_id"],) for _fn, args in scheduled)

        # Execute both local finalizers concurrently to prove the authority
        # transaction is idempotent and the POST count remains exactly one.
        finalize_barrier = threading.Barrier(3)
        finalize_results = []
        finalize_errors = []

        def run_finalizer(fn, args):
            try:
                finalize_barrier.wait()
                finalize_results.append(fn(*args))
            except Exception as finalize_error:
                finalize_errors.append(finalize_error)

        finalize_threads = [
            threading.Thread(target=run_finalizer, args=task) for task in scheduled
        ]
        for thread in finalize_threads:
            thread.start()
        finalize_barrier.wait()
        for thread in finalize_threads:
            thread.join(timeout=5)
        assert all(not thread.is_alive() for thread in finalize_threads)
        assert finalize_errors == []

        with db_connection(client._connect()) as conn:
            job = conn.execute(
                "SELECT status,error_json,outcome_unknown FROM chatgpt_jobs WHERE job_id=?",
                (intent["job_id"],),
            ).fetchone()
            receipt = conn.execute(
                "SELECT state FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
                (intent["job_id"],),
            ).fetchone()
        assert job["status"] == "succeeded"
        assert job["outcome_unknown"] == 0
        assert receipt["state"] == "FINALIZED"
        assert calls == ["POST"]
        assert finalization_calls.count(intent["job_id"]) == 3
    finally:
        client.stop()


def test_cli_returned_submitted_evidence_persistence_failure_is_unknown(tmp_path, monkeypatch):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    intent = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    row = client._claim_job(intent["job_id"])
    api, evidence = make_durable_evidence(client, intent, work_item, conversation_id)

    class FakeSession:
        def close(self):
            pass

    api.session = FakeSession()
    monkeypatch.setattr(client._cli, "ChatGPTAPI", lambda account: api)
    def fake_execute(*args, before_post=None, on_submitted=None, **kwargs):
        assert callable(before_post)
        user_message_id = evidence["user_message_id"]
        before_post(user_message_id)
        if on_submitted is not None:
            on_submitted(user_message_id, 200, {})
        return evidence
    monkeypatch.setattr(client._cli, "execute_work_item_submit", fake_execute)
    monkeypatch.setattr(
        client, "persist_work_item_submit_evidence",
        lambda *a, **kw: (_ for _ in ()).throw(SessionOpsError("CONFLICT", "simulated local persistence failure")),
    )

    with pytest.raises(SessionOpsError) as exc:
        client._run_work_item_submit(row)
    assert exc.value.code == "OUTCOME_UNKNOWN"
    client._record_job_failure(intent["job_id"], exc.value.code, unknown=True)
    with db_connection(client._connect()) as conn:
        job = conn.execute("SELECT status,outcome_unknown FROM chatgpt_jobs WHERE job_id=?", (intent["job_id"],)).fetchone()
        receipt = conn.execute("SELECT state FROM chatgpt_work_item_submit_receipts WHERE job_id=?", (intent["job_id"],)).fetchone()
    assert job["status"] == "failed" and job["outcome_unknown"] == 1
    assert receipt["state"] == "OUTCOME_UNKNOWN"
    client.stop()


def test_mark_work_item_submit_submitted_checkpoint_is_persisted_and_immutable(tmp_path):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    intent = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    assert client._claim_job(intent["job_id"]) is not None
    user_message_id = str(uuid.uuid4())
    client.mark_work_item_submit_post_started(
        intent["job_id"], intent["attempt_id"], user_message_id
    )
    checkpoint = client.mark_work_item_submit_submitted(
        intent["job_id"], intent["attempt_id"], user_message_id, 200
    )
    assert checkpoint["state"] == "SUBMITTED"
    with db_connection(client._connect()) as conn:
        receipt = conn.execute(
            "SELECT state,user_message_id,submitted_at,http_status "
            "FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
            (intent["job_id"],),
        ).fetchone()
        reconciliation = conn.execute(
            "SELECT account_id,user_message_id,submitted_at,http_status,state,next_probe_at "
            "FROM chatgpt_job_reconciliations WHERE job_id=?",
            (intent["job_id"],),
        ).fetchone()
        job = conn.execute("SELECT phase,status FROM chatgpt_jobs WHERE job_id=?", (intent["job_id"],)).fetchone()
        assert receipt["state"] == "POST_STARTED"
        assert receipt["user_message_id"] == user_message_id
        assert receipt["submitted_at"]
        assert receipt["http_status"] == 200
        assert reconciliation["account_id"] == "acct1"
        assert reconciliation["user_message_id"] == user_message_id
        assert reconciliation["submitted_at"] == receipt["submitted_at"]
        assert reconciliation["http_status"] == 200
        assert reconciliation["state"] == "pending"
        assert reconciliation["next_probe_at"] == receipt["submitted_at"]
        assert job["phase"] == "RECONCILE_PENDING"
        assert job["status"] == "running"
        with pytest.raises(sqlite3.IntegrityError, match="acceptance checkpoint is immutable"):
            conn.execute(
                "UPDATE chatgpt_work_item_submit_receipts SET user_message_id=? WHERE job_id=?",
                (str(uuid.uuid4()), intent["job_id"]),
            )
    client.stop()


def test_pinned_account_is_revalidated_before_post_checkpoint(tmp_path, monkeypatch):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    intent = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    assert client._claim_job(intent["job_id"]) is not None

    def disabled(_account):
        raise SessionOpsError("RESOURCE_EXHAUSTED", "account disabled after admission")

    monkeypatch.setattr(client, "_validate_create_account", disabled)
    with pytest.raises(SessionOpsError) as exc:
        client.mark_work_item_submit_post_started(intent["job_id"], intent["attempt_id"], str(uuid.uuid4()))
    assert exc.value.code == "NOT_SUBMITTED"
    with db_connection(client._connect()) as conn:
        receipt = conn.execute("SELECT state FROM chatgpt_work_item_submit_receipts WHERE job_id=?", (intent["job_id"],)).fetchone()
    assert receipt["state"] == "PREPARED"
    client.stop()


def test_account_health_writer_cannot_interleave_post_checkpoint_transaction(tmp_path, monkeypatch):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    intent = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    assert client._claim_job(intent["job_id"]) is not None
    original_validate = client._validate_create_account
    observed = {}
    rotation_writer_started = threading.Event()
    rotation_writer_done = threading.Event()
    rotation_writer_thread = []

    def disable_rotation_account():
        rotation_writer_started.set()

        def disable(state):
            state["operator_disabled"] = sorted(
                set(state.get("operator_disabled", [])) | {"acct1"}
            )

        client._cli.mutate_rotation(disable)
        rotation_writer_done.set()

    def validate_while_writer_attempts_disable(account):
        rotation_writer = threading.Thread(target=disable_rotation_account, daemon=True)
        rotation_writer_thread.append(rotation_writer)
        rotation_writer.start()
        assert rotation_writer_started.wait(5)
        assert not rotation_writer_done.wait(0.05)
        competing = sqlite3.connect(client.database_path, timeout=0, isolation_level=None)
        try:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                competing.execute(
                    "UPDATE chatgpt_account_health SET state='disabled' WHERE account=?",
                    (account,),
                )
            observed["writer_blocked"] = True
        finally:
            competing.close()
        return original_validate(account)

    monkeypatch.setattr(client, "_validate_create_account", validate_while_writer_attempts_disable)
    client.mark_work_item_submit_post_started(intent["job_id"], intent["attempt_id"], str(uuid.uuid4()))
    assert rotation_writer_done.wait(5)
    rotation_writer_thread[0].join(timeout=5)
    assert not rotation_writer_thread[0].is_alive()
    with db_connection(client._connect()) as conn:
        receipt = conn.execute("SELECT state FROM chatgpt_work_item_submit_receipts WHERE job_id=?", (intent["job_id"],)).fetchone()
    assert observed["writer_blocked"] is True
    assert receipt["state"] == "POST_STARTED"
    assert "acct1" in client._cli.load_rotation()["operator_disabled"]
    client.stop()


# Trusted landing idempotency is per immutable Attempt, not per callback.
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


def test_duplicate_landing_ingestion_before_link_returns_one_receipt(tmp_path):
    client, principal, work_item, session_id = make_runtime(tmp_path)
    authority = _attempt_authority(tmp_path)
    unlink_current_link(authority, principal, session_id)
    attempt_id = "att_" + str(uuid.uuid4())

    first = _record_attempt_landing(authority, session_id, work_item.work_item_id, attempt_id)
    second = _record_attempt_landing(authority, session_id, work_item.work_item_id, attempt_id)

    assert second == first
    with db_connection(authority._connect()) as conn:
        rows = conn.execute(
            "SELECT event_id FROM authority_landing_events WHERE work_item_id=? AND attempt_id=?",
            (work_item.work_item_id, attempt_id),
        ).fetchall()
    assert [row["event_id"] for row in rows] == [first]
    client.stop()


def test_duplicate_landing_after_link_replays_receipt_and_link_identity(tmp_path):
    client, principal, work_item, session_id = make_runtime(tmp_path)
    authority = _attempt_authority(tmp_path)
    unlink_current_link(authority, principal, session_id)
    attempt_id = "att_" + str(uuid.uuid4())

    receipt_id = _record_attempt_landing(authority, session_id, work_item.work_item_id, attempt_id)
    first_link = authority.link_session(principal, session_id, work_item.work_item_id, attempt_id)
    replayed_receipt_id = _record_attempt_landing(authority, session_id, work_item.work_item_id, attempt_id)

    assert replayed_receipt_id == receipt_id
    with db_connection(authority._connect()) as conn:
        receipt = conn.execute(
            "SELECT event_id, link_id, consumed_at FROM authority_landing_events WHERE event_id=?",
            (receipt_id,),
        ).fetchone()
    assert receipt["link_id"] == first_link.link_id
    assert receipt["consumed_at"] == first_link.linked_at
    client.stop()


def test_retry_after_unlink_cannot_relink_same_attempt_but_new_attempt_can(tmp_path):
    client, principal, work_item, session_id = make_runtime(tmp_path)
    authority = _attempt_authority(tmp_path)
    unlink_current_link(authority, principal, session_id)
    old_attempt = "att_" + str(uuid.uuid4())
    _record_attempt_landing(authority, session_id, work_item.work_item_id, old_attempt)
    first_link = authority.link_session(principal, session_id, work_item.work_item_id, old_attempt)
    authority.unlink_session(principal, session_id, expected_link_id=first_link.link_id)

    with pytest.raises(AuthorityError):
        authority.link_session(principal, session_id, work_item.work_item_id, old_attempt)

    new_attempt = "att_" + str(uuid.uuid4())
    _record_attempt_landing(authority, session_id, work_item.work_item_id, new_attempt)
    second_link = authority.link_session(principal, session_id, work_item.work_item_id, new_attempt)
    assert second_link.link_id != first_link.link_id
    client.stop()


def test_concurrent_duplicate_landing_ingestion_returns_same_receipt(tmp_path):
    client, principal, work_item, session_id = make_runtime(tmp_path)
    authority = _attempt_authority(tmp_path)
    unlink_current_link(authority, principal, session_id)
    attempt_id = "att_" + str(uuid.uuid4())
    barrier = threading.Barrier(2)
    results = []
    errors = []

    def ingest():
        try:
            barrier.wait(timeout=5)
            results.append(_record_attempt_landing(authority, session_id, work_item.work_item_id, attempt_id))
        except BaseException as exc:
            errors.append(exc)

    workers = [threading.Thread(target=ingest) for _ in range(2)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=10)

    assert all(not worker.is_alive() for worker in workers)
    assert errors == []
    assert len(results) == 2
    assert results[0] == results[1]
    client.stop()


def test_concurrent_duplicate_link_calls_create_one_link_for_attempt(tmp_path):
    client, principal, work_item, session_id = make_runtime(tmp_path)
    authority = _attempt_authority(tmp_path)
    unlink_current_link(authority, principal, session_id)
    attempt_id = "att_" + str(uuid.uuid4())
    _record_attempt_landing(authority, session_id, work_item.work_item_id, attempt_id)
    barrier = threading.Barrier(2)
    results = []
    errors = []

    def link():
        try:
            barrier.wait(timeout=5)
            results.append(authority.link_session(principal, session_id, work_item.work_item_id, attempt_id))
        except BaseException as exc:
            errors.append(exc)

    workers = [threading.Thread(target=link) for _ in range(2)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=10)

    assert all(not worker.is_alive() for worker in workers)
    assert len(results) == 1
    assert len(errors) == 1
    with db_connection(authority._connect()) as conn:
        assert conn.execute(
            "SELECT count(*) FROM session_links WHERE session_id=? AND work_item_id=?",
            (session_id, work_item.work_item_id),
        ).fetchone()[0] == 2  # original provisioning link plus the one new link
        assert conn.execute(
            "SELECT count(*) FROM authority_landing_events WHERE work_item_id=? AND attempt_id=? AND link_id IS NOT NULL",
            (work_item.work_item_id, attempt_id),
        ).fetchone()[0] == 1
    client.stop()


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


def test_accepted_reconciliation_429_cools_pinned_account_without_post(tmp_path, monkeypatch):
    restarted, intent, row = make_restarted_accepted_submit(tmp_path, monkeypatch)
    cooldowns = []
    calls = []

    class FakeSession:
        def close(self):
            pass

    api = type("FakeAPI", (), {
        "session": FakeSession(),
        "account": "acct1",
        "last_body": "",
    })()
    api._retry_after = lambda default, body: 120
    monkeypatch.setattr(restarted._cli, "ChatGPTAPI", lambda account: api)

    def reconcile(*_args):
        calls.append("GET")
        raise restarted._cli.WorkItemSubmitEvidenceError(
            "OUTCOME_UNKNOWN", "conversation GET returned 429", True, status=429
        )

    def forbidden_post(*_args, **_kwargs):
        calls.append("POST")
        raise AssertionError("accepted WorkItem recovery must never POST")

    monkeypatch.setattr(restarted._cli, "reconcile_work_item_submit", reconcile, raising=False)
    monkeypatch.setattr(restarted._cli, "execute_work_item_submit", forbidden_post)
    monkeypatch.setattr(
        restarted,
        "_cooldown_bound_account_after_429",
        lambda account, *, cooldown_seconds: cooldowns.append((account, cooldown_seconds)) or True,
    )

    try:
        with pytest.raises(SessionOpsError) as exc:
            restarted._run_work_item_submit(row)
        assert exc.value.code == "OUTCOME_UNKNOWN"
        restarted._record_job_failure(intent["job_id"], "OUTCOME_UNKNOWN", unknown=True)
        assert calls == ["GET"]
        assert cooldowns == [("acct1", 120.0)]
        with db_connection(restarted._connect()) as conn:
            job = conn.execute(
                "SELECT status,outcome_unknown FROM chatgpt_jobs WHERE job_id=?",
                (intent["job_id"],),
            ).fetchone()
            receipt = conn.execute(
                "SELECT state,submitted_at,http_status FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
                (intent["job_id"],),
            ).fetchone()
        assert job["status"] == "failed" and job["outcome_unknown"] == 1
        assert receipt["state"] == "OUTCOME_UNKNOWN"
        assert receipt["submitted_at"] and receipt["http_status"] == 200
    finally:
        restarted.stop()


def test_accepted_reconciliation_respects_pinned_account_cooldown(tmp_path, monkeypatch):
    restarted, intent, row = make_restarted_accepted_submit(tmp_path, monkeypatch)
    calls = []

    class FakeSession:
        def close(self):
            pass

    api = type("FakeAPI", (), {"session": FakeSession(), "account": "acct1"})()
    monkeypatch.setattr(restarted._cli, "ChatGPTAPI", lambda account: api)
    monkeypatch.setattr(
        restarted,
        "_validate_create_account",
        lambda account: (_ for _ in ()).throw(
            SessionOpsError("RESOURCE_EXHAUSTED", "pinned account is cooling down")
        ),
    )
    monkeypatch.setattr(
        restarted._cli,
        "reconcile_work_item_submit",
        lambda *_args: calls.append("GET"),
        raising=False,
    )
    monkeypatch.setattr(
        restarted._cli,
        "execute_work_item_submit",
        lambda *_args, **_kwargs: calls.append("POST"),
    )

    try:
        with pytest.raises(SessionOpsError) as exc:
            restarted._run_work_item_submit(row)
        assert exc.value.code == "OUTCOME_UNKNOWN"
        assert calls == []
        restarted._record_job_failure(intent["job_id"], "OUTCOME_UNKNOWN", unknown=True)
        with db_connection(restarted._connect()) as conn:
            receipt = conn.execute(
                "SELECT state,submitted_at,http_status FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
                (intent["job_id"],),
            ).fetchone()
        assert receipt["state"] == "OUTCOME_UNKNOWN"
        assert receipt["submitted_at"] and receipt["http_status"] == 200
    finally:
        restarted.stop()


@pytest.mark.parametrize("eligibility_failure", ["operator_disabled", "health", "cooldown"])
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
    elif eligibility_failure == "health":
        with db_connection(restarted._connect()) as conn:
            updated = conn.execute(
                "INSERT OR REPLACE INTO chatgpt_account_health(account,state,reason,updated_at) VALUES(?,?,?,?)",
                ("acct1", "disabled", "test health gate", "2026-11-30T00:00:00Z"),
            )
            assert updated.rowcount == 1
    else:
        assert restarted._cooldown_bound_account_after_429(
            "acct1", cooldown_seconds=75
        ) is True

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
        if eligibility_failure == "cooldown": assert restarted._run_work_item_submit(row).get("_reconcile_pending")
        else:
            with pytest.raises(SessionOpsError) as exc: restarted._run_work_item_submit(row)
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


@pytest.mark.parametrize("eligibility_failure", ["operator_disabled", "health", "cooldown"])
def test_collector_reconciliation_rechecks_eligibility_after_acceptance_before_get(
    tmp_path, monkeypatch, eligibility_failure,
):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    intent = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
    row = client._claim_job(intent["job_id"])
    assert row is not None
    calls = []
    user_message_id = str(uuid.uuid4())

    class FakeSession:
        def close(self):
            pass

    api = type("FakeAPI", (), {
        "session": FakeSession(), "account": "acct1", "base_dir": str(client.runtime_dir),
    })()
    monkeypatch.setattr(client._cli, "ChatGPTAPI", lambda account: api)

    validation_calls = []

    def reject_ineligible_pinned_account(account):
        validation_calls.append(account)
        raise SessionOpsError(
            "RESOURCE_EXHAUSTED",
            "%s eligibility changed after accepted POST" % eligibility_failure,
        )

    def fake_execute(*_args, before_post=None, on_submitted=None, **_kwargs):
        calls.append("POST_ACCEPTED")
        before_post(user_message_id)
        on_submitted(user_message_id, 200, {})
        # The account becomes ineligible only after the HTTP 200 checkpoint;
        # exercise the collector's recovery validation, not the pre-POST gate.
        monkeypatch.setattr(client, "_validate_create_account", reject_ineligible_pinned_account)
        raise client._cli.WorkItemSubmitEvidenceError(
            "OUTCOME_UNKNOWN", "collector interrupted after HTTP acceptance", True
        )

    def fake_reconcile(*_args):
        calls.append("GET")
        raise AssertionError("ineligible pinned account must not issue reconciliation GET")

    monkeypatch.setattr(client._cli, "execute_work_item_submit", fake_execute)
    monkeypatch.setattr(client._cli, "reconcile_work_item_submit", fake_reconcile, raising=False)

    try:
        with pytest.raises(SessionOpsError) as exc:
            client._run_work_item_submit(row)
        assert exc.value.code == "OUTCOME_UNKNOWN"
        assert validation_calls == ["acct1"]
        assert calls == ["POST_ACCEPTED"]
        with db_connection(client._connect()) as conn:
            receipt = conn.execute(
                "SELECT state,user_message_id,submitted_at,http_status FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
                (intent["job_id"],),
            ).fetchone()
        assert receipt["state"] == "POST_STARTED"
        assert receipt["user_message_id"] == user_message_id
        assert receipt["submitted_at"] and receipt["http_status"] == 200
    finally:
        client.stop()


def test_reconciliation_get_429_persists_bounded_retry_after_on_original_pinned_account(
    tmp_path, monkeypatch,
):
    restarted, intent, row = make_restarted_accepted_submit(tmp_path, monkeypatch)
    calls = []

    class FakeSession:
        def close(self):
            pass

    class FakeAPI:
        account = "acct1"
        is_anon = False
        last_body = ""
        session = FakeSession()

        def req(self, method, url, **kwargs):
            calls.append(method)
            assert method == "GET"
            self.last_body = '{"message":"rate limited"}'
            return 429, self.last_body

        def _retry_after(self, default, body=None):
            return 75

    api = FakeAPI()
    monkeypatch.setattr(restarted._cli, "ChatGPTAPI", lambda account: api)
    monkeypatch.setattr(
        restarted._cli, "execute_work_item_submit",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("accepted reconciliation must not POST")),
    )

    try:
        with pytest.raises(SessionOpsError) as exc:
            restarted._run_work_item_submit(row)
        assert exc.value.code == "OUTCOME_UNKNOWN"
        assert calls == ["GET"]
        rotation = restarted._cli.load_rotation()
        assert "acct1" not in rotation["unavailable"]
        assert "acct2" not in rotation["unavailable"]
        assert restarted._get_harvest_cooldown_until("acct1") > restarted._cli.time.time() >= restarted._get_submit_cooldown_until("acct1")
        with restarted._connect() as conn: assert conn.execute("SELECT 1 FROM chatgpt_account_cooldowns WHERE account='acct1'").fetchone()
        restarted._record_job_failure(intent["job_id"], exc.value.code, unknown=True)
        with db_connection(restarted._connect()) as conn:
            job = conn.execute(
                "SELECT status,outcome_unknown,error_json FROM chatgpt_jobs WHERE job_id=?",
                (intent["job_id"],),
            ).fetchone()
            receipt = conn.execute(
                "SELECT state,submitted_at,http_status FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
                (intent["job_id"],),
            ).fetchone()
        assert job["status"] == "failed" and job["outcome_unknown"] == 1
        assert json.loads(job["error_json"])["code"] == "OUTCOME_UNKNOWN"
        assert receipt["state"] == "OUTCOME_UNKNOWN"
        assert receipt["submitted_at"] and receipt["http_status"] == 200
    finally:
        restarted.stop()


def test_reconciliation_get_429_cooldown_persistence_failure_is_explicit_and_quarantines(
    tmp_path, monkeypatch,
):
    restarted, intent, row = make_restarted_accepted_submit(tmp_path, monkeypatch)
    calls = []

    class BrokenCloseSession:
        def close(self):
            raise RuntimeError("session cleanup fault")

    class FakeAPI:
        account = "acct1"
        is_anon = False
        last_body = ""
        session = BrokenCloseSession()

        def req(self, method, url, **kwargs):
            calls.append(method)
            assert method == "GET"
            self.last_body = '{"message":"rate limited"}'
            return 429, self.last_body

        def _retry_after(self, default, body=None):
            return 75

    api = FakeAPI()
    monkeypatch.setattr(restarted._cli, "ChatGPTAPI", lambda account: api)
    with restarted._connect() as conn: conn.execute("CREATE TRIGGER fail_hc BEFORE INSERT ON chatgpt_account_cooldowns BEGIN SELECT RAISE(ABORT,'x'); END")
    monkeypatch.setattr(
        restarted._cli, "execute_work_item_submit",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("accepted reconciliation must not POST")),
    )

    try:
        with pytest.raises(SessionOpsError) as exc:
            restarted._run_work_item_submit(row)
        assert exc.value.code == "COOLDOWN_PERSISTENCE_FAILED"
        assert not exc.value.retryable
        assert calls == ["GET"]
        assert restarted._account_health("acct1")[0] == "cooldown_persistence_failed"
        assert restarted._get_harvest_cooldown_until("acct1") > restarted._cli.time.time() >= restarted._get_submit_cooldown_until("acct1") and "acct1" not in restarted._active_accounts()
        restarted._record_job_failure(intent["job_id"], exc.value.code, unknown=True)
        with db_connection(restarted._connect()) as conn:
            job = conn.execute(
                "SELECT status,outcome_unknown,error_json FROM chatgpt_jobs WHERE job_id=?",
                (intent["job_id"],),
            ).fetchone()
            receipt = conn.execute(
                "SELECT state,submitted_at,http_status FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
                (intent["job_id"],),
            ).fetchone()
        assert job["status"] == "failed" and job["outcome_unknown"] == 1
        assert json.loads(job["error_json"]) == {
            "code": "COOLDOWN_PERSISTENCE_FAILED", "retryable": False,
        }
        assert receipt["state"] == "OUTCOME_UNKNOWN"
        assert receipt["submitted_at"] and receipt["http_status"] == 200
    finally:
        restarted.stop()


@pytest.mark.parametrize("mode", ["submit_cd", "harvest_accepted", "harvest_collector"])
def test_wi_cooldown_lanes(tmp_path, monkeypatch, mode):
    c, p, wi, cid = make_runtime(tmp_path); ms, u, cl, sn, cs = monkeypatch.setattr, lambda: str(uuid.uuid4()), c._cli, SimpleNamespace, []
    uid, it = u(), submit(c, p, wi, cid, u()); jid, ex = it["job_id"], "execute_work_item_submit"
    ms(cl, "ChatGPTAPI", lambda account: sn(session=sn(close=lambda: None), base_dir=f"{c.runtime_dir}/accounts/acct1", account="acct1"))
    ms(cl, "reconcile_work_item_submit", lambda *a: (cs.append("GET"), make_durable_evidence(c, it, wi, cid)[1])[1], raising=False)
    if mode != "harvest_collector":
        assert c._claim_job(jid) and c.mark_work_item_submit_post_started(jid, it["attempt_id"], uid); c.mark_work_item_submit_submitted(jid, it["attempt_id"], uid, 200)
        with db_connection(c._connect()) as db: db.execute("UPDATE chatgpt_jobs SET status='queued',phase='queued' WHERE job_id=?", (jid,)); db.commit()
        ms(cl, ex, lambda *a, **k: (_ for _ in ()).throw(AssertionError()))
    else: ms(cl, ex, lambda *a, before_post=None, on_submitted=None, **k: (cs.append("POST"), before_post(uid), on_submitted(uid, 200, {}), (_ for _ in ()).throw(cl.WorkItemSubmitEvidenceError("OUTCOME_UNKNOWN", "SSE", True))))
    try:
        assert c._cooldown_bound_account_after_429("acct1", cooldown_seconds=60, scope="submit" if mode == "submit_cd" else "harvest"); c._execute_job(jid)
        with db_connection(c._connect()) as db:
            q, rt = lambda s: db.execute(s, (jid,)).fetchone(), "chatgpt_job_reconciliations"
            if mode == "submit_cd": assert cs == ["GET"] and c._get_submit_cooldown_until("acct1") > cl.time.time() >= c._get_harvest_cooldown_until("acct1")
            else:
                ha = mode == "harvest_accepted"
                assert cs == ([] if ha else ["POST"]) and tuple(q("SELECT status,phase,outcome_unknown FROM chatgpt_jobs WHERE job_id=?")) == ("running", "RECONCILE_PENDING", 0) and q(f"SELECT state FROM {rt} WHERE job_id=?")[0] == "pending"
                db.execute(f"UPDATE {rt} SET next_probe_at='2000-01-01T00:00:00Z' WHERE job_id=?", (jid,)); db.commit(); ms(c, "_get_harvest_cooldown_until", lambda a: 0.0); c._run_reconciliation_account("acct1")
                assert cs == (["GET"] if ha else ["POST", "GET"]) and q(f"SELECT state FROM {rt} WHERE job_id=?")[0] == "completed"
            assert tuple(q("SELECT status,outcome_unknown FROM chatgpt_jobs WHERE job_id=?")) == ("succeeded", 0)
    finally: c.stop()

def test_wi_submit_lock_and_timeout(tmp_path, monkeypatch):
    c, p, wi1, c1 = make_runtime(tmp_path); ms, u, cl, sn, ent, rel, cs, er = monkeypatch.setattr, lambda: str(uuid.uuid4()), c._cli, SimpleNamespace, threading.Event(), threading.Event(), [], {}
    try:
        au = _attempt_authority(tmp_path); wi2, c2, pv = au.create_work_item(p), u(), "att_" + u()
        c._store_owner(c2, p.tenant_id, p.principal_id, "acct1"); _record_attempt_landing(au, c2, wi2.work_item_id, pv); au.link_session(p, c2, wi2.work_item_id, pv)
        i1, i2 = submit(c, p, wi1, c1, u()), submit(c, p, wi2, c2, u()); r1, r2 = c._claim_job(i1["job_id"]), c._claim_job(i2["job_id"]); assert r1 and r2
        ms(cl, "ChatGPTAPI", lambda account: sn(session=sn(close=lambda: None), _retry_after=lambda f, b=None: 90, last_body="{}"))
        def _e(_a, aid, *a, **k):
            cs.append(aid)
            if aid == i1["attempt_id"]: ent.set(); assert rel.wait(5); raise cl.WorkItemSubmitEvidenceError("NOT_SUBMITTED", "429", False, status=429)
            raise AssertionError()
        def _r(k, r):
            try: c._run_work_item_submit(r)
            except Exception as e: er[k] = e
        ex = "execute_work_item_submit"; ms(cl, ex, _e); t1, t2 = [threading.Thread(target=_r, args=(k, r), daemon=True) for k, r in ((1, r1), (2, r2))]
        t1.start(); assert ent.wait(5); t2.start(); cl.time.sleep(0.08); assert cs == [i1["attempt_id"]] and 2 not in er
        rel.set(); t1.join(5); t2.join(5); assert not (t1.is_alive() or t2.is_alive()) and cs == [i1["attempt_id"]] and er[1].code == er[2].code == "RESOURCE_EXHAUSTED" and er[2].retryable
        with db_connection(c._connect()) as db: assert db.execute("SELECT state FROM chatgpt_work_item_submit_receipts WHERE job_id=?", (i2["job_id"],)).fetchone()[0] == "PREPARED"
        ms(c, "_get_account_submit_lock", lambda _a: type("B", (), {"__enter__": lambda s: (_ for _ in ()).throw(cl.LockTimeout("x")), "__exit__": lambda *a: False})()); ms(cl, ex, lambda *a, **k: (_ for _ in ()).throw(AssertionError()))
        with pytest.raises(SessionOpsError) as exc: c._run_work_item_submit(r2)
        assert exc.value.code == "DEPENDENCY_UNAVAILABLE" and exc.value.retryable
    finally: rel.set(); c.stop()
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


def test_authority_submit_schema_all_absent_returns_false():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    try:
        assert _call_in_flight(conn) is False
    finally:
        conn.close()


@pytest.mark.parametrize("present_count", [1, 2])
def test_authority_submit_schema_any_partial_table_set_fails_closed(present_count):
    from itertools import combinations

    names = tuple(_QUEUE_SCHEMA_COLUMNS)
    for present in combinations(names, present_count):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        try:
            _make_authority_queue_schema(conn, present=present)
            with pytest.raises(AuthorityError, match="queue schema is incomplete"):
                _call_in_flight(conn)
        finally:
            conn.close()


def test_authority_submit_schema_complete_empty_queue_returns_false():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    try:
        _make_authority_queue_schema(conn)
        assert _call_in_flight(conn) is False
    finally:
        conn.close()


@pytest.mark.parametrize(
    "table,column",
    [
        ("chatgpt_work_item_attempts", column)
        for column in sorted(_QUEUE_SCHEMA_COLUMNS["chatgpt_work_item_attempts"])
    ] + [
        ("chatgpt_jobs", column)
        for column in sorted(_QUEUE_SCHEMA_COLUMNS["chatgpt_jobs"])
    ] + [
        ("chatgpt_work_item_submit_receipts", column)
        for column in sorted(_QUEUE_SCHEMA_COLUMNS["chatgpt_work_item_submit_receipts"])
    ],
)
def test_authority_submit_schema_each_required_column_is_checked(table, column):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    try:
        _make_authority_queue_schema(conn, missing_column=(table, column))
        with pytest.raises(AuthorityError, match="queue schema is incomplete"):
            _call_in_flight(conn)
    finally:
        conn.close()


@pytest.mark.parametrize(
    "http_status,certainty_code,expected_receipt",
    [
        (403, "NOT_SUBMITTED", "OUTCOME_UNKNOWN"),
        (429, "OUTCOME_UNKNOWN", "OUTCOME_UNKNOWN"),
        (500, "OUTCOME_UNKNOWN", "OUTCOME_UNKNOWN"),
        (418, "OUTCOME_UNKNOWN", "OUTCOME_UNKNOWN"),
    ],
)
def test_post_started_http_rejection_certainty_never_downgrades_receipt(
    tmp_path, monkeypatch, http_status, certainty_code, expected_receipt
):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    try:
        intent = submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
        row = client._claim_job(intent["job_id"])
        assert row is not None

        class FakeSession:
            def close(self):
                pass

        api = type("FakeAPI", (), {"session": FakeSession()})()
        monkeypatch.setattr(client._cli, "ChatGPTAPI", lambda **_kwargs: api)

        def rejected_after_post(*_args, before_post=None, **_kwargs):
            before_post()
            raise client._cli.WorkItemSubmitEvidenceError(
                certainty_code, "HTTP %s" % http_status,
                certainty_code == "OUTCOME_UNKNOWN", status=http_status,
            )

        monkeypatch.setattr(client._cli, "execute_work_item_submit", rejected_after_post)
        with pytest.raises(SessionOpsError) as exc:
            client._run_work_item_submit(row)
        assert exc.value.code == certainty_code
        client._record_job_failure(
            intent["job_id"], exc.value.code,
            unknown=(exc.value.code == "OUTCOME_UNKNOWN"),
        )
        with db_connection(client._connect()) as conn:
            job = conn.execute(
                "SELECT status,error_json,outcome_unknown FROM chatgpt_jobs WHERE job_id=?",
                (intent["job_id"],),
            ).fetchone()
            receipt = conn.execute(
                "SELECT state FROM chatgpt_work_item_submit_receipts WHERE job_id=?",
                (intent["job_id"],),
            ).fetchone()
        assert job["status"] == "failed"
        assert job["outcome_unknown"] == 1
        assert json.loads(job["error_json"])["code"] == "OUTCOME_UNKNOWN"
        assert receipt["state"] == expected_receipt
    finally:
        client.stop()
