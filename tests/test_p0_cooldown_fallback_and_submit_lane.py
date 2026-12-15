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
        for _ in range(4):
            client._record_harvest_incomplete_200("acct1", gen)
            assert client._get_harvest_rate_limit_strikes("acct1") == 2
        # Even 5 clean 200s before 300s have elapsed must not decay strikes.
        client._record_harvest_incomplete_200("acct1", gen)
        assert client._get_harvest_rate_limit_strikes("acct1") == 2
        # Once >= 300s have elapsed and clean_streaks >= 5, decay by 1 strike.
        client._harvest_account_last_429["acct1"] -= 301.0
        client._record_harvest_incomplete_200("acct1", gen)
        assert client._get_harvest_rate_limit_strikes("acct1") == 1
    finally:
        client.stop()


def test_harvest_clamp_orders_fair_round_robin(tmp_path: Path):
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
            # Fair round-robin: the job with the earlier harvest_after (cgj_starved)
            # must be scheduled ahead of cgj_head to prevent FIFO head-of-line starvation.
            assert starved["harvest_after"] < head["harvest_after"]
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


def test_429_quarantine_across_restart(tmp_path: Path):
    c = _make_client(tmp_path)
    try:
        t0, cd, sc, hc, d = time.time(), c._cooldown_bound_account_after_429, c._get_submit_cooldown_until, c._get_harvest_cooldown_until, c._cli.COOLDOWN_429
        assert cd("acct2", cooldown_seconds=float("nan"), scope="submit") and t0 + d - 2 <= sc("acct2") <= t0 + d + 5
        assert cd("acct2", cooldown_seconds=600, scope="harvest") and hc("acct2") >= t0 + 599
        with c._connect() as q: q.execute("CREATE TRIGGER fh BEFORE INSERT ON chatgpt_account_cooldowns BEGIN SELECT RAISE(ABORT,'x'); END")
        assert not cd("acct1", cooldown_seconds=75, scope="harvest") and hc("acct1") > time.time() and sc("acct1") <= time.time() and "acct1" not in c._active_accounts()
        with c._connect() as q:
            assert not q.execute("SELECT 1 FROM chatgpt_account_cooldowns WHERE account='acct1'").fetchone()
            assert q.execute("SELECT state FROM chatgpt_account_health WHERE account='acct1'").fetchone()[0] == "cooldown_persistence_failed"
            q.execute("DROP TABLE chatgpt_submit_account_cooldowns")
        assert not cd("acct2", cooldown_seconds=7200, scope="submit") and time.time() + 3500 <= c._emergency_quarantine_deadlines["acct2"] <= time.time() + 3605
    finally: c.stop()
    r = ChatGPTDirectClient(c.database_path, repository_root=c.repository_root, accounts_dir=c.accounts_dir, runtime_dir=c.runtime_dir)
    try:
        assert not ({"acct1", "acct2"} & set(r._active_accounts())) and r._get_submit_cooldown_until("acct1") <= time.time()
        with patch.object(r, "_refresh_emergency_quarantine", wraps=r._refresh_emergency_quarantine) as mr:
            assert r._admissible_accounts(["acct1", "acct2"]) == [] and mr.call_count == 1
    finally: r.stop()


def test_cross_process_quarantine(tmp_path: Path):
    import subprocess, sys
    wa, po = _make_client(tmp_path), patch.object
    wb = lambda a: subprocess.run([sys.executable, "-c", f"from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient as C;c=C({str(wa.database_path)!r},repository_root={str(wa.repository_root)!r},accounts_dir={str(wa.accounts_dir)!r},runtime_dir={str(wa.runtime_dir)!r},execution_mode='gateway');assert not c._cooldown_bound_account_after_429({a!r},cooldown_seconds=90,scope='submit');c.stop()"], check=True)
    def _blk(fn):
        try: fn(); assert False
        except SessionOpsError as e: assert e.code == "RESOURCE_EXHAUSTED" and not e.retryable
    try:
        with wa._connect() as q: q.execute("CREATE TRIGGER fs BEFORE INSERT ON chatgpt_submit_account_cooldowns BEGIN SELECT RAISE(ABORT,'x'); END")
        wa._store_owner("c1", "t1", "p1", "acct1")
        o, hit, kw = wa._get_account_submit_lock, set(), dict(tenant_id="t1", principal_id="p1", requested="auto", prompt_path=str(tmp_path / "p.txt"))
        hook = lambda t, a: lambda x: (hit.add(t) or wb(a) if t not in hit else None, o(x))[1]
        sr, cr, pools = {"job_id": "j1", "operation": "session.send", "conversation_id": "c1"}, {"job_id": "j2", "active_attempt_id": "a1"}, []
        s, cr_fn, cl = lambda: wa._run_session_send(sr, **kw), lambda: wa._run_session_create(cr, **kw), wa._cli
        with po(wa, "_get_account_submit_lock", side_effect=hook("s", "acct1")), po(cl, "send_prompt") as ms: _blk(s); ms.assert_not_called()
        wa._emergency_quarantine_path.unlink(missing_ok=True); wa._emergency_unavailable_accounts.clear()
        with po(cl, "send_prompt") as ms: _blk(s); ms.assert_not_called()
        with wa._db_lock, wa._connect() as q: q.execute("UPDATE chatgpt_account_health SET state='active',reason='' WHERE account='acct1'")
        with po(wa, "_get_account_submit_lock", side_effect=hook("c", "acct1")), po(cl, "create_chat_rotating", new=lambda _p, primary_pool=None, **_: pools.append(list(primary_pool or ())) or 4):
            try: cr_fn()
            except SessionOpsError as e: assert e.code == "DEPENDENCY_UNAVAILABLE"
        assert pools == [["acct2"]]
        wb("acct2")
        with po(wa, "_validate_create_account", return_value=("acct1", "acct2")), po(cl, "create_chat_rotating") as mc: _blk(cr_fn); mc.assert_not_called()
    finally: wa.stop()
