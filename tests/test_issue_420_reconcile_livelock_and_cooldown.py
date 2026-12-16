"""Regression tests for Issue #420: reconcile 429 livelock, send cooldown TOCTOU, strike decay."""
from __future__ import annotations

from contextlib import ExitStack
from datetime import datetime, timezone
import json, os, tempfile, threading, time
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
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)

    def _q(self, sql: str, params: tuple = ()):
        with self.client._db_lock, self.client._connect() as conn:
            return conn.execute(sql, params).fetchone()

    def _job(self, jid: str, op: str = "session.send", phase: str = "harvesting",
             cid: str | None = None, acct: str | None = "acct1",
             ha: str | None = None, ts: str | None = None) -> None:
        t = ts or _iso(time.time() - 5)
        with self.client._db_lock, self.client._connect() as conn:
            conn.execute(
                "INSERT INTO chatgpt_jobs (job_id,tenant_id,principal_id,idempotency_key,operation,"
                "status,phase,conversation_id,resolved_account,arguments_json,harvest_after,"
                "active_attempt_id,created_at,submitted_at) VALUES (?,'t1','p1',?,?,'running',?,?,?,'{}',?,NULL,?,?)",
                (jid, f"idem-{jid}", op, phase, cid, acct, ha, t, t),
            )

    def _rec(self, jid: str, npa: str, ts: str, acct: str = "acct1") -> None:
        with self.client._db_lock, self.client._connect() as conn:
            conn.execute(
                "INSERT INTO chatgpt_job_reconciliations (job_id,account_id,user_message_id,"
                "submitted_at,http_status,state,next_probe_at,updated_at) VALUES (?,?,?,?,200,'pending',?,?)",
                (jid, acct, f"umsg-{jid}", ts, npa, ts),
            )

    def _pp(self, name: str, text: str = "ping") -> str:
        p = os.path.join(self._td.name, name)
        with open(p, "w", encoding="utf-8") as fh:
            fh.write(text)
        return p

    def _send_stack(self, *extra) -> ExitStack:
        st, c = ExitStack(), self.client
        for obj, attr, kw in [
            (c, "_owner", {"return_value": {"account": "acct1"}}),
            (c, "_active_accounts", {"return_value": ["acct1"]}),
            (c, "_load_rotation_state", {"return_value": {}}),
            (c._cli, "is_unavailable", {"return_value": False}),
            *extra,
        ]:
            st.enter_context(patch.object(obj, attr, **kw))
        return st

    def _send(self, jid: str, cid: str, pp: str):
        return self.client._run_session_send(
            {"job_id": jid, "operation": "session.send", "conversation_id": cid},
            tenant_id="t1", principal_id="p1", requested="auto", prompt_path=pp,
        )

    def test_harvest_loop_dispatches_foreground_harvesting_before_reconciliations(self) -> None:
        now = _iso(time.time() - 5)
        self._job("job-fg-1", cid="conv-fg-1", ha=now, ts=now)
        order: list[str] = []
        exec_ = SimpleNamespace(submit=lambda _fn, ak, row: order.append(f"harvest:{ak}:{row['job_id']}"))

        def _fake_rec():
            order.append("reconcile")
            self.client._closed = True
            return 0

        try:
            c = self.client
            with ExitStack() as st:
                for m in ("_dispatch_queued_jobs", "_sweep_stuck_submitting_jobs", "_record_worker_heartbeat",
                          "_probe_and_recover_auth_unavailable_accounts", "_process_snapshot_refresh_requests"):
                    st.enter_context(patch.object(c, m))
                st.enter_context(patch.object(c, "_get_harvest_executor", return_value=exec_))
                st.enter_context(patch.object(c, "_dispatch_due_reconciliations", side_effect=_fake_rec))
                c._harvest_loop()
        finally:
            self.client._closed = False
        self.assertEqual(order, ["harvest:acct1:job-fg-1", "reconcile"])

    def test_429_clamp_staggers_reconcile_rows_after_first_foreground_harvest(self) -> None:
        past = _iso(time.time() - 30)
        self._job("fg1", cid="c1", ha=past, ts=past)
        self._job("bg1", op="session.create", phase="reconciling", ts=past)
        self._rec("bg1", past, past)
        cu, _ = self.client._record_harvest_rate_limit("acct1", retry_after=60.0)
        eff = self.client._get_effective_harvest_min_interval_seconds("acct1")
        fg = _parse_iso(self._q("SELECT harvest_after FROM chatgpt_jobs WHERE job_id='fg1'")[0])
        bg = _parse_iso(self._q("SELECT next_probe_at FROM chatgpt_job_reconciliations WHERE job_id='bg1'")[0])
        self.assertGreaterEqual(fg, cu)
        self.assertGreaterEqual(bg - fg, eff)

        fut = _iso(cu + 60.0)
        self._job("fg2", cid="c2", acct="acct2", ha=fut, ts=past)
        self._job("bg2", op="session.create", phase="reconciling", acct="acct2", ts=past)
        self._rec("bg2", past, past, acct="acct2")
        cu2, _ = self.client._record_harvest_rate_limit("acct2", retry_after=60.0)
        eff2 = self.client._get_effective_harvest_min_interval_seconds("acct2")
        fg2 = _parse_iso(self._q("SELECT harvest_after FROM chatgpt_jobs WHERE job_id='fg2'")[0])
        bg2 = _parse_iso(self._q("SELECT next_probe_at FROM chatgpt_job_reconciliations WHERE job_id='bg2'")[0])
        self.assertEqual(fg2, _parse_iso(fut))
        self.assertGreater(bg2, fg2 + eff2)
        self.assertGreater(fg2, cu2 + 50.0)

        self._job("bg3", op="session.create", phase="reconciling", acct="acct3", ts=past)
        self._rec("bg3", past, past, acct="acct3")
        cu3, _ = self.client._record_harvest_rate_limit("acct3", retry_after=60.0)
        eff3 = self.client._get_effective_harvest_min_interval_seconds("acct3")
        bg3 = _parse_iso(self._q("SELECT next_probe_at FROM chatgpt_job_reconciliations WHERE job_id='bg3'")[0])
        self.assertGreater(bg3, cu3 + eff3)

    def test_reconcile_pending_aligns_next_probe_at_only_when_cooling_down(self) -> None:
        pp = self._pp("p.txt", "hello")

        def _run(jid: str) -> float:
            now = _iso(time.time())
            self._job(jid, op="session.create", phase="submitting", acct=None, ts=now)
            self._rec(jid, _iso(time.time() + 120), now)
            fake = {"terminal_cause": "RECONCILE_PENDING", "account": "acct1", "conversation_id": None, "outcomes": {}}
            with patch.object(self.client, "_active_accounts", return_value=["acct1"]), \
                 patch.object(self.client._cli, "create_chat_rotating", side_effect=lambda _p, **kw: (kw["result_out"].update(fake) or 0)):
                res = self.client._run_session_create({"job_id": jid, "active_attempt_id": None}, tenant_id="t1", principal_id="p1", requested="acct1", prompt_path=pp)
            self.assertTrue(res["_reconcile_pending"])
            return _parse_iso(self._q("SELECT next_probe_at FROM chatgpt_job_reconciliations WHERE job_id=?", (jid,))[0])

        before = time.time()
        self.assertLessEqual(_run("rp-nc"), before + 5.0)
        cu, _ = self.client._record_harvest_rate_limit("acct1", retry_after=60.0)
        eff = self.client._get_effective_harvest_min_interval_seconds("acct1")
        with patch.object(self.client, "_get_harvest_cooldown_until", return_value=cu):
            self.assertGreaterEqual(_run("rp-c"), cu + eff)

    def test_run_session_send_rejects_account_in_harvest_cooldown(self) -> None:
        pp = self._pp("send.txt")
        self.client._record_harvest_rate_limit("acct1", retry_after=60.0)
        fa, fc = SimpleNamespace(account="acct1", last_failure_status=None, last_status=200, _last_reply_text="ok"), SimpleNamespace(send_truncated=False, reply_complete=True)
        with self._send_stack((self.client._cli, "ChatGPTAPI", {"return_value": fa}), (self.client._cli, "send_prompt", {"return_value": (200, "/tmp/r.md", fc)}), (self.client, "_set_session_send_attempt_state", {})):
            res = self._send("job-hc", "conv-1", pp)
        self.assertEqual((res["account"], res["reply_state"]), ("acct1", "captured"))
        self.client._record_submit_rate_limit("acct1", time.time() + 60.0)
        with self._send_stack() as st:
            api = st.enter_context(patch.object(self.client._cli, "ChatGPTAPI"))
            with self.assertRaises(SessionOpsError) as ctx:
                self._send("job-send-cool", "conv-1", pp)
        self.assertEqual(ctx.exception.code, "RESOURCE_EXHAUSTED")
        self.assertTrue(ctx.exception.retryable)
        api.assert_not_called()

    def test_run_session_send_rechecks_cooldown_under_account_lock(self) -> None:
        pp = self._pp("send_race.txt")
        a_in, b_wait, rel_a, calls, errs = threading.Event(), threading.Event(), threading.Event(), [], {}
        lock, n = self.client._get_account_submit_lock("acct1"), [0]

        class _B:
            def __enter__(self):
                n[0] += 1
                if n[0] == 2: b_wait.set()
                return lock.__enter__()
            def __exit__(self, *a): return lock.__exit__(*a)

        def _send(_api, cid, _pp):
            calls.append(cid)
            if cid == "a": a_in.set(); rel_a.wait(5.0)
            return 429, None, None

        def _w(cid: str) -> None:
            try: self._send(f"j-{cid}", cid, pp)
            except SessionOpsError as exc: errs[cid] = exc

        c = self.client
        mk = lambda account: SimpleNamespace(account=account, last_failure_status=429, last_status=429, last_failure_retry_after=60.0)
        with self._send_stack(
            (c, "_get_account_submit_lock", {"return_value": _B()}),
            (c._cli, "ChatGPTAPI", {"side_effect": mk}),
            (c._cli, "send_prompt", {"side_effect": _send}),
            (c, "_is_known_not_submitted", {"return_value": True}),
            (c, "_set_session_send_attempt_state", {}),
            (c._cli, "mutate_rotation", {"return_value": {"unavailable": {"acct1": {"reason": "HTTP 429 限速冷却"}}}}),
        ):
            ta, tb = threading.Thread(target=_w, args=("a",)), threading.Thread(target=_w, args=("b",))
            ta.start(); self.assertTrue(a_in.wait(5.0))
            tb.start(); self.assertTrue(b_wait.wait(5.0))
            rel_a.set(); ta.join(5.0); tb.join(5.0)
        self.assertEqual(calls, ["a"])
        self.assertEqual((errs["a"].code, errs["b"].code), ("RESOURCE_EXHAUSTED", "RESOURCE_EXHAUSTED"))
        self.assertTrue(errs["b"].retryable)

    def test_run_session_send_exception_429_persists_cooldown_under_lock(self) -> None:
        pp, c = self._pp("send_exc.txt"), self.client
        mk = lambda account: SimpleNamespace(account=account, last_failure_status=429, last_status=429, last_failure_retry_after=45.0)
        with self._send_stack(
            (c._cli, "ChatGPTAPI", {"side_effect": mk}),
            (c._cli, "send_prompt", {"side_effect": RuntimeError("429")}),
            (c, "_is_known_not_submitted", {"return_value": True}),
            (c, "_set_session_send_attempt_state", {}),
            (c._cli, "mutate_rotation", {"return_value": {"unavailable": {"acct1": {"reason": "HTTP 429 限速冷却"}}}}),
        ):
            with self.assertRaises(SessionOpsError) as ctx:
                self._send("job-exc-429", "conv-exc", pp)
        self.assertEqual(ctx.exception.code, "RESOURCE_EXHAUSTED")
        self.assertTrue(ctx.exception.retryable)
        self.assertGreater(c._get_submit_cooldown_until("acct1"), time.time())

    def test_harvest_completion_uses_gradual_strike_decay_not_instant_clear(self) -> None:
        c = self.client
        c._record_harvest_rate_limit("acct1", retry_after=1.0)
        c._record_harvest_rate_limit("acct1", retry_after=1.0)
        self.assertEqual(c._get_harvest_rate_limit_strikes("acct1"), 2)
        gen = c._get_harvest_rate_limit_generation("acct1")
        with c._harvest_rate_limit_lock:
            c._harvest_account_cooldowns["acct1"] = c._harvest_account_last_429["acct1"] = time.time() - 5.0
        now = _iso(time.time() - 10)
        self._job("h-decay", cid="c-decay", ha=now, ts=now)
        with c._db_lock, c._connect() as conn:
            conn.execute("UPDATE chatgpt_jobs SET base_asst_count=0 WHERE job_id='h-decay'")
            row = conn.execute("SELECT * FROM chatgpt_jobs WHERE job_id='h-decay'").fetchone()
        raw_final = json.dumps({
            "mapping": {
                "u1": {"id": "u1", "parent": None, "children": ["asst-1"], "message": {"id": "u1", "author": {"role": "user"}, "content": {"parts": ["p"]}}},
                "asst-1": {"id": "asst-1", "parent": "u1", "children": [], "message": {"id": "asst-1", "author": {"role": "assistant"}, "status": "finished_successfully", "end_turn": True, "recipient": "all", "content": {"parts": ["final"]}}},
            },
            "current_node": "asst-1",
        })
        api = SimpleNamespace(live_tail_once=lambda *a, **kw: (None, raw_final, 200, None))
        with ExitStack() as st:
            for obj, attr, kw in [
                (c._cli, "ChatGPTAPI", {"return_value": api}),
                (c._cli, "_scan_mapping", {"return_value": ([("asst-1", "assistant", "final")], True)}),
                (c, "_get_harvest_pacing_until", {"return_value": 0.0}),
                (c, "_get_harvest_cooldown_until", {"return_value": 0.0}),
                (c, "_get_harvest_rate_limit_generation", {"return_value": gen}),
            ]:
                st.enter_context(patch.object(obj, attr, **kw))
            instant_clear = st.enter_context(patch.object(c, "_clear_harvest_rate_limit_strikes"))
            c._harvest_one(row)
        instant_clear.assert_not_called()
        self.assertEqual(c._get_harvest_rate_limit_strikes("acct1"), 2)
        self.assertEqual(c._harvest_account_clean_streaks["acct1"], 1)
        self.assertEqual(self._q("SELECT status FROM chatgpt_jobs WHERE job_id='h-decay'")[0], "succeeded")


if __name__ == "__main__":
    unittest.main()
