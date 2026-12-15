from __future__ import annotations

import gzip
import io
import json
import os
import socket
import threading
import time
import urllib.error
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

from scripts import chatgpt_send
from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient
from tests.test_so_mcp_p2_speed import ClientTestCase

CONV_ID = "00000000-0000-4000-8000-000000000429"


def _iso(epoch: float) -> str:
    return (
        datetime.fromtimestamp(epoch, tz=timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _ep(ts: str) -> float:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()


class _FakeSock:
    def __init__(self):
        self.timeouts: list[float] = []

    def settimeout(self, value: float) -> None:
        self.timeouts.append(value)


class _TrackedBodyFP(io.BytesIO):
    def __init__(self, payload: bytes, *, raise_on_read: Exception | None = None):
        super().__init__(payload)
        self.raw = SimpleNamespace(_sock=_FakeSock())
        self.read_sizes: list[int | None] = []
        self.closed_flag = False
        self._raise_on_read = raise_on_read

    def read(self, size: int | None = -1) -> bytes:
        self.read_sizes.append(size)
        if self._raise_on_read is not None:
            raise self._raise_on_read
        return super().read(size)

    def close(self) -> None:
        self.closed_flag = True
        super().close()


class _FakeHTTPErrorOpener:
    def __init__(self, code: int, headers: dict[str, str], fp: _TrackedBodyFP):
        self.code = code
        self.headers = headers
        self.fp = fp

    def open(self, rq, timeout=None):
        raise urllib.error.HTTPError(
            rq.full_url,
            self.code,
            "Too Many Requests" if self.code == 429 else "Server Error",
            self.headers,
            self.fp,
        )


def _make_bare_api(opener) -> chatgpt_send.ChatGPTAPI:
    api = object.__new__(chatgpt_send.ChatGPTAPI)
    api.account = "acct1"
    api.is_anon = False
    api.cookie = ""
    api.token = "tok"
    api.base_dir = "/tmp"
    api._opener = opener
    api.last_headers = {}
    api.quota = {}
    api.last_body = ""
    api.last_status = 0
    api.last_truncated = False
    api.last_partial_path = None
    api.last_partial_bytes = 0
    api.last_failure_retry_after = None
    api._pending_sse_drain = None
    return api


class TestP0Harvest429PacingAndFairness(ClientTestCase):
    def setUp(self):
        super().setUp()
        self.client = self.make_client(enable_async_harvest=False)
        self.client._jitter_fn = lambda lo, hi: lo

    def _insert_harvest_job(
        self,
        job_id: str,
        *,
        account: str = "acct1",
        submitted_epoch: float,
        harvest_after_epoch: float,
        attempts: int = 0,
        conv_id: str = CONV_ID,
    ):
        sub_ts = _iso(submitted_epoch)
        ha_ts = _iso(harvest_after_epoch)
        with self.client._connect() as conn:
            conn.execute(
                "INSERT INTO chatgpt_jobs ("
                "job_id,tenant_id,principal_id,operation,idempotency_key,status,"
                "conversation_id,requested_account,resolved_account,created_at,"
                "started_at,submitted_at,harvest_after,harvest_attempts,phase,outcome_unknown"
                ") VALUES (?,'t1','p1','session.send',?,'running',?,?,?, ?,?,?,?,?,'harvesting',0)",
                (
                    job_id,
                    f"idem-{job_id}",
                    conv_id,
                    account,
                    account,
                    sub_ts,
                    sub_ts,
                    sub_ts,
                    ha_ts,
                    attempts,
                ),
            )
            return conn.execute(
                "SELECT * FROM chatgpt_jobs WHERE job_id=?", (job_id,)
            ).fetchone()

    def _get_job(self, job_id: str):
        with self.client._connect() as conn:
            return conn.execute(
                "SELECT * FROM chatgpt_jobs WHERE job_id=?", (job_id,)
            ).fetchone()

    def test_strike_decay_requires_five_clean_200s_and_300s_elapsed(self):
        self.client._record_harvest_rate_limit("acct1")
        self.client._record_harvest_rate_limit("acct1")
        gen = self.client._get_harvest_rate_limit_generation("acct1")
        self.assertEqual(self.client._get_harvest_rate_limit_strikes("acct1"), 2)

        # Two clean 200s must NOT decay strikes (prevents 60s/90s sawtooth).
        self.client._record_harvest_incomplete_200("acct1", gen)
        self.client._record_harvest_incomplete_200("acct1", gen)
        self.assertEqual(self.client._get_harvest_rate_limit_strikes("acct1"), 2)

        # Even 5 clean 200s within <300s must NOT decay strikes.
        for _ in range(3):
            self.client._record_harvest_incomplete_200("acct1", gen)
        self.assertEqual(self.client._get_harvest_rate_limit_strikes("acct1"), 2)

        # Elapsed >= 300s with clean_streaks >= 5 decays 2 -> 1 and resets streak.
        self.client._harvest_account_last_429["acct1"] -= 300.5
        self.client._record_harvest_incomplete_200("acct1", gen)
        self.assertEqual(self.client._get_harvest_rate_limit_strikes("acct1"), 1)
        self.assertEqual(self.client._harvest_account_clean_streaks["acct1"], 0)

        # Next 4 clean 200s (even with >=300s elapsed) must still keep strike=1.
        for _ in range(4):
            self.client._record_harvest_incomplete_200("acct1", gen)
            self.assertEqual(self.client._get_harvest_rate_limit_strikes("acct1"), 1)

        # 5th clean 200 clears the final strike.
        self.client._record_harvest_incomplete_200("acct1", gen)
        self.assertEqual(self.client._get_harvest_rate_limit_strikes("acct1"), 0)
        self.assertNotIn("acct1", self.client._harvest_account_429_strikes)

    def test_job0_429_rotates_behind_other_account_jobs_preventing_fifo_starvation(self):
        now = time.time()
        row0 = self._insert_harvest_job(
            "job-0-old",
            submitted_epoch=now - 600,
            harvest_after_epoch=now - 20,
            attempts=4,
            conv_id="00000000-0000-4000-8000-000000000001",
        )
        self._insert_harvest_job(
            "job-1-mid",
            submitted_epoch=now - 120,
            harvest_after_epoch=now - 10,
            attempts=0,
            conv_id="00000000-0000-4000-8000-000000000002",
        )
        self._insert_harvest_job(
            "job-2-new",
            submitted_epoch=now - 60,
            harvest_after_epoch=now - 5,
            attempts=0,
            conv_id="00000000-0000-4000-8000-000000000003",
        )

        class _Api429:
            last_failure_retry_after = 60.0

            def live_tail_once(self, conv_id, timeout=None):
                return (None, None, 429, "rate limited")

        with patch.object(self.client._cli, "ChatGPTAPI", return_value=_Api429()):
            self.client._harvest_one(row0)

        ep0 = _ep(self._get_job("job-0-old")["harvest_after"])
        ep1 = _ep(self._get_job("job-1-mid")["harvest_after"])
        ep2 = _ep(self._get_job("job-2-new")["harvest_after"])
        # job-0 hit 429 and must rotate behind job-1 and job-2.
        self.assertLess(ep1, ep2)
        self.assertLess(ep2, ep0)
        # Default 20s base * 2^1 strike = 40s stagger between jobs.
        self.assertGreaterEqual(ep2 - ep1, 40.0)
        self.assertGreaterEqual(ep0 - ep2, 40.0)

        # Verify _harvest_loop dispatches job-1 ahead of job-0 when due.
        past = _iso(now - 5)
        with self.client._connect() as conn:
            conn.execute(
                "UPDATE chatgpt_jobs SET harvest_after=? WHERE job_id='job-1-mid'",
                (past,),
            )
            conn.execute(
                "UPDATE chatgpt_jobs SET harvest_after=? WHERE job_id='job-0-old'",
                (_iso(now - 1),),
            )
        dispatched: list[str] = []
        done = threading.Event()
        with patch.object(
            self.client,
            "_harvest_one",
            side_effect=lambda r: (dispatched.append(r["job_id"]), done.set()),
        ), patch.object(self.client, "_dispatch_queued_jobs"), patch.object(
            self.client, "_sweep_stuck_submitting_jobs"
        ), patch.object(
            self.client, "_dispatch_due_reconciliations"
        ), patch.object(
            self.client, "_record_worker_heartbeat"
        ), patch.object(
            self.client, "_probe_and_recover_auth_unavailable_accounts"
        ), patch.object(
            self.client, "_process_snapshot_refresh_requests"
        ):
            t = threading.Thread(target=self.client._harvest_loop, daemon=True)
            t.start()
            self.assertTrue(done.wait(timeout=5.0))
            self.client._closed = True
            self.client._harvest_wakeup.set()
            t.join(timeout=5.0)
            self.client._closed = False
        self.assertEqual(dispatched[0], "job-1-mid")

    def test_http_429_with_total_timeout_reads_bounded_body_retry_after(self):
        payload = json.dumps(
            {"detail": {"rate_limit": {"resets_in": 135}}}
        ).encode("utf-8")
        fp = _TrackedBodyFP(payload)
        api = _make_bare_api(_FakeHTTPErrorOpener(429, {}, fp))

        status, text = api.req(
            "GET",
            "https://chatgpt.com/backend-api/conversation/" + CONV_ID,
            timeout=30,
            total_timeout=15.0,
        )
        self.assertEqual(status, 429)
        self.assertIn("resets_in", text)
        self.assertEqual(api.last_failure_retry_after, 135.0)
        self.assertEqual(fp.read_sizes, [2048])
        self.assertTrue(fp.closed_flag)
        self.assertTrue(fp.raw._sock.timeouts)
        self.assertLessEqual(fp.raw._sock.timeouts[0], 2.0)

        # Gzip-compressed 429 JSON body with total_timeout.
        gz_payload = gzip.compress(json.dumps({"retry_after": 240}).encode("utf-8"))
        fp_gz = _TrackedBodyFP(gz_payload)
        api_gz = _make_bare_api(
            _FakeHTTPErrorOpener(429, {"Content-Encoding": "gzip"}, fp_gz)
        )
        status_gz, _ = api_gz.req(
            "GET",
            "https://chatgpt.com/backend-api/conversation/" + CONV_ID,
            timeout=30,
            total_timeout=15.0,
        )
        self.assertEqual(status_gz, 429)
        self.assertEqual(api_gz.last_failure_retry_after, 240.0)
        self.assertTrue(fp_gz.closed_flag)

        # Socket timeout during 429 body read must not raise and falls back to Retry-After header.
        fp_timeout = _TrackedBodyFP(b"", raise_on_read=socket.timeout("timed out"))
        api_to = _make_bare_api(
            _FakeHTTPErrorOpener(429, {"Retry-After": "88"}, fp_timeout)
        )
        status_to, _ = api_to.req(
            "GET",
            "https://chatgpt.com/backend-api/conversation/" + CONV_ID,
            timeout=30,
            total_timeout=15.0,
        )
        self.assertEqual(status_to, 429)
        self.assertEqual(api_to.last_failure_retry_after, 88.0)
        self.assertTrue(fp_timeout.closed_flag)

        # Non-429 HTTPError with total_timeout still skips body read.
        fp_500 = _TrackedBodyFP(b'{"error":"boom"}')
        api_500 = _make_bare_api(_FakeHTTPErrorOpener(500, {}, fp_500))
        status_500, text_500 = api_500.req(
            "GET",
            "https://chatgpt.com/backend-api/conversation/" + CONV_ID,
            timeout=30,
            total_timeout=15.0,
        )
        self.assertEqual(status_500, 500)
        self.assertEqual(text_500, "")
        self.assertEqual(fp_500.read_sizes, [])
        self.assertTrue(fp_500.closed_flag)

    def test_session_send_records_shared_harvest_pacing_window(self):
        now = time.time()
        self._insert_harvest_job(
            "job-send-pace",
            account="acct1",
            submitted_epoch=now,
            harvest_after_epoch=now,
        )
        with self.client._connect() as conn:
            conn.execute(
                "UPDATE chatgpt_jobs SET phase='submitting' WHERE job_id='job-send-pace'"
            )
        row = {
            "job_id": "job-send-pace",
            "operation": "session.send",
            "tenant_id": "t1",
            "principal_id": "p1",
            "requested_account": "acct1",
            "conversation_id": CONV_ID,
            "prompt_path": None,
            "active_attempt_id": None,
        }
        self.client._claim_job = Mock(return_value=row)
        self.client._run_operation = Mock(
            return_value={
                "_harvest_pending": True,
                "conversation_id": CONV_ID,
                "account": "acct1",
            }
        )
        before = time.time()
        self.client._execute_job("job-send-pace")

        pacing_until = self.client._get_harvest_pacing_until("acct1")
        self.assertGreaterEqual(pacing_until, before + 20.0)

        saved = self._get_job("job-send-pace")
        self.assertEqual(saved["phase"], "harvesting")
        self.assertGreaterEqual(_ep(saved["harvest_after"]), before + 20.0)

        # Env overrides for pacing cap (90s) and early backoff floor remain supported.
        with patch.dict(
            os.environ,
            {
                "SO_MCP_HARVEST_ACCOUNT_MIN_INTERVAL_SEC": "85.0",
                "SO_MCP_HARVEST_INITIAL_DELAY_SEC": "35.0",
                "SO_MCP_HARVEST_EARLY_BACKOFF_MIN_SEC": "6.0",
            },
            clear=False,
        ):
            self.assertEqual(
                self.client._get_harvest_account_min_interval_seconds(), 85.0
            )
            self.assertEqual(
                self.client._get_harvest_initial_delay_seconds(), 35.0
            )
            self.assertEqual(
                ChatGPTDirectClient._compute_harvest_backoff_seconds(1, 0), 6.0
            )
