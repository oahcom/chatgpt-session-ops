import os
import time
from datetime import datetime, timezone
from unittest.mock import patch

from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient
from tests.test_so_mcp_p2_speed import ClientTestCase


def _iso(ep):
    return datetime.fromtimestamp(ep, tz=timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _ep(ts):
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()


class TestP0Harvest429PacingAndFairness(ClientTestCase):
    def setUp(self):
        super().setUp()
        self.client = self.make_client(enable_async_harvest=False)
        self.client._jitter_fn = lambda lo, hi: lo

    def _ins(self, jid, sub, ha, att, idx, acct="acct1"):
        s, h = _iso(sub), _iso(ha)
        with self.client._connect() as c:
            c.execute(
                "INSERT INTO chatgpt_jobs(job_id,tenant_id,principal_id,operation,idempotency_key,status,"
                "conversation_id,requested_account,resolved_account,created_at,started_at,submitted_at,"
                "harvest_after,harvest_attempts,phase,outcome_unknown)VALUES(?,'t1','p1','session.send',?,'running',"
                "?,?,?,?,?,?,?,?,'harvesting',0)",
                (jid, f"k-{jid}", f"00000000-0000-4000-8000-{idx:012d}", acct, acct, s, s, s, h, att),
            )
            return c.execute("SELECT * FROM chatgpt_jobs WHERE job_id=?", (jid,)).fetchone()

    def test_strike_decay_hysteresis_and_env_overrides(self):
        c = self.client
        c._record_harvest_rate_limit("acct1")
        c._record_harvest_rate_limit("acct1")
        gen = c._get_harvest_rate_limit_generation("acct1")
        inc = lambda: c._record_harvest_incomplete_200("acct1", gen)
        for _ in range(5): inc()
        self.assertEqual(c._get_harvest_rate_limit_strikes("acct1"), 2)
        c._harvest_account_last_429["acct1"] -= 300.5
        inc()
        self.assertEqual(c._get_harvest_rate_limit_strikes("acct1"), 1)
        self.assertEqual(c._harvest_account_clean_streaks["acct1"], 0)
        for _ in range(5): inc()
        self.assertEqual(c._get_harvest_rate_limit_strikes("acct1"), 0)
        env = {"SO_MCP_HARVEST_ACCOUNT_MIN_INTERVAL_SEC": "85.0", "SO_MCP_HARVEST_INITIAL_DELAY_SEC": "35.0", "SO_MCP_HARVEST_EARLY_BACKOFF_MIN_SEC": "6.0"}
        with patch.dict(os.environ, env):
            self.assertEqual(c._get_harvest_account_min_interval_seconds(), 85.0)
            self.assertEqual(c._get_harvest_initial_delay_seconds(), 35.0)
            self.assertEqual(ChatGPTDirectClient._compute_harvest_backoff_seconds(1, 0), 6.0)

    def test_429_rotates_behind_other_account_jobs(self):
        now = time.time()
        r0 = self._ins("j0", now - 600, now - 20, 4, 1)
        self._ins("j1", now - 120, now - 10, 0, 2)
        self._ins("j2", now - 60, now - 5, 0, 3)
        api = type("A", (), {"last_failure_retry_after": 60.0, "live_tail_once": lambda *a, **k: (None, None, 429, "rl")})()
        with patch.object(self.client._cli, "ChatGPTAPI", return_value=api):
            self.client._harvest_one(r0)
        with self.client._connect() as c:
            eps = {r["job_id"]: _ep(r["harvest_after"]) for r in c.execute("SELECT job_id,harvest_after FROM chatgpt_jobs")}
        self.assertLess(eps["j1"], eps["j2"])
        self.assertLess(eps["j2"], eps["j0"])
        self.assertGreaterEqual(eps["j2"] - eps["j1"], 40.0)
        self.assertGreaterEqual(eps["j0"] - eps["j2"], 40.0)

    def test_high_early_min_monotonic(self):
        fn, k = ChatGPTDirectClient._compute_harvest_backoff_seconds, "SO_MCP_HARVEST_EARLY_BACKOFF_MIN_SEC"
        with patch.dict(os.environ, {k: "15.0"}):
            self.assertEqual([fn(a, e) for a, e in ((1,0),(6,0),(6,60),(16,60),(10,120),(17,120),(14,180),(22,180))], [15.0,25.0,20.0,30.0,25.0,35.0,30.0,45.0])
        for m in ("35.0", "45.0"):
            with patch.dict(os.environ, {k: m}):
                caps = [max(fn(a, e) for a in range(1, 30)) for e in (30.0, 90.0, 150.0, 200.0)]
                self.assertEqual(caps, sorted(caps))
                for a in (1, 6, 10, 14, 20):
                    v = [fn(a, e) for e in (30.0, 90.0, 150.0, 200.0)]
                    self.assertTrue(v[1] <= v[2] <= v[3])

    def test_limit_50_no_cross_account_starvation(self):
        now, got = time.time(), []
        for i in range(55):
            self._ins(f"a{i:02d}", now - 200, now - 100 + i, 0, i + 1, "acctA")
        self._ins("b00", now - 200, now - 10, 0, 99, "acctB")
        ex = type("E", (), {"submit": lambda _, fn, k, r: got.append((k, r["job_id"]))})()
        with patch.object(self.client, "_get_harvest_executor", return_value=ex), \
             patch.object(self.client._harvest_wakeup, "wait", side_effect=lambda timeout=None: self.client.stop()):
            self.client._harvest_loop()
        self.assertIn(("acctA", "a00"), got)
        self.assertIn(("acctB", "b00"), got)
