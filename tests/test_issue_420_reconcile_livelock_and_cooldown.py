"""Regression tests for Issue #420: reconcile 429 livelock, send cooldown TOCTOU, strike decay."""
from __future__ import annotations

from datetime import datetime, timezone
import os, tempfile, threading, time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from src.session_ops.direct_client_pkg.common import SessionOpsError
from tests.test_so_mcp_p2_speed import ClientTestCase


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _parse_iso(ts: str) -> float:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()


class TestIssue420ReconcileLivelockAndCooldown(ClientTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.client = self.make_client(enable_async_harvest=False)
        self.client._jitter_fn = lambda lo, hi: lo
        self._work_td = tempfile.TemporaryDirectory()
        self.addCleanup(self._work_td.cleanup)

    def _insert_job(self, job_id: str, *, operation: str = "session.send", phase: str = "harvesting",
                    conv_id: str | None = None, account: str | None = "acct1",
                    harvest_after: str | None = None, created_at: str | None = None,
                    submitted_at: str | None = None, active_attempt_id: str | None = None) -> None:
        ts = created_at or _iso(time.time() - 5)
        with self.client._db_lock, self.client._connect() as conn:
            conn.execute(
                "INSERT INTO chatgpt_jobs (job_id, tenant_id, principal_id, idempotency_key, operation, "
                "status, phase, conversation_id, resolved_account, arguments_json, harvest_after, "
                "active_attempt_id, created_at, submitted_at) VALUES (?, 't1', 'p1', ?, ?, 'running', "
                "?, ?, ?, '{}', ?, ?, ?, ?)",
                (job_id, f"idem-{job_id}", operation, phase, conv_id, account, harvest_after,
                 active_attempt_id, ts, submitted_at or ts),
            )

    def _insert_reconcile(self, job_id: str, *, account_id: str = "acct1", next_probe_at: str,
                          submitted_at: str, updated_at: str | None = None) -> None:
        with self.client._db_lock, self.client._connect() as conn:
            conn.execute(
                "INSERT INTO chatgpt_job_reconciliations (job_id, account_id, user_message_id, "
                "submitted_at, http_status, state, next_probe_at, updated_at) "
                "VALUES (?, ?, ?, ?, 200, 'pending', ?, ?)",
                (job_id, account_id, f"umsg-{job_id}", submitted_at, next_probe_at, updated_at or submitted_at),
            )

    def _write_prompt(self, name: str, text: str = "ping") -> str:
        p = os.path.join(self._work_td.name, name)
        with open(p, "w", encoding="utf-8") as fh:
            fh.write(text)
        return p

    def test_harvest_loop_dispatches_foreground_harvesting_before_reconciliations(self) -> None:
        now_iso = _iso(time.time() - 5)
        self._insert_job("job-fg-1", conv_id="conv-fg-1", harvest_after=now_iso, created_at=now_iso)
        order: list[str] = []

        class _FakeExec:
            def submit(self, fn, account_key, row):
                order.append(f"harvest:{account_key}:{row['job_id']}")

        def _fake_rec():
            order.append("reconcile")
            self.client._closed = True
            return 0

        try:
            with patch.object(self.client, "_dispatch_queued_jobs"),                  patch.object(self.client, "_sweep_stuck_submitting_jobs"),                  patch.object(self.client, "_record_worker_heartbeat"),                  patch.object(self.client, "_probe_and_recover_auth_unavailable_accounts"),                  patch.object(self.client, "_process_snapshot_refresh_requests"),                  patch.object(self.client, "_get_harvest_executor", return_value=_FakeExec()),                  patch.object(self.client, "_dispatch_due_reconciliations", side_effect=_fake_rec):
                self.client._harvest_loop()
        finally:
            self.client._closed = False
        self.assertEqual(order, ["harvest:acct1:job-fg-1", "reconcile"])

    def test_429_clamp_staggers_reconcile_rows_after_first_foreground_harvest(self) -> None:
        past = _iso(time.time() - 30)
        self._insert_job("job-fg-clamp", conv_id="conv-fg-clamp", harvest_after=past, created_at=past)
        self._insert_job("job-bg-rec", operation="session.create", phase="reconciling", account="acct1", created_at=past)
        self._insert_reconcile("job-bg-rec", next_probe_at=past, submitted_at=past)
        cooldown_until, _ = self.client._record_harvest_rate_limit("acct1", retry_after=60.0)
        eff = self.client._get_effective_harvest_min_interval_seconds("acct1")
        with self.client._db_lock, self.client._connect() as conn:
            fg = _parse_iso(conn.execute("SELECT harvest_after FROM chatgpt_jobs WHERE job_id='job-fg-clamp'").fetchone()["harvest_after"])
            bg = _parse_iso(conn.execute("SELECT next_probe_at FROM chatgpt_job_reconciliations WHERE job_id='job-bg-rec'").fetchone()["next_probe_at"])
        self.assertGreaterEqual(fg, cooldown_until)
        self.assertGreaterEqual(bg - fg, eff)

    def test_reconcile_pending_aligns_next_probe_at_only_when_cooling_down(self) -> None:
        pp = self._write_prompt("p.txt", "hello")

        def _run_pending(job_id: str) -> float:
            now_iso = _iso(time.time())
            self._insert_job(job_id, operation="session.create", phase="submitting", account=None, created_at=now_iso)
            self._insert_reconcile(job_id, next_probe_at=_iso(time.time() + 120), submitted_at=now_iso)
            fake = {"terminal_cause": "RECONCILE_PENDING", "account": "acct1", "conversation_id": None, "outcomes": {}}
            with patch.object(self.client, "_active_accounts", return_value=["acct1"]),                  patch.object(self.client._cli, "create_chat_rotating", side_effect=lambda _p, **kw: (kw["result_out"].update(fake) or 0)):
                res = self.client._run_session_create({"job_id": job_id, "active_attempt_id": None}, tenant_id="t1", principal_id="p1", requested="acct1", prompt_path=pp)
            self.assertTrue(res["_reconcile_pending"])
            with self.client._db_lock, self.client._connect() as conn:
                return _parse_iso(conn.execute("SELECT next_probe_at FROM chatgpt_job_reconciliations WHERE job_id=?", (job_id,)).fetchone()["next_probe_at"])

        before = time.time()
        self.assertLessEqual(_run_pending("job-rp-nocool"), before + 5.0)
        cooldown_until, _ = self.client._record_harvest_rate_limit("acct1", retry_after=60.0)
        eff = self.client._get_effective_harvest_min_interval_seconds("acct1")
        calls = iter([0.0, cooldown_until])
        with patch.object(self.client, "_get_harvest_cooldown_until", side_effect=lambda _a: next(calls)):
            self.assertGreaterEqual(_run_pending("job-rp-cooled"), cooldown_until + eff)

    def test_run_session_send_rejects_account_in_harvest_cooldown(self) -> None:
        pp = self._write_prompt("send.txt")
        self.client._record_harvest_rate_limit("acct1", retry_after=60.0)
        with patch.object(self.client, "_owner", return_value={"account": "acct1"}),              patch.object(self.client, "_active_accounts", return_value=["acct1"]),              patch.object(self.client, "_load_rotation_state", return_value={}),              patch.object(self.client._cli, "is_unavailable", return_value=False),              patch.object(self.client._cli, "ChatGPTAPI") as api_ctor:
            with self.assertRaises(SessionOpsError) as ctx:
                self.client._run_session_send({"job_id": "job-send-cool", "conversation_id": "conv-1"},
                                              tenant_id="t1", principal_id="p1", requested="auto", prompt_path=pp)
        self.assertEqual(ctx.exception.code, "RESOURCE_EXHAUSTED")
        self.assertTrue(ctx.exception.retryable)
        api_ctor.assert_not_called()

    def test_run_session_send_rechecks_cooldown_under_account_lock(self) -> None:
        pp = self._write_prompt("send_race.txt")
        a_in, b_wait, rel_a, calls, errs = threading.Event(), threading.Event(), threading.Event(), [], {}
        real_lock, n_enter = self.client._get_account_submit_lock("acct1"), [0]
        class _Barrier:
            def __enter__(self):
                n_enter[0] += 1
                if n_enter[0] == 2: b_wait.set()
                return real_lock.__enter__()
            def __exit__(self, *a): return real_lock.__exit__(*a)

        class _API:
            def __init__(self, account: str):
                self.account, self.last_failure_status, self.last_status, self.last_failure_retry_after = account, 429, 429, 60.0

        def _send(_api, cid, _pp):
            calls.append(cid)
            if cid == "conv-a":
                a_in.set()
                rel_a.wait(5.0)
            return 429, None, None

        def _worker(cid: str) -> None:
            try:
                self.client._run_session_send({"job_id": f"job-{cid}", "conversation_id": cid},
                                              tenant_id="t1", principal_id="p1", requested="auto", prompt_path=pp)
            except SessionOpsError as exc:
                errs[cid] = exc

        with patch.object(self.client, "_owner", return_value={"account": "acct1"}),              patch.object(self.client, "_active_accounts", return_value=["acct1"]),              patch.object(self.client, "_load_rotation_state", return_value={}),              patch.object(self.client._cli, "is_unavailable", return_value=False),              patch.object(self.client, "_get_account_submit_lock", return_value=_Barrier()), \
             patch.object(self.client._cli, "ChatGPTAPI", side_effect=_API),              patch.object(self.client._cli, "send_prompt", side_effect=_send),              patch.object(self.client, "_is_known_not_submitted", return_value=True),              patch.object(self.client, "_set_session_send_attempt_state"),              patch.object(self.client._cli, "mutate_rotation", return_value={"unavailable": {"acct1": {"reason": "HTTP 429 限速冷却"}}}):
            ta, tb = threading.Thread(target=_worker, args=("conv-a",)), threading.Thread(target=_worker, args=("conv-b",))
            ta.start()
            self.assertTrue(a_in.wait(5.0))
            tb.start()
            self.assertTrue(b_wait.wait(5.0))
            rel_a.set()
            ta.join(5.0)
            tb.join(5.0)
        self.assertEqual(calls, ["conv-a"])
        self.assertEqual(errs["conv-a"].code, "RESOURCE_EXHAUSTED")
        self.assertEqual(errs["conv-b"].code, "RESOURCE_EXHAUSTED")
        self.assertTrue(errs["conv-b"].retryable)

    def test_run_session_send_exception_429_persists_cooldown_under_lock(self) -> None:
        pp = self._write_prompt("send_exc.txt")

        class _API:
            def __init__(self, account: str):
                self.account, self.last_failure_status, self.last_status, self.last_failure_retry_after = account, 429, 429, 45.0

        with patch.object(self.client, "_owner", return_value={"account": "acct1"}),              patch.object(self.client, "_active_accounts", return_value=["acct1"]),              patch.object(self.client, "_load_rotation_state", return_value={}),              patch.object(self.client._cli, "is_unavailable", return_value=False),              patch.object(self.client._cli, "ChatGPTAPI", side_effect=_API),              patch.object(self.client._cli, "send_prompt", side_effect=RuntimeError("429")),              patch.object(self.client, "_is_known_not_submitted", return_value=True),              patch.object(self.client, "_set_session_send_attempt_state"),              patch.object(self.client._cli, "mutate_rotation", return_value={"unavailable": {"acct1": {"reason": "HTTP 429 限速冷却"}}}):
            with self.assertRaises(SessionOpsError) as ctx:
                self.client._run_session_send({"job_id": "job-exc-429", "conversation_id": "conv-exc"},
                                              tenant_id="t1", principal_id="p1", requested="auto", prompt_path=pp)
        self.assertEqual(ctx.exception.code, "RESOURCE_EXHAUSTED")
        self.assertTrue(ctx.exception.retryable)
        self.assertGreater(self.client._get_harvest_cooldown_until("acct1"), time.time())

    def test_harvest_completion_uses_gradual_strike_decay_not_instant_clear(self) -> None:
        self.client._record_harvest_rate_limit("acct1", retry_after=1.0)
        self.client._record_harvest_rate_limit("acct1", retry_after=1.0)
        self.assertEqual(self.client._get_harvest_rate_limit_strikes("acct1"), 2)
        gen = self.client._get_harvest_rate_limit_generation("acct1")
        with self.client._harvest_rate_limit_lock:
            self.client._harvest_account_cooldowns["acct1"] = time.time() - 5.0
            self.client._harvest_account_last_429["acct1"] = time.time() - 5.0
        now_iso = _iso(time.time() - 10)
        self._insert_job("job-h-decay", conv_id="conv-h-decay", harvest_after=now_iso, created_at=now_iso)
        with self.client._db_lock, self.client._connect() as conn:
            conn.execute("UPDATE chatgpt_jobs SET base_asst_count=0 WHERE job_id='job-h-decay'")
            row = conn.execute("SELECT * FROM chatgpt_jobs WHERE job_id='job-h-decay'").fetchone()
        fake_api = SimpleNamespace(live_tail_once=lambda *a, **kw: (None, '{"mapping":{}}', 200, None))
        with patch.object(self.client._cli, "ChatGPTAPI", return_value=fake_api),              patch.object(self.client._cli, "_scan_mapping", return_value=([("asst-1", "assistant", "final")], True)),              patch.object(self.client, "_get_harvest_pacing_until", return_value=0.0),              patch.object(self.client, "_get_harvest_cooldown_until", return_value=0.0),              patch.object(self.client, "_get_harvest_rate_limit_generation", return_value=gen),              patch.object(self.client, "_clear_harvest_rate_limit_strikes") as instant_clear:
            self.client._harvest_one(row)
        instant_clear.assert_not_called()
        self.assertEqual(self.client._get_harvest_rate_limit_strikes("acct1"), 2)
        self.assertEqual(self.client._harvest_account_clean_streaks["acct1"], 1)
        with self.client._db_lock, self.client._connect() as conn:
            self.assertEqual(conn.execute("SELECT status FROM chatgpt_jobs WHERE job_id='job-h-decay'").fetchone()["status"], "succeeded")


if __name__ == "__main__":
    unittest.main()
