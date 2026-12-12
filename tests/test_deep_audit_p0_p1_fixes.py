import ast
import hashlib
import inspect
import json
import os
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import scripts.chatgpt_send as send
import scripts.chatgpt_send_pkg.chat_creation as chat_creation
import src.session_ops.chatgpt_direct_client as direct
import src.session_ops.direct_client_pkg.database_schema as database_schema
import src.session_ops.mcp_server as mcp
import scripts.chatgpt_send_pkg.chat_creation as chat_creation
from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient


def _make_client(tmp_path, *, enable_async_harvest=False):
    tmp_path.mkdir(parents=True, exist_ok=True)
    os.chmod(tmp_path, 0o700)
    accounts = tmp_path / "accounts"
    for name in ("acct1", "acct2", "acct4"):
        root = accounts / name
        root.mkdir(parents=True, exist_ok=True)
        (root / "cookies.json").write_text(
            json.dumps([{"name": "session", "value": "test",
                         "domain": ".chatgpt.com"}]), encoding="utf-8")
        (root / "access_token.txt").write_text("test-token", encoding="utf-8")
    return ChatGPTDirectClient(
        tmp_path / "mcp.sqlite3",
        repository_root=Path(__file__).resolve().parents[1],
        accounts_dir=accounts,
        runtime_dir=tmp_path / "runtime",
        enable_async_harvest=enable_async_harvest,
    )


def _insert_job(conn, job_id, *, status, phase, prompt_path=None):
    conn.execute(
        """INSERT INTO chatgpt_jobs
        (job_id,tenant_id,principal_id,operation,idempotency_key,status,
         conversation_id,requested_account,resolved_account,prompt_path,
         created_at,started_at,completed_at,result_json,error_json,
         outcome_unknown,terminal_version,arguments_json,active_attempt_id,
         payload_hash,phase,harvest_after,harvest_attempts,submitted_at,
         base_asst_count)
        VALUES(?,?,?,?,?,?,NULL,?,?,?, ?,NULL,NULL,NULL,NULL,?,1,?,NULL,
               ?,?,NULL,0,?,0)""",
        (job_id, "tenant-a", "principal-a", "session.create", job_id,
         status, "acct1", None, prompt_path, "2026-01-01T00:00:00Z",
         1 if status == "failed" else 0, "{}",
         hashlib.sha256(job_id.encode()).hexdigest(), phase,
         "2026-01-01T00:00:00Z"),
    )


def _insert_receipt(conn, job_id, attempt_id, *, state="SUBMITTED"):
    conn.execute(
        "INSERT INTO chatgpt_session_create_attempts(attempt_id,job_id,created_at) "
        "VALUES(?,?,?)", (attempt_id, job_id, "2026-01-01T00:00:00Z"))
    conn.execute(
        """INSERT INTO chatgpt_session_create_receipts
        (attempt_id,job_id,tenant_id,principal_id,requested_account,account,
         state,user_message_id,submitted_at,http_status,conversation_id,
         archive_path,archive_sha256,archive_size,created_at)
        VALUES(?,?,?,?,?,?,?,?,?,200,NULL,NULL,NULL,NULL,?)""",
        (attempt_id, job_id, "tenant-a", "principal-a", "acct1", "acct1",
         state, "user-message-" + job_id, "2026-01-01T00:00:00Z",
         "2026-01-01T00:00:00Z"))
    conn.execute("UPDATE chatgpt_jobs SET active_attempt_id=? WHERE job_id=?",
                 (attempt_id, job_id))


def _job_row(client, job_id):
    with client._connect() as conn:
        return conn.execute(
            "SELECT * FROM chatgpt_jobs WHERE job_id=?", (job_id,)
        ).fetchone()


def test_p0_1_startup_recovery_respects_outcome_unknown_reconciliation(tmp_path, monkeypatch):
    client = _make_client(tmp_path)
    try:
        with client._connect() as conn:
            for job_id in ("job-a", "job-b"):
                _insert_job(conn, job_id, status="failed", phase="completed")
                _insert_receipt(conn, job_id, "attempt-" + job_id,
                                state="OUTCOME_UNKNOWN")
            conn.execute(
                """INSERT INTO chatgpt_job_reconciliations
                (job_id,account_id,user_message_id,submitted_at,http_status,
                 state,next_probe_at,probe_attempts,lease_holder,
                 lease_fencing_token,last_error,updated_at)
                VALUES(?,?,?,?,200,'outcome_unknown',?,0,NULL,NULL,NULL,?)""",
                ("job-a", "acct1", "user-message-job-a",
                 "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z",
                 "2026-01-01T00:00:00Z"))
    finally:
        client.stop()

    monkeypatch.setattr(ChatGPTDirectClient, "_recover_queued_jobs", lambda self: None)
    client = _make_client(tmp_path)
    try:
        assert _job_row(client, "job-a")["status"] == "failed"
        assert _job_row(client, "job-a")["outcome_unknown"] == 1
        assert _job_row(client, "job-b")["status"] == "queued"
    finally:
        client.stop()


def _insert_running_create(client, job_id, prompt):
    with client._connect() as conn:
        _insert_job(conn, job_id, status="running", phase="reconciling",
                    prompt_path=str(prompt))
        _insert_receipt(conn, job_id, "attempt-" + job_id)
    return _job_row(client, job_id)


class _RateLimited(Exception):
    status = 429


@pytest.mark.parametrize("mode", ["cooldown", "http_429"])
def test_p0_2_reconcile_429_or_cooldown_defers_to_pending(
        tmp_path, monkeypatch, mode):
    client = _make_client(tmp_path, enable_async_harvest=True)
    try:
        prompt = tmp_path / "prompt.txt"
        prompt.write_text("test prompt", encoding="utf-8")
        row = _insert_running_create(client, "job-" + mode, prompt)

        if mode == "cooldown":
            client._harvest_account_cooldowns["acct1"] = time.time() + 120
        else:
            monkeypatch.setattr(client._cli, "ChatGPTAPI", lambda **kwargs: object())
            monkeypatch.setattr(client._cli, "load_prompt_text", lambda path: "test prompt")

            def rate_limit(*args, **kwargs):
                raise _RateLimited("rate limited")

            monkeypatch.setattr(client._cli, "reconcile_session_create", rate_limit)

        result = client._reconcile_session_create(row, reconcile_lease=None)
        assert result["_reconcile_pending"] is True
        with client._connect() as conn:
            job = conn.execute(
                "SELECT phase FROM chatgpt_jobs WHERE job_id=?",
                (row["job_id"],)).fetchone()
            rec = conn.execute(
                "SELECT state FROM chatgpt_job_reconciliations WHERE job_id=?",
                (row["job_id"],)).fetchone()
        assert job["phase"] == "RECONCILE_PENDING"
        assert rec is not None and rec["state"] == "pending"
    finally:
        client.stop()


def _method_nodes(module, name):
    tree = ast.parse(inspect.getsource(module))
    return [n for n in ast.walk(tree)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
            and n.name == name]


def test_p1_1_auth_unavailable_is_single_bool_and_fail_closed(
        tmp_path, monkeypatch):
    client = _make_client(tmp_path)
    try:
        assert len(_method_nodes(database_schema, "_mark_account_auth_unavailable")) == 1
        method = ChatGPTDirectClient._mark_account_auth_unavailable
        assert method.__annotations__.get("return") in (bool, "bool")
        assert client._mark_account_auth_unavailable("../invalid", "401") is False

        state = {"unavailable": {}}
        mutate = Mock(side_effect=lambda fn: (fn(state), state)[1])
        mark = Mock()
        monkeypatch.setattr(client._cli, "mutate_rotation", mutate)
        monkeypatch.setattr(client._cli, "mark_unavailable", mark)
        assert client._mark_account_auth_unavailable("acct1", "401") is True
        mutate.assert_called_once()
        mark.assert_called_once()

        monkeypatch.setattr(
            client._cli,
            "mutate_rotation",
            Mock(side_effect=RuntimeError("rotation unavailable")),
        )
        assert client._mark_account_auth_unavailable("acct1", "401") is True
    finally:
        client.stop()


def test_p1_2_submitted_advances_cursor_without_recording(monkeypatch):
    monkeypatch.setattr(send, "load_rotation", lambda: {
        "cursor": 0, "unavailable": {}, "operator_disabled": [],
    })
    monkeypatch.setattr(send, "purge_expired", lambda state: False)
    monkeypatch.setattr(send, "_rotation_primary",
                        lambda primary_pool=None: ["acct1", "acct2"])
    state = {"cursor": 0, "unavailable": {}, "operator_disabled": []}
    monkeypatch.setattr(send, "mutate_rotation",
                        lambda fn: (fn(state), state)[1])
    monkeypatch.setattr(send, "rotation_plan", lambda *a, **k: ["acct1"])
    monkeypatch.setattr(send, "_attempt_create", lambda *a, **k: (200, None))
    record = Mock()
    monkeypatch.setattr(send, "record_conv", record)
    result = {}
    code = send.create_chat_rotating(
        "unused", work_item_context={"return_after_submitted": True},
        result_out=result)
    assert code == 0
    assert result["terminal_cause"] == "RECONCILE_PENDING"
    assert state["cursor"] == 1
    record.assert_not_called()


def test_p1_3_proxy_pool_anchor_and_requirements_account(monkeypatch):
    monkeypatch.setenv("CHATGPT_PROXY_PORT_POOL", "http://127.0.0.1:7901-7904")
    monkeypatch.setattr(send, "_rotation_primary",
                        lambda: ["acct1", "acct2", "acct3", "acct4"])
    monkeypatch.setattr(send, "load_rotation", lambda: {"unavailable": {}})
    monkeypatch.setattr(send, "is_unavailable", lambda state, account: False)
    monkeypatch.setattr(send, "_usable_pool_ports", lambda *a, **k: [
        "http://127.0.0.1:7901", "http://127.0.0.1:7903",
        "http://127.0.0.1:7904"])
    monkeypatch.setattr(send, "load_proxy_config", lambda: {})
    expected = {"acct1": 7901, "acct2": 7903,
                "acct3": 7903, "acct4": 7904}
    for account, port in expected.items():
        info = send.resolve_proxy_info(account=account)
        assert info["url"].endswith(":" + str(port))

    source = inspect.getsource(chat_creation)
    marker = 'if failure_stage == "requirements" and status == 403'
    assert marker in source
    branch = source[source.index(marker):source.index(marker) + 1200]
    assert "resolve_proxy_info(account=name)" in branch


def test_p1_4_orphan_metrics_and_bounded_workers(tmp_path, monkeypatch):
    client = _make_client(tmp_path)
    try:
        with client._connect() as conn:
            for job_id in ("orphan-p", "orphan-l"):
                _insert_job(conn, job_id, status="failed", phase="completed")
            for job_id, state, attempts in (
                ("orphan-p", "pending", 3), ("orphan-l", "leased", 2)):
                conn.execute(
                    """INSERT INTO chatgpt_job_reconciliations
                    (job_id,account_id,user_message_id,submitted_at,http_status,
                     state,next_probe_at,probe_attempts,lease_holder,
                     lease_fencing_token,last_error,updated_at)
                    VALUES(?,?,?, ?,200,?,?,?,NULL,NULL,NULL,?)""",
                    (job_id, "acct1", "msg-" + job_id,
                     "2026-01-01T00:00:00Z", state,
                     "2026-01-01T00:00:00Z", attempts,
                     "2026-01-01T00:00:00Z"))
        metrics = client._reconciliation_metrics_snapshot()
        assert metrics["orphaned"] == 2
        assert metrics["outstanding"] == 0
    finally:
        client.stop()

    monkeypatch.delenv("SO_MCP_CHATGPT_READ_WORKERS", raising=False)
    assert mcp._bounded_chatgpt_read_workers() == 4
    for raw, expected in (("1", 1), ("16", 16), ("99", 16),
                          ("0", 1), ("bad", 4)):
        monkeypatch.setenv("SO_MCP_CHATGPT_READ_WORKERS", raw)
        assert mcp._bounded_chatgpt_read_workers() == expected


def test_defer_reconciliation_rejects_non_running_job_without_mutation(
    tmp_path, monkeypatch
):
    client = _make_client(tmp_path)
    try:
        job_id = "job-failed"
        with client._connect() as conn:
            _insert_job(
                conn, job_id, status="failed", phase="completed"
            )
            _insert_receipt(conn, job_id, "attempt-1")

        row = _job_row(client, job_id)
        receipt = {
            "account": "acct1",
            "user_message_id": "msg-1",
            "submitted_at": "2026-01-01T00:00:00Z",
        }
        with pytest.raises(direct.SessionOpsError) as exc_info:
            client._defer_session_create_reconciliation(
                row, receipt, next_probe_at=time.time() + 60.0
            )

        assert exc_info.value.code == "OUTCOME_UNKNOWN"
        with client._connect() as conn:
            job = conn.execute(
                "SELECT phase FROM chatgpt_jobs WHERE job_id=?", (job_id,)
            ).fetchone()
            reconciliation = conn.execute(
                "SELECT state FROM chatgpt_job_reconciliations WHERE job_id=?",
                (job_id,),
            ).fetchone()
        assert job["phase"] == "completed"
        assert reconciliation is None
    finally:
        client.stop()


def test_defer_reconciliation_rejects_terminal_state_without_mutation(
    tmp_path, monkeypatch
):
    client = _make_client(tmp_path)
    try:
        job_id = "job-outcome-unknown"
        with client._connect() as conn:
            _insert_job(
                conn, job_id, status="running", phase="reconciling"
            )
            _insert_receipt(conn, job_id, "attempt-1")
            conn.execute(
                """
                INSERT INTO chatgpt_job_reconciliations (
                    job_id, account_id, user_message_id, submitted_at,
                    http_status, state, next_probe_at, probe_attempts,
                    updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id, "acct1", "msg-1",
                    "2026-01-01T00:00:00Z", 200, "outcome_unknown",
                    "2026-01-01T00:01:00Z", 0,
                    "2026-01-01T00:00:00Z",
                ),
            )

        row = _job_row(client, job_id)
        receipt = {
            "account": "acct1",
            "user_message_id": "msg-1",
            "submitted_at": "2026-01-01T00:00:00Z",
        }
        with pytest.raises(direct.SessionOpsError) as exc_info:
            client._defer_session_create_reconciliation(
                row, receipt, next_probe_at=time.time() + 60.0
            )

        assert exc_info.value.code == "OUTCOME_UNKNOWN"
        with client._connect() as conn:
            job = conn.execute(
                "SELECT phase FROM chatgpt_jobs WHERE job_id=?", (job_id,)
            ).fetchone()
            reconciliation = conn.execute(
                "SELECT state FROM chatgpt_job_reconciliations WHERE job_id=?",
                (job_id,),
            ).fetchone()
        assert job["phase"] == "reconciling"
        assert reconciliation["state"] == "outcome_unknown"
    finally:
        client.stop()
