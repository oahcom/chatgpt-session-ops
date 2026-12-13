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
    assert ("acct1" in rotation["unavailable"]) is expect_cooldown
    if expect_cooldown:
        expected_ttl = 75 if retry_after_behavior == "valid" else client._cli.COOLDOWN_429
        assert rotation["unavailable"]["acct1"]["ttl"] == expected_ttl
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
    monkeypatch.setattr(client._cli, "mutate_rotation", lambda _mutator: {})
    monkeypatch.setattr(
        client,
        "_quarantine_account",
        lambda account, reason, **kwargs: quarantines.append(
            (account, reason, kwargs)
        ),
    )
    try:
        assert client._cooldown_bound_account_after_429(
            "acct1", cooldown_seconds=75
        ) is False
        assert len(quarantines) == 1
        account, reason, kwargs = quarantines[0]
        assert account == "acct1"
        assert "cooldown persistence failed" in reason
        assert kwargs["cooldown_seconds"] == 75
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
            "acct1", cooldown_seconds=3600
        ) is False
        assert len(lock_attempts) == 3
        assert len(quarantines) == 1
        account, reason, kwargs = quarantines[0]
        assert account == "acct1"
        assert "cooldown persistence failed" in reason
        assert kwargs["cooldown_seconds"] == 3600
    finally:
        client.stop()

def test_work_item_admission_rejects_pinned_account_in_429_cooldown(tmp_path):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    try:
        assert client._cooldown_bound_account_after_429("acct1") is True
        with pytest.raises(SessionOpsError) as exc:
            submit(client, principal, work_item, conversation_id, str(uuid.uuid4()))
        assert exc.value.code == "RESOURCE_EXHAUSTED"
        with db_connection(client._connect()) as conn:
            assert conn.execute("SELECT count(*) FROM chatgpt_jobs").fetchone()[0] == 0
    finally:
        client.stop()
