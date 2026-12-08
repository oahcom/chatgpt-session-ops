from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient, SessionOpsError


from tests.test_chatgpt_direct_client import make_client


def _make_client(tmp_path: Path, **kwargs) -> ChatGPTDirectClient:
    return make_client(tmp_path, **kwargs)


def test_session_create_auto_fails_fast_when_all_accounts_cooling(tmp_path: Path):
    client = _make_client(tmp_path)
    try:
        future = time.time() + 120.0
        client._persist_account_cooldown("acct1", future)
        client._persist_account_cooldown("acct2", future)
        with patch.object(client, "_validate_create_account", return_value=["acct1", "acct2"]):
            row = {"job_id": "cgj_test_1", "active_attempt_id": "att_1"}
            try:
                client._run_session_create(
                    row,
                    tenant_id="t1",
                    principal_id="p1",
                    requested="auto",
                    prompt_path=str(tmp_path / "prompt.txt"),
                )
                raise AssertionError("expected SessionOpsError")
            except SessionOpsError as exc:
                assert exc.code == "RESOURCE_EXHAUSTED"
                assert exc.retryable is True
    finally:
        client.stop()


def test_session_send_honors_harvest_cooldown_table(tmp_path: Path):
    client = _make_client(tmp_path)
    try:
        client._store_owner("conv-cd-1", "t1", "p1", "acct1")
        client._persist_account_cooldown("acct1", time.time() + 90.0)
        with (
            patch.object(client, "_active_accounts", return_value=["acct1"]),
            patch.object(client, "_load_rotation_state", return_value={}),
            patch.object(client._cli, "is_unavailable", return_value=False),
        ):
            row = {"job_id": "cgj_send_1", "conversation_id": "conv-cd-1"}
            try:
                client._run_session_send(
                    row,
                    tenant_id="t1",
                    principal_id="p1",
                    requested="auto",
                    prompt_path=str(tmp_path / "prompt.txt"),
                )
                raise AssertionError("expected SessionOpsError")
            except SessionOpsError as exc:
                assert exc.code == "RESOURCE_EXHAUSTED"
                assert exc.retryable is True
    finally:
        client.stop()


def test_gradual_strike_decay_instead_of_instant_wipe(tmp_path: Path):
    client = _make_client(tmp_path)
    try:
        client._record_harvest_rate_limit("acct1")
        client._record_harvest_rate_limit("acct1")
        assert client._get_harvest_rate_limit_strikes("acct1") == 2
        gen = client._get_harvest_rate_limit_generation("acct1")
        # First clean 200 only increments streak; second decays strikes from 2 -> 1 (not 0).
        client._record_harvest_incomplete_200("acct1", gen)
        assert client._get_harvest_rate_limit_strikes("acct1") == 2
        client._record_harvest_incomplete_200("acct1", gen)
        assert client._get_harvest_rate_limit_strikes("acct1") == 1
    finally:
        client.stop()


def test_harvest_clamp_orders_by_attempts_and_grants_probe_floor(tmp_path: Path):
    client = _make_client(tmp_path)
    try:
        now_dt = datetime.now(timezone.utc)
        old_ts = (now_dt - timedelta(seconds=1900)).isoformat().replace("+00:00", "Z")
        with client._db_lock, client._connect() as conn:
            for jid, attempts, deferrals in (("cgj_head", 10, 0), ("cgj_starved", 1, 5)):
                conn.execute(
                    "INSERT INTO chatgpt_jobs(job_id,tenant_id,principal_id,operation,status,phase,requested_account,resolved_account,conversation_id,idempotency_key,created_at,submitted_at,harvest_attempts,rate_limit_deferrals) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (jid, "t1", "p1", "session.send", "running", "harvesting", "acct1", "acct1", f"conv-{jid}", f"idem-{jid}", old_ts, old_ts, attempts, deferrals),
                )
        client._record_harvest_rate_limit("acct1")
        with client._connect() as conn:
            head = conn.execute("SELECT harvest_after FROM chatgpt_jobs WHERE job_id='cgj_head'").fetchone()
            starved = conn.execute("SELECT harvest_after FROM chatgpt_jobs WHERE job_id='cgj_starved'").fetchone()
            # Starved job (1 attempt) must get an earlier or equal harvest_after than head (10 attempts).
            assert starved["harvest_after"] <= head["harvest_after"]

        # Probe floor grace: starved job (1 attempt < 5, deferrals=5 > 0, elapsed=1900 < 2700)
        # must NOT be marked OUTCOME_UNKNOWN at 1800s; it should defer via cooldown instead.
        with client._connect() as conn:
            starved_row = conn.execute("SELECT * FROM chatgpt_jobs WHERE job_id='cgj_starved'").fetchone()
        client._harvest_one(starved_row)
        with client._connect() as conn:
            after = conn.execute("SELECT status FROM chatgpt_jobs WHERE job_id='cgj_starved'").fetchone()
            assert after["status"] == "running"
    finally:
        client.stop()


def test_dispatch_queued_jobs_enforces_per_account_submit_lane(tmp_path: Path):
    client = _make_client(tmp_path)
    client.execution_mode = 'worker'
    try:
        now_ts = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        client._store_owner("conv-lane-1", "t1", "p1", "acct1")
        client._store_owner("conv-lane-2", "t1", "p1", "acct1")
        with client._db_lock, client._connect() as conn:
            conn.execute(
                "INSERT INTO chatgpt_jobs(job_id,tenant_id,principal_id,operation,status,phase,requested_account,resolved_account,conversation_id,idempotency_key,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                ("cgj_submitting", "t1", "p1", "session.send", "running", "submitting", "auto", "acct1", "conv-lane-1", "idem-sub", now_ts),
            )
            conn.execute(
                "INSERT INTO chatgpt_jobs(job_id,tenant_id,principal_id,operation,status,phase,requested_account,conversation_id,idempotency_key,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                ("cgj_queued_same", "t1", "p1", "session.send", "queued", "queued", "auto", "conv-lane-2", "idem-q", now_ts),
            )
        with patch.object(client, "_dispatch_queued_work_item_job", return_value=True) as mock_disp:
            dispatched = client._dispatch_queued_jobs()
            assert dispatched == 0
            mock_disp.assert_not_called()
    finally:
        client.stop()


def test_dispatch_queued_jobs_does_not_starve_other_accounts_beyond_50_rows(tmp_path: Path):
    client = _make_client(tmp_path)
    client.execution_mode = 'worker'
    try:
        base_dt = datetime.now(timezone.utc)
        client._store_owner("conv-busy", "t1", "p1", "acct1")
        client._store_owner("conv-idle", "t1", "p1", "acct2")
        with client._db_lock, client._connect() as conn:
            t0 = base_dt.isoformat().replace("+00:00", "Z")
            conn.execute(
                "INSERT INTO chatgpt_jobs(job_id,tenant_id,principal_id,operation,status,phase,requested_account,resolved_account,conversation_id,idempotency_key,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                ("cgj_busy_sub", "t1", "p1", "session.send", "running", "submitting", "auto", "acct1", "conv-busy", "idem-busy", t0),
            )
            for idx in range(55):
                ts = (base_dt + timedelta(milliseconds=idx + 1)).isoformat().replace("+00:00", "Z")
                conn.execute(
                    "INSERT INTO chatgpt_jobs(job_id,tenant_id,principal_id,operation,status,phase,requested_account,conversation_id,idempotency_key,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (f"cgj_q_busy_{idx}", "t1", "p1", "session.send", "queued", "queued", "auto", "conv-busy", f"idem-qb-{idx}", ts),
                )
            ts_idle = (base_dt + timedelta(seconds=10)).isoformat().replace("+00:00", "Z")
            conn.execute(
                "INSERT INTO chatgpt_jobs(job_id,tenant_id,principal_id,operation,status,phase,requested_account,conversation_id,idempotency_key,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                ("cgj_q_idle", "t1", "p1", "session.send", "queued", "queued", "auto", "conv-idle", "idem-qi", ts_idle),
            )
        dispatched_ids = []
        with patch.object(client, "_dispatch_queued_work_item_job", side_effect=lambda jid: dispatched_ids.append(jid) or True):
            dispatched = client._dispatch_queued_jobs()
            assert dispatched == 1
            assert dispatched_ids == ["cgj_q_idle"]
    finally:
        client.stop()
