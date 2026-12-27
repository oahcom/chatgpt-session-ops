"""Regression tests for session.send confirm_action pause short-circuit (#717)."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
import uuid

import pytest

from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient
from tests.test_p0_session_create_reconcile_200_and_lease import _make_confirm_action_mapping, _node


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _make_client(tmp_path: Path) -> ChatGPTDirectClient:
    accounts_dir = tmp_path / "accounts"
    (accounts_dir / "acct3").mkdir(parents=True, exist_ok=True)
    (accounts_dir / "acct3" / "access_token.txt").write_text("tok_acct3", encoding="utf-8")
    (accounts_dir / "acct3" / "cookies.json").write_text(
        json.dumps([{"name": "session", "value": "test", "domain": ".chatgpt.com"}]), encoding="utf-8"
    )
    client = ChatGPTDirectClient(
        tmp_path / "state.db",
        repository_root=Path(__file__).resolve().parents[1],
        accounts_dir=accounts_dir,
        runtime_dir=tmp_path / "runtime",
        enable_async_harvest=False,
    )
    client._harvest_account_min_interval_seconds = 0.0
    return client


def _seed_send_job(
    client: ChatGPTDirectClient,
    *,
    job_id: str,
    conv_id: str,
    status: str = "running",
    user_message_id: str | None = None,
    prompt_path: str | None = None,
    with_attempt: bool = False,
) -> None:
    ts = _now_iso()
    with client._connect() as conn:
        conn.execute(
            """INSERT INTO chatgpt_jobs(
                   job_id, tenant_id, principal_id, operation, idempotency_key,
                   status, conversation_id, requested_account, resolved_account,
                   created_at, started_at, phase, submitted_at, base_asst_count,
                   user_message_id, prompt_path, harvest_attempts
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, ?,0)""",
            (
                job_id, "t1", "p1", "session.send", str(uuid.uuid4()),
                status, conv_id, "acct3", "acct3" if status == "running" else None,
                ts, ts if status == "running" else None,
                "harvesting" if status == "running" else None,
                ts if status == "running" else None, 0, user_message_id, prompt_path,
            ),
        )
        if with_attempt:
            conn.execute(
                "INSERT INTO chatgpt_session_send_attempts(job_id,attempt_id,idempotency_key,state,created_at,updated_at) "
                "VALUES(?,?,?,'SUBMITTED',?,?)",
                (job_id, "ssa_" + uuid.uuid4().hex, "ik-" + job_id, ts, ts),
            )
        conn.commit()


def _fake_api(raw: str):
    return lambda account="acct3": SimpleNamespace(
        account=account,
        live_tail_once=lambda cid, timeout=90: (None, raw, 200, None),
        last_status=200,
        last_failure_status=None,
    )


@pytest.mark.parametrize("async_status", [None, 4])
@pytest.mark.parametrize("prompt_mode", ["present", "none", "missing"])
def test_harvest_one_short_circuits_session_send_confirm_action_pause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    async_status: int | None, prompt_mode: str,
):
    client = _make_client(tmp_path)
    conv_id, user_msg_id = str(uuid.uuid4()), str(uuid.uuid4())
    client._store_owner(conv_id, "t1", "p1", "acct3")
    prompt_file = tmp_path / "prompt.txt"
    prompt_file.write_text("run tool\n", encoding="utf-8")
    prompt_path = (
        str(prompt_file) if prompt_mode == "present"
        else str(tmp_path / "deleted.txt") if prompt_mode == "missing"
        else None
    )
    payload = _make_confirm_action_mapping(conv_id, user_msg_id, "run tool", with_partial=True)
    if async_status is not None:
        payload["mapping"]["confirm-node"]["message"]["metadata"]["async_status"] = async_status
    calls: dict[str, list] = {"clear": [], "events": [], "waiters": [], "wake": []}
    monkeypatch.setattr(client, "_clear_harvest_job_cooldown_wait", lambda jid: calls["clear"].append(jid))
    monkeypatch.setattr(client, "_notify_events_dispatcher", lambda: calls["events"].append(True))
    monkeypatch.setattr(client, "_notify_job_waiters", lambda: calls["waiters"].append(True))
    monkeypatch.setattr(client, "_dispatch_next_queued_session_send", lambda cid: calls["wake"].append(cid) or 1)
    monkeypatch.setattr(client._cli, "ChatGPTAPI", _fake_api(json.dumps(payload)))
    try:
        _seed_send_job(
            client, job_id="cgj_pause", conv_id=conv_id, user_message_id=user_msg_id,
            prompt_path=prompt_path, with_attempt=True,
        )
        _seed_send_job(client, job_id="cgj_queued", conv_id=conv_id, status="queued")
        with client._connect() as conn:
            row = conn.execute("SELECT * FROM chatgpt_jobs WHERE job_id='cgj_pause'").fetchone()
        with caplog.at_level(logging.WARNING):
            client._harvest_one(row)
        with client._connect() as conn:
            done = conn.execute("SELECT * FROM chatgpt_jobs WHERE job_id='cgj_pause'").fetchone()
            attempt = conn.execute("SELECT state FROM chatgpt_session_send_attempts WHERE job_id='cgj_pause'").fetchone()
        assert (done["status"], done["phase"], done["outcome_unknown"], done["harvest_attempts"]) == ("failed", "completed", 1, 1)
        assert json.loads(done["error_json"]) == {"code": "OUTCOME_UNKNOWN", "retryable": False}
        assert done["completed_at"] and attempt["state"] == "OUTCOME_UNKNOWN"
        assert calls == {"clear": ["cgj_pause"], "events": [True], "waiters": [True], "wake": [conv_id]}
        assert f"chatgpt_harvest_confirm_action_pause job_id=cgj_pause account=acct3 conv_id={conv_id} attempts=1" in caplog.text
        claimed = client._claim_job("cgj_queued")
        assert claimed is not None and claimed["job_id"] == "cgj_queued"
    finally:
        client.stop()


@pytest.mark.parametrize(
    "case",
    [
        "prior_turn_confirm",
        "wrong_conv_id",
        "duplicate_user_id",
        "wrong_prompt",
        "wrong_role",
        "wrong_status",
        "end_turn_false",
        "bad_jit_metadata",
        "cycle_lineage",
        "dangling_lineage",
        "malformed_json",
        "non_dict_mapping",
    ],
)
def test_harvest_one_confirm_action_negative_cases_keep_harvesting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str,
):
    client = _make_client(tmp_path)
    conv_id, user_msg_id, other_user = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    client._store_owner(conv_id, "t1", "p1", "acct3")
    prompt_path: str | None = None
    kw: dict = {}
    if case == "prior_turn_confirm":
        kw = {
            "confirm_parent": other_user,
            "extra_nodes": {other_user: _node(other_user, "root", "user", 1700000002.5, {"content_type": "text", "parts": ["later"]})},
        }
    elif case == "duplicate_user_id":
        kw = {"extra_nodes": {"dup-user": _node(user_msg_id, "root", "user", 1700000001.5, {"content_type": "text", "parts": ["run tool"]})}}
    elif case == "wrong_prompt":
        p = tmp_path / "wrong.txt"
        p.write_text("different prompt", encoding="utf-8")
        prompt_path = str(p)
    elif case == "wrong_role":
        kw = {"confirm_role": "assistant"}
    elif case == "end_turn_false":
        kw = {"confirm_end_turn": False}
    elif case == "bad_jit_metadata":
        kw = {"metadata": {"jit_plugin_data": {"from_server": []}}}
    elif case == "cycle_lineage":
        kw = {"confirm_parent": "confirm-node"}
    elif case == "dangling_lineage":
        kw = {"confirm_parent": "missing-parent"}
    payload = _make_confirm_action_mapping(conv_id, user_msg_id, "run tool", **kw)
    if case == "wrong_conv_id":
        payload["conversation_id"] = str(uuid.uuid4())
    elif case == "wrong_status":
        payload["mapping"]["confirm-node"]["message"]["status"] = "in_progress"
    raw = "{bad" if case == "malformed_json" else json.dumps({"conversation_id": conv_id, "mapping": []}) if case == "non_dict_mapping" else json.dumps(payload)
    monkeypatch.setattr(client._cli, "ChatGPTAPI", _fake_api(raw))
    try:
        _seed_send_job(
            client, job_id="cgj_neg", conv_id=conv_id, user_message_id=user_msg_id,
            prompt_path=prompt_path, with_attempt=True,
        )
        with client._connect() as conn:
            row = conn.execute("SELECT * FROM chatgpt_jobs WHERE job_id='cgj_neg'").fetchone()
        client._harvest_one(row)
        with client._connect() as conn:
            after = conn.execute("SELECT status, phase, outcome_unknown, harvest_attempts FROM chatgpt_jobs WHERE job_id='cgj_neg'").fetchone()
            attempt = conn.execute("SELECT state FROM chatgpt_session_send_attempts WHERE job_id='cgj_neg'").fetchone()
        assert (after["status"], after["phase"], after["outcome_unknown"], after["harvest_attempts"]) == ("running", "harvesting", 0, 1)
        assert attempt["state"] == "SUBMITTED"
    finally:
        client.stop()
