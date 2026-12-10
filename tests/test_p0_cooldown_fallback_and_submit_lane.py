from __future__ import annotations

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
        assert client._record_submit_rate_limit("acct1", future)
        assert client._record_submit_rate_limit("acct2", future)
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


def test_snapshot_refresh_200_uses_gradual_strike_decay(tmp_path: Path):
    client = _make_client(tmp_path)
    try:
        client._record_harvest_rate_limit("acct1")
        client._record_harvest_rate_limit("acct1")
        assert client._get_harvest_rate_limit_strikes("acct1") == 2
        gen = client._get_harvest_rate_limit_generation("acct1")
        client._record_harvest_incomplete_200("acct1", gen)
        assert client._get_harvest_rate_limit_strikes("acct1") == 2
        client._record_harvest_incomplete_200("acct1", gen)
        assert client._get_harvest_rate_limit_strikes("acct1") == 1
    finally:
        client.stop()


def test_harvest_clamp_orders_oldest_job_first_edf(tmp_path: Path):
    client = _make_client(tmp_path)
    try:
        now_dt = datetime.now(timezone.utc)
        t_old = (now_dt - timedelta(seconds=200)).isoformat().replace("+00:00", "Z")
        t_new = (now_dt - timedelta(seconds=100)).isoformat().replace("+00:00", "Z")
        with client._db_lock, client._connect() as conn:
            for jid, created, ha in (
                ("cgj_head", t_old, (now_dt + timedelta(seconds=60)).isoformat().replace("+00:00", "Z")),
                ("cgj_starved", t_new, t_new),
            ):
                conn.execute(
                    "INSERT INTO chatgpt_jobs(job_id,tenant_id,principal_id,operation,status,phase,requested_account,resolved_account,conversation_id,idempotency_key,created_at,harvest_after) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (jid, "t1", "p1", "session.send", "running", "harvesting", "acct1", "acct1", f"conv-{jid}", f"idem-{jid}", created, ha),
                )
        client._record_harvest_rate_limit("acct1")
        with client._connect() as conn:
            head = conn.execute("SELECT harvest_after FROM chatgpt_jobs WHERE job_id='cgj_head'").fetchone()
            starved = conn.execute("SELECT harvest_after FROM chatgpt_jobs WHERE job_id='cgj_starved'").fetchone()
            # EDF fairness: the older job (t_old) must be scheduled ahead of the
            # newer job (t_new) after 429 cooldown even if its prior backoff was later.
            assert head["harvest_after"] < starved["harvest_after"]
    finally:
        client.stop()


def test_dispatch_queued_jobs_enforces_per_account_submit_lane(tmp_path: Path):
    client = _make_client(tmp_path)
    client.execution_mode = "worker"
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
    client.execution_mode = "worker"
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


def test_harvest_429_sqlite_failure_quarantines_across_restart(tmp_path: Path):
    client = _make_client(tmp_path)
    try:
        with client._connect() as conn:
            conn.execute("""
                CREATE TRIGGER fail_harvest_cooldown_insert
                BEFORE INSERT ON chatgpt_account_cooldowns
                BEGIN SELECT RAISE(ABORT, 'injected harvest cooldown write failure'); END
            """)
        assert client._cooldown_bound_account_after_429("acct1", cooldown_seconds=75, scope="harvest") is False
        assert client._get_harvest_cooldown_until("acct1") > time.time()
        assert client._get_submit_cooldown_until("acct1") <= time.time()
        assert "acct1" not in client._active_accounts()
        with client._connect() as conn:
            assert conn.execute(
                "SELECT 1 FROM chatgpt_account_cooldowns WHERE account='acct1'"
            ).fetchone() is None
            health = conn.execute(
                "SELECT state FROM chatgpt_account_health WHERE account='acct1'"
            ).fetchone()
        assert health["state"] == "cooldown_persistence_failed"
        database_path, repository_root = client.database_path, client.repository_root
        accounts_dir, runtime_dir = client.accounts_dir, client.runtime_dir
    finally:
        client.stop()

    restarted = ChatGPTDirectClient(
        database_path, repository_root=repository_root,
        accounts_dir=accounts_dir, runtime_dir=runtime_dir,
    )
    try:
        assert "acct1" not in restarted._active_accounts()
        assert restarted._get_submit_cooldown_until("acct1") <= time.time()
    finally:
        restarted.stop()


def test_long_retry_after_quarantine_marker_survives_restart_and_caps_overlimit(tmp_path: Path):
    client = _make_client(tmp_path)
    try:
        with client._connect() as conn:
            conn.execute("DROP TABLE chatgpt_submit_account_cooldowns")
        assert client._cooldown_bound_account_after_429("acct1", cooldown_seconds=7200, scope="submit") is False
        deadline = client._emergency_quarantine_deadlines["acct1"]
        assert time.time() + 3500.0 <= deadline <= time.time() + 3605.0
        database_path, repository_root = client.database_path, client.repository_root
        accounts_dir, runtime_dir = client.accounts_dir, client.runtime_dir
    finally:
        client.stop()

    restarted = ChatGPTDirectClient(
        database_path, repository_root=repository_root,
        accounts_dir=accounts_dir, runtime_dir=runtime_dir,
    )
    try:
        assert "acct1" not in restarted._active_accounts()
    finally:
        restarted.stop()


def test_harvest_429_honors_long_retry_after(tmp_path: Path):
    client = _make_client(tmp_path)
    try:
        before = time.time()
        assert client._cooldown_bound_account_after_429("acct1", cooldown_seconds=600, scope="harvest") is True
        assert client._get_harvest_cooldown_until("acct1") >= before + 599
    finally:
        client.stop()
