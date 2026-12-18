"""Regression tests for P0 session.create HTTP 200 reconcile & lease contention."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
from pathlib import Path
from types import SimpleNamespace
import uuid

import pytest

from scripts import chatgpt_send
from src.session_ops import chatgpt_direct_client as direct_mod
from src.session_ops.chatgpt_direct_client import (
    CHATGPT_CREATE_RECONCILE_TRANSIENT_MAX_ATTEMPTS,
    ChatGPTDirectClient,
    SessionOpsError,
)


def _make_client(tmp_path: Path, *, enable_async_harvest: bool = True) -> ChatGPTDirectClient:
    accounts_dir = tmp_path / "accounts"
    accounts_dir.mkdir(parents=True, exist_ok=True)
    return ChatGPTDirectClient(
        tmp_path / "state.db",
        repository_root=Path(__file__).resolve().parents[1],
        accounts_dir=accounts_dir,
        runtime_dir=tmp_path / "runtime",
        enable_async_harvest=enable_async_harvest,
    )


def _seed_session_create_job(
    client: ChatGPTDirectClient,
    tmp_path: Path,
    *,
    job_id: str | None = None,
    account: str = "acct1",
    conv_id: str | None = None,
    harvest_attempts: int = 0,
    phase: str = "RECONCILE_PENDING",
    with_reconciliation_row: bool = False,
    probe_attempts: int = 0,
) -> tuple[str, str, str, str]:
    job_id = job_id or f"cgj_{uuid.uuid4()}"
    attempt_id = f"att_{uuid.uuid4().hex[:12]}"
    user_msg_id = str(uuid.uuid4())
    conv_id = conv_id or str(uuid.uuid4())
    prompt_file = tmp_path / f"{job_id}.prompt.txt"
    prompt_file.write_text("hello from test", encoding="utf-8")
    now_ts = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    with client._connect() as conn:
        conn.execute(
            """INSERT INTO chatgpt_jobs (
                   job_id, tenant_id, principal_id, operation, idempotency_key, status, phase,
                   conversation_id, resolved_account, active_attempt_id,
                   prompt_path, harvest_attempts, created_at
               ) VALUES (?, 't1', 'p1', 'session.create', ?, 'running', ?, ?, ?, NULL, ?, ?, ?)""",
            (
                job_id,
                f"idem-{job_id}",
                phase,
                conv_id,
                account,
                str(prompt_file),
                harvest_attempts,
                now_ts,
            ),
        )
        conn.execute(
            """INSERT INTO chatgpt_session_create_attempts (
                   attempt_id, job_id, created_at
               ) VALUES (?, ?, ?)""",
            (attempt_id, job_id, now_ts),
        )
        conn.execute(
            "UPDATE chatgpt_jobs SET active_attempt_id=? WHERE job_id=?",
            (attempt_id, job_id),
        )
        conn.execute(
            """INSERT INTO chatgpt_session_create_receipts (
                   job_id, attempt_id, tenant_id, principal_id, requested_account, account, state,
                   user_message_id, submitted_at, http_status, conversation_id, created_at
               ) VALUES (?, ?, 't1', 'p1', ?, ?, 'SUBMITTED', ?, ?, 200, ?, ?)""",
            (job_id, attempt_id, account, account, user_msg_id, now_ts, conv_id, now_ts),
        )
        if with_reconciliation_row:
            conn.execute(
                """INSERT INTO chatgpt_job_reconciliations (
                       job_id, account_id, user_message_id, submitted_at, http_status,
                       state, probe_attempts, next_probe_at, updated_at
                   ) VALUES (?, ?, ?, ?, 200, 'pending', ?, ?, ?)""",
                (job_id, account, user_msg_id, now_ts, probe_attempts, now_ts, now_ts),
            )
        conn.commit()
    return job_id, attempt_id, user_msg_id, conv_id


def _make_mapping_body(
    user_msg_id: str,
    prompt_text: str,
    *,
    assistant_msg_id: str = "asst-1",
    assistant_text: str = "partial answer",
    assistant_status: str | None = "in_progress",
    end_turn: bool | None = False,
    recipient: str | None = "all",
) -> str:
    asst_msg = {
        "id": assistant_msg_id,
        "author": {"role": "assistant"},
        "create_time": 1700000002.0,
        "content": {"content_type": "text", "parts": [assistant_text]},
        "recipient": recipient,
    }
    if assistant_status is not None:
        asst_msg["status"] = assistant_status
    if end_turn is not None:
        asst_msg["end_turn"] = end_turn
    payload = {
        "current_node": assistant_msg_id,
        "mapping": {
            "root": {"id": "root", "parent": None, "children": [user_msg_id], "message": None},
            user_msg_id: {
                "id": user_msg_id,
                "parent": "root",
                "children": [assistant_msg_id],
                "message": {
                    "id": user_msg_id,
                    "author": {"role": "user"},
                    "create_time": 1700000001.0,
                    "content": {"content_type": "text", "parts": [prompt_text]},
                },
            },
            assistant_msg_id: {
                "id": assistant_msg_id,
                "parent": user_msg_id,
                "children": [],
                "message": asst_msg,
            },
        },
    }
    return json.dumps(payload)


class _StubAPI:
    def __init__(self, tmp_path: Path, body: str, *, complete: bool = True, reply: str = "partial answer"):
        self.account = "acct1"
        self.base_dir = tmp_path
        (tmp_path / "replies").mkdir(parents=True, exist_ok=True)
        self._body = body
        self._complete = complete
        self._reply = reply
        self.last_failure_retry_after = None

    def req(self, method: str, url: str, **kwargs):
        return 200, self._body

    def harvest_mapping_checked(self, raw_body: str):
        return self._reply, self._complete

    def save_reply(self, conv_id: str, prompt_label: str, reply: str, archive_key: str | None = None):
        key = f"create-{archive_key}" if archive_key else "000001"
        path = self.base_dir / "replies" / f"reply-{conv_id[:8]}-{key}.md"
        path.write_text(reply, encoding="utf-8")
        return str(path)


def test_work_item_reconcile_malformed_mapping_preserves_http_200(tmp_path: Path):
    prompt_file = tmp_path / "p.txt"
    prompt_file.write_text("hello", encoding="utf-8")
    conv_id = str(uuid.uuid4())
    api = _StubAPI(tmp_path, "{not-valid-json")

    with pytest.raises(chatgpt_send.WorkItemSubmitEvidenceError) as exc_info:
        chatgpt_send.reconcile_session_create(
            api,
            str(prompt_file),
            "hello",
            str(uuid.uuid4()),
            "2026-12-18T10:00:00Z",
            conversation_id=conv_id,
        )

    assert exc_info.value.status == 200
    assert exc_info.value.in_progress is False
    assert "candidate conversation mapping is malformed" in str(exc_info.value)


def test_work_item_reconcile_distinguishes_in_progress_200_from_terminal_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    prompt_file = tmp_path / "p.txt"
    prompt_file.write_text("hello", encoding="utf-8")
    conv_id = str(uuid.uuid4())
    user_msg_id = str(uuid.uuid4())

    # 1. Incomplete assistant reply -> status=200, in_progress=True
    body_incomplete = _make_mapping_body(user_msg_id, "hello", assistant_status="in_progress", end_turn=False)
    api_inc = _StubAPI(tmp_path, body_incomplete, complete=False, reply="")
    with pytest.raises(chatgpt_send.WorkItemSubmitEvidenceError) as exc_inc:
        chatgpt_send.reconcile_session_create(
            api_inc, str(prompt_file), "hello", user_msg_id, "2026-12-18T10:00:00Z", conversation_id=conv_id
        )
    assert exc_inc.value.status == 200
    assert exc_inc.value.in_progress is True

    # 2. Non-terminal assistant reply (finished_successfully, end_turn=False) -> status=200, in_progress=True
    body_nonterm = _make_mapping_body(
        user_msg_id, "hello", assistant_status="finished_successfully", end_turn=False
    )
    api_nonterm = _StubAPI(tmp_path, body_nonterm, complete=True, reply="partial answer")
    monkeypatch.setattr(
        chatgpt_send,
        "reply_digest",
        lambda _raw: {
            "chars": len("partial answer"),
            "sha256": hashlib.sha256(b"partial answer").hexdigest(),
        },
    )
    monkeypatch.setattr(chatgpt_send, "_verify_work_item_mapping", lambda *a, **kw: "asst-1")
    with pytest.raises(chatgpt_send.WorkItemSubmitEvidenceError) as exc_nt:
        chatgpt_send.reconcile_session_create(
            api_nonterm, str(prompt_file), "hello", user_msg_id, "2026-12-18T10:00:00Z", conversation_id=conv_id
        )
    assert exc_nt.value.status == 200
    assert exc_nt.value.in_progress is True

    # 3. Structural/error terminal status (status="error") -> status=200, in_progress=False
    body_err = _make_mapping_body(user_msg_id, "hello", assistant_status="error", end_turn=False)
    api_err = _StubAPI(tmp_path, body_err, complete=True, reply="partial answer")
    with pytest.raises(chatgpt_send.WorkItemSubmitEvidenceError) as exc_err:
        chatgpt_send.reconcile_session_create(
            api_err, str(prompt_file), "hello", user_msg_id, "2026-12-18T10:00:00Z", conversation_id=conv_id
        )
    assert exc_err.value.status == 200
    assert exc_err.value.in_progress is False


def test_reconcile_session_create_retries_in_progress_200_then_succeeds_and_fails_closed_when_exhausted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    client = _make_client(tmp_path, enable_async_harvest=True)
    try:
        job_id, _att, _uid, conv_id = _seed_session_create_job(
            client, tmp_path, harvest_attempts=0
        )
        incomplete_calls: list[tuple[str, int]] = []
        monkeypatch.setattr(
            client,
            "_record_harvest_incomplete_200",
            lambda acct, gen: incomplete_calls.append((acct, gen)),
        )
        monkeypatch.setattr(client, "_finalize_reconciled_create_in_db", lambda **kw: None)

        attempts_seen = {"n": 0}

        def _fake_reconcile(*args, **kwargs):
            attempts_seen["n"] += 1
            if attempts_seen["n"] == 1:
                raise chatgpt_send.WorkItemSubmitEvidenceError(
                    "OUTCOME_UNKNOWN",
                    "session.create assistant response is not terminal",
                    True,
                    status=200,
                    in_progress=True,
                )
            return {
                "account": "acct1",
                "conversation_id": conv_id,
                "reply": "final complete reply",
                "archive_path": str(tmp_path / "archive.md"),
                "archive_sha256": "0" * 64,
                "archive_size": 20,
            }

        monkeypatch.setattr(client._cli, "reconcile_session_create", _fake_reconcile)
        monkeypatch.setattr(client._cli, "ChatGPTAPI", lambda account: SimpleNamespace(account=account, session=None))

        with client._connect() as conn:
            row = dict(conn.execute("SELECT * FROM chatgpt_jobs WHERE job_id=?", (job_id,)).fetchone())

        with caplog.at_level(logging.INFO):
            first = client._reconcile_session_create(row, conversation_id=conv_id)
        assert first["_harvest_pending"] is True
        assert first["_transient_retry"] is True
        assert first["_in_progress_200"] is True
        assert len(incomplete_calls) == 1
        assert "chatgpt_create_reconcile_failed" not in caplog.text
        assert "chatgpt_create_reconcile_in_progress" in caplog.text

        # Second attempt succeeds
        second = client._reconcile_session_create(row, conversation_id=conv_id)
        assert second["_terminalized"] is True
        assert second["conversation_id"] == conv_id

        # Exhausted attempt fails closed with WARNING chatgpt_create_reconcile_failed
        job_id_ex, _, _, conv_id_ex = _seed_session_create_job(
            client,
            tmp_path,
            harvest_attempts=CHATGPT_CREATE_RECONCILE_TRANSIENT_MAX_ATTEMPTS,
        )
        monkeypatch.setattr(
            client._cli,
            "reconcile_session_create",
            lambda *a, **kw: (_ for _ in ()).throw(
                chatgpt_send.WorkItemSubmitEvidenceError(
                    "OUTCOME_UNKNOWN",
                    "session.create mapping does not contain a complete assistant reply",
                    True,
                    status=200,
                    in_progress=True,
                )
            ),
        )
        with client._connect() as conn:
            row_ex = dict(conn.execute("SELECT * FROM chatgpt_jobs WHERE job_id=?", (job_id_ex,)).fetchone())
        caplog.clear()
        with caplog.at_level(logging.WARNING), pytest.raises(SessionOpsError) as exc_ex:
            client._reconcile_session_create(row_ex, conversation_id=conv_id_ex)
        assert exc_ex.value.code == "OUTCOME_UNKNOWN"
        assert exc_ex.value.retryable is False
        assert exc_ex.value.status == 200
        assert "chatgpt_create_reconcile_failed" in caplog.text
    finally:
        client.stop()


def test_reconcile_session_create_malformed_200_fails_closed_immediately_with_status_200(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    client = _make_client(tmp_path, enable_async_harvest=True)
    try:
        job_id, _, _, conv_id = _seed_session_create_job(client, tmp_path, harvest_attempts=0)
        monkeypatch.setattr(client._cli, "ChatGPTAPI", lambda account: SimpleNamespace(account=account, session=None))
        monkeypatch.setattr(
            client._cli,
            "reconcile_session_create",
            lambda *a, **kw: (_ for _ in ()).throw(
                chatgpt_send.WorkItemSubmitEvidenceError(
                    "OUTCOME_UNKNOWN",
                    "candidate conversation mapping is malformed",
                    True,
                    status=200,
                    in_progress=False,
                )
            ),
        )
        with client._connect() as conn:
            row = dict(conn.execute("SELECT * FROM chatgpt_jobs WHERE job_id=?", (job_id,)).fetchone())
        with caplog.at_level(logging.WARNING), pytest.raises(SessionOpsError) as exc_info:
            client._reconcile_session_create(row, conversation_id=conv_id)
        assert exc_info.value.code == "OUTCOME_UNKNOWN"
        assert exc_info.value.retryable is False
        assert exc_info.value.status == 200
        assert "status=200" in caplog.text
        assert "status=None" not in caplog.text
    finally:
        client.stop()


def test_dispatch_due_reconciliations_yields_active_leased_account_without_exhausting_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    # Exercise dispatch synchronously; an enabled background loop races this assertion.
    client = _make_client(tmp_path, enable_async_harvest=False)
    try:
        # Seed two pending due reconciliation rows for acct1
        _seed_session_create_job(client, tmp_path, account="acct1", with_reconciliation_row=True)
        _seed_session_create_job(client, tmp_path, account="acct1", with_reconciliation_row=True)

        # Insert an active, unexpired lease for acct1 (simulating another active holder)
        future_ts = (datetime.now(timezone.utc) + timedelta(seconds=60)).isoformat(timespec="seconds").replace("+00:00", "Z")
        with client._connect() as conn:
            now_ts = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
            conn.execute(
                """INSERT INTO chatgpt_reconcile_leases (
                       account_id, lease_holder, fencing_token, expires_at, updated_at
                   ) VALUES ('acct1', 'other-worker', 7, ?, ?)""",
                (future_ts, now_ts),
            )
            conn.commit()

        submitted_accounts: list[str] = []

        class _ImmediateExecutor:
            def submit(self, fn, account):
                submitted_accounts.append(account)

        monkeypatch.setattr(client, "_get_harvest_executor", lambda: _ImmediateExecutor())

        with caplog.at_level(logging.WARNING):
            for _ in range(20):
                count = client._dispatch_due_reconciliations()
                assert count == 0

        assert submitted_accounts == []
        assert "acct1" not in client._reconciliation_lease_contention_backoff
        assert "chatgpt_reconciliation_lease_contention_budget_exhausted" not in caplog.text

        # Once the active lease is released, pending rows are immediately dispatched (no starvation/deadlock)
        with client._connect() as conn:
            conn.execute("DELETE FROM chatgpt_reconcile_leases WHERE account_id='acct1'")
            conn.commit()

        dispatched = client._dispatch_due_reconciliations()
        assert dispatched == 1
        assert submitted_accounts == ["acct1"]
    finally:
        client.stop()


def test_reconcile_session_create_claim_reschedules_in_progress_200_and_fails_closed_at_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    client = _make_client(tmp_path, enable_async_harvest=True)
    try:
        job_id, _att, _uid, conv_id = _seed_session_create_job(
            client, tmp_path, account="acct1", with_reconciliation_row=True, probe_attempts=0
        )
        monkeypatch.setattr(client._cli, "ChatGPTAPI", lambda account: SimpleNamespace(account=account, session=None))
        monkeypatch.setattr(
            client._cli,
            "reconcile_session_create",
            lambda *a, **kw: (_ for _ in ()).throw(
                chatgpt_send.WorkItemSubmitEvidenceError(
                    "OUTCOME_UNKNOWN",
                    "session.create assistant response is not terminal",
                    True,
                    status=200,
                    in_progress=True,
                )
            ),
        )
        fake_lease = SimpleNamespace(
            account_id="acct1",
            holder="holder-1",
            fencing_token=1,
            valid=lambda: True,
        )
        monkeypatch.setattr(client, "_reconciliation_claim_valid", lambda lease, jid: True)

        future_ts = (datetime.now(timezone.utc) + timedelta(seconds=60)).isoformat(timespec="seconds").replace("+00:00", "Z")
        now_ts = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        with client._connect() as conn:
            conn.execute(
                """INSERT INTO chatgpt_reconcile_leases (
                       account_id, lease_holder, fencing_token, expires_at, updated_at
                   ) VALUES ('acct1', 'holder-1', 1, ?, ?)""",
                (future_ts, now_ts),
            )
            conn.execute(
                "UPDATE chatgpt_job_reconciliations SET state='leased', lease_holder='holder-1', lease_fencing_token=1 WHERE job_id=?",
                (job_id,),
            )
            conn.commit()
            row = dict(
                conn.execute(
                    "SELECT r.*, j.operation, j.conversation_id FROM chatgpt_job_reconciliations r JOIN chatgpt_jobs j ON j.job_id=r.job_id WHERE r.job_id=?",
                    (job_id,),
                ).fetchone()
            )
            job = dict(conn.execute("SELECT * FROM chatgpt_jobs WHERE job_id=?", (job_id,)).fetchone())

        with caplog.at_level(logging.INFO):
            client._reconcile_session_create_claim(fake_lease, row, job, probe_started=0.0)

        assert "chatgpt_create_reconcile_failed" not in caplog.text
        assert "error_type=SessionCreateInProgress" in caplog.text
        assert "status=200" in caplog.text
        assert "UpstreamRateLimited" not in caplog.text
        with client._connect() as conn:
            rec = conn.execute(
                "SELECT state, probe_attempts FROM chatgpt_job_reconciliations WHERE job_id=?",
                (job_id,),
            ).fetchone()
            jrow = conn.execute("SELECT status FROM chatgpt_jobs WHERE job_id=?", (job_id,)).fetchone()
        assert rec["state"] == "pending"
        assert rec["probe_attempts"] == 1
        assert jrow["status"] == "running"

        # Now exhaust max attempts and verify explicit fail-closed to OUTCOME_UNKNOWN
        monkeypatch.setattr(direct_mod, "reconcile_max_attempts", lambda: 2)
        with client._connect() as conn:
            conn.execute(
                "UPDATE chatgpt_job_reconciliations SET state='leased', lease_holder='holder-1', lease_fencing_token=1, probe_attempts=1 WHERE job_id=?",
                (job_id,),
            )
            conn.commit()
            row2 = dict(
                conn.execute(
                    "SELECT r.*, j.operation, j.conversation_id FROM chatgpt_job_reconciliations r JOIN chatgpt_jobs j ON j.job_id=r.job_id WHERE r.job_id=?",
                    (job_id,),
                ).fetchone()
            )
        caplog.clear()
        with caplog.at_level(logging.INFO):
            client._reconcile_session_create_claim(fake_lease, row2, job, probe_started=0.0)

        assert "outcome=exhausted" in caplog.text
        assert "status=200" in caplog.text
        with client._connect() as conn:
            jrow2 = conn.execute(
                "SELECT status, outcome_unknown FROM chatgpt_jobs WHERE job_id=?", (job_id,)
            ).fetchone()
        assert jrow2["status"] == "failed"
        assert jrow2["outcome_unknown"] == 1
    finally:
        client.stop()
