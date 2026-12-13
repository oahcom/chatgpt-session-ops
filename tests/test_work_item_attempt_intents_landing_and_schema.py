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
        with pytest.raises(SessionOpsError) as exc:
            restarted._run_work_item_submit(row)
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
        assert rotation["unavailable"]["acct1"]["ttl"] == 75
        assert "acct2" not in rotation["unavailable"]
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
    monkeypatch.setattr(
        restarted._cli, "mutate_rotation",
        lambda _mutator: (_ for _ in ()).throw(OSError("rotation persistence unavailable")),
    )
    monkeypatch.setattr(
        restarted._cli, "execute_work_item_submit",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("accepted reconciliation must not POST")),
    )

    try:
        with pytest.raises(SessionOpsError) as exc:
            restarted._run_work_item_submit(row)
        assert exc.value.code == "COOLDOWN_PERSISTENCE_FAILED"
        assert "quarantined" in str(exc.value)
        assert calls == ["GET"]
        assert restarted._account_health("acct1")[0] == "cooldown_persistence_failed"
        restarted._record_job_failure(intent["job_id"], exc.value.code, unknown=False)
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

def test_post_commit_dispatch_failure_preserves_committed_prompt_file(tmp_path, monkeypatch):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    try:
        def boom(_job_id):
            raise ValueError("unexpected post-commit dispatch failure")

        monkeypatch.setattr(client, "_dispatch_queued_work_item_job", boom)
        idem_key = str(uuid.uuid4())
        with pytest.raises(ValueError, match="unexpected post-commit dispatch failure"):
            client.prepare_work_item_submit_intent(
                tenant_id=principal.tenant_id,
                principal_id=principal.principal_id,
                work_item_id=work_item.work_item_id,
                conversation_id=conversation_id,
                prompt="durable prompt after commit",
                idempotency_key=idem_key,
                dispatch=True,
            )
        with db_connection(client._connect()) as conn:
            job = conn.execute(
                "SELECT job_id, status, prompt_path FROM chatgpt_jobs WHERE idempotency_key=?",
                (idem_key,),
            ).fetchone()
        assert job is not None
        assert job["status"] == "queued"
        assert job["prompt_path"]
        assert Path(job["prompt_path"]).is_file()
        ctx = client.work_item_attempt_context(job["job_id"])
        assert ctx["_prompt_text"] == "durable prompt after commit"
    finally:
        client.stop()
