from __future__ import annotations

import json, threading, time
from datetime import datetime, timezone
from unittest.mock import patch

from tests.test_so_mcp_p2_speed import ClientTestCase


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _ep(ts: str) -> float:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()


class TestHarvestEdfAndStarvationProtection(ClientTestCase):
    def setUp(self):
        super().setUp()
        self.client = self.make_client(enable_async_harvest=False)
        self.client._jitter_fn = lambda lo, hi: lo

    def _ins(self, jid: str, sub: float, ha: float | None = None, att: int = 0, op: str = "session.send"):
        ts = _iso(sub)
        ha_s = _iso(ha) if ha is not None else ts
        with self.client._connect() as conn:
            conn.execute(
                "INSERT INTO chatgpt_jobs (job_id,tenant_id,principal_id,operation,idempotency_key,status,"
                "conversation_id,requested_account,resolved_account,created_at,started_at,submitted_at,"
                "harvest_after,harvest_attempts,phase,outcome_unknown) "
                "VALUES (?,'t1','p1',?,?,'running','00000000-0000-4000-8000-000000000099','auto','acct1',?,?,?,?,?,'harvesting',0)",
                (jid, op, "k-" + jid, ts, ts, ts, ha_s, att),
            )
            return conn.execute("SELECT * FROM chatgpt_jobs WHERE job_id=?", (jid,)).fetchone()

    def _get(self, jid: str):
        with self.client._connect() as conn:
            return conn.execute("SELECT * FROM chatgpt_jobs WHERE job_id=?", (jid,)).fetchone()

    def test_harvest_loop_dispatches_oldest_submitted_job_first_edf(self):
        now = time.time()
        self._ins("job-old", now - 1200, now - 5, 2)
        self._ins("job-new", now - 60, now - 30, 0)
        got, done = [], threading.Event()
        with patch.object(self.client, "_harvest_one", side_effect=lambda r: (got.append(r["job_id"]), done.set())), \
             patch.object(self.client, "_dispatch_queued_jobs"), \
             patch.object(self.client, "_sweep_stuck_submitting_jobs"), \
             patch.object(self.client, "_dispatch_due_reconciliations"), \
             patch.object(self.client, "_record_worker_heartbeat"), \
             patch.object(self.client, "_probe_and_recover_auth_unavailable_accounts"), \
             patch.object(self.client, "_process_snapshot_refresh_requests"):
            t = threading.Thread(target=self.client._harvest_loop, daemon=True)
            t.start()
            self.assertTrue(done.wait(timeout=5.0))
            self.client._closed = True
            self.client._harvest_wakeup.set()
            t.join(timeout=5.0)
            self.client._closed = False
        self.assertEqual(got[0], "job-old")

    def test_rate_limit_stagger_moves_older_tail_job_ahead_of_newer_job(self):
        now = time.time()
        self._ins("job-old-tail", now - 1500, now + 500, 3)
        self._ins("job-new-front", now - 30, now + 10, 0)
        cd, _ = self.client._record_harvest_rate_limit("acct1")
        old_ep, new_ep = _ep(self._get("job-old-tail")["harvest_after"]), _ep(self._get("job-new-front")["harvest_after"])
        self.assertGreaterEqual(old_ep, cd)
        self.assertLess(old_ep, new_ep)
        self.assertGreaterEqual(new_ep - old_ep, 16.0)

    def test_rate_limit_stagger_respects_newer_db_cooldown(self):
        now = time.time()
        self._ins("job-old", now - 900, now + 10)
        with self.client._connect() as conn:
            conn.execute(
                "INSERT INTO chatgpt_job_reconciliations (job_id,account_id,user_message_id,submitted_at,http_status,state,next_probe_at,updated_at) "
                "VALUES ('job-old','acct1','um-1',?,200,'pending',?,?)",
                (_iso(now - 30), _iso(now + 10), _iso(now)),
            )
        longer = now + 240.0
        self.client._persist_account_cooldown("acct1", longer)
        ret_cd, _ = self.client._record_harvest_rate_limit("acct1", retry_after=60.0)
        self.assertGreaterEqual(ret_cd, longer)
        self.assertGreaterEqual(_ep(self._get("job-old")["harvest_after"]), longer)
        self.assertGreaterEqual(self.client._harvest_account_cooldowns["acct1"], longer)
        with self.client._connect() as conn:
            db_cd = conn.execute("SELECT cooldown_until FROM chatgpt_account_cooldowns WHERE account='acct1'").fetchone()["cooldown_until"]
            recon_ts = conn.execute("SELECT next_probe_at FROM chatgpt_job_reconciliations WHERE job_id='job-old'").fetchone()["next_probe_at"]
        self.assertGreaterEqual(_ep(db_cd), longer)
        self.assertGreaterEqual(_ep(recon_ts), longer)

    def test_zero_probe_defers_across_cooldown_and_rescues_on_final_get(self):
        now = time.time()
        self.client._harvest_max_seconds = 1800.0
        row = self._ins("job-zero", now - 1850.0, now - 5.0, 0)
        self.client._harvest_account_cooldowns["acct1"] = now + 30.0
        self.client._harvest_one(row)
        d = self._get("job-zero")
        self.assertEqual((d["status"], int(d["harvest_attempts"])), ("running", 0))

        self.client._harvest_account_cooldowns["acct1"] = now - 1.0
        reply_ts = _iso(now - 100.0)
        reply_ep = _ep(reply_ts)
        rescued_raw = json.dumps({
            "mapping": {
                "u1": {"id": "u1", "parent": None, "children": ["a1"], "message": {"id": "u1", "author": {"role": "user"}, "content": {"parts": ["p"]}, "create_time": reply_ep - 1.0}},
                "a1": {"id": "a1", "parent": "u1", "children": [], "message": {"id": "a1", "author": {"role": "assistant"}, "status": "finished_successfully", "end_turn": True, "recipient": "all", "content": {"parts": ["rescued"]}, "create_time": reply_ep}},
            },
            "current_node": "a1",
        })

        class _OkApi:
            last_failure_retry_after = None
            def live_tail_once(self, conv_id, timeout=None): return ("rescued", rescued_raw, 200, None)

        with patch.object(self.client._cli, "ChatGPTAPI", return_value=_OkApi()), \
             patch.object(self.client, "_extract_completed_assistant_replies_with_times", return_value=([(reply_ts, "rescued")], True)), \
             patch.object(self.client, "_normalize_raw_conversation", return_value=([{"role": "assistant", "text": "rescued"}], True)):
            self.client._harvest_one(self._get("job-zero"))
        fin = self._get("job-zero")
        self.assertEqual((fin["status"], int(fin["harvest_attempts"])), ("succeeded", 1))

    def test_final_probe_after_1800s_terminates_on_429_and_incomplete_200(self):
        now = time.time()
        self.client._harvest_max_seconds = 1800.0
        r429 = self._ins("job-final-429", now - 1850.0, att=0)

        class _Api429:
            last_failure_retry_after = 60.0
            def live_tail_once(self, conv_id, timeout=None): return (None, None, 429, "rate limited")

        with patch.object(self.client._cli, "ChatGPTAPI", return_value=_Api429()):
            self.client._harvest_one(r429)
        s = self._get("job-final-429")
        self.assertEqual((s["status"], int(s["outcome_unknown"]), int(s["harvest_attempts"]), int(s["rate_limit_deferrals"])), ("failed", 1, 1, 1))
        self.assertEqual(json.loads(s["error_json"])["code"], "OUTCOME_UNKNOWN")

        self.client._harvest_account_cooldowns.clear()
        self.client._harvest_account_last_get.clear()
        self.client._clear_harvest_account_get("acct1")
        self.client._persist_account_cooldown("acct1", None)
        rinc = self._ins("job-final-inc", now - 1850.0, att=2)

        class _ApiInc:
            last_failure_retry_after = None
            def live_tail_once(self, conv_id, timeout=None): return (None, {"mapping": {}}, 200, None)

        with patch.object(self.client._cli, "ChatGPTAPI", return_value=_ApiInc()), \
             patch.object(self.client, "_extract_completed_assistant_replies_with_times", return_value=([], False)):
            self.client._harvest_one(rinc)
        si = self._get("job-final-inc")
        self.assertEqual((si["status"], int(si["outcome_unknown"]), int(si["harvest_attempts"])), ("failed", 1, 3))

    def test_zero_probe_hard_deadline_session_create_and_non_finite_cap(self):
        now = time.time()
        for jid, age, op, cap in (
            ("job-hard-cap", 2450.0, "session.send", 1800.0),
            ("job-create-soft", 1850.0, "session.create", 1800.0),
            ("job-inf", 2450.0, "session.send", float("inf")),
            ("job-nan", 2450.0, "session.send", float("nan")),
        ):
            self.client._harvest_max_seconds = cap
            row = self._ins(jid, now - age, att=0, op=op)
            self.client._harvest_account_cooldowns["acct1"] = now + 60.0
            self.client._harvest_one(row)
            saved = self._get(jid)
            self.assertEqual((saved["status"], int(saved["outcome_unknown"])), ("failed", 1), jid)
            self.assertEqual(json.loads(saved["error_json"])["code"], "OUTCOME_UNKNOWN", jid)
