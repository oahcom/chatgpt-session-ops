from __future__ import annotations

import gzip
import io
import json
import socket
import time
import urllib.error
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

from scripts import chatgpt_send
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
    def __init__(
        self,
        payload: bytes,
        *,
        raise_on_read: Exception | None = None,
        with_sock: bool = True,
    ):
        super().__init__(payload)
        self.raw = SimpleNamespace(_sock=_FakeSock() if with_sock else None)
        self.read_sizes: list[int | None] = []
        self.closed_flag = False
        self._raise_on_read = raise_on_read

    def read(self, size: int | None = -1) -> bytes:
        self.read_sizes.append(size)
        if self._raise_on_read is not None:
            raise self._raise_on_read
        return super().read(size)

    def read1(self, size: int = -1) -> bytes:
        return self.read(size)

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


class TestP0Harvest429BodyAndSendPacing(ClientTestCase):
    def setUp(self):
        super().setUp()
        self.client = self.make_client(enable_async_harvest=False)
        self.client._jitter_fn = lambda lo, hi: lo

    def test_http_429_with_total_timeout_reads_bounded_body_retry_after(self):
        payload = json.dumps({"detail": {"rate_limit": {"resets_in": 135}}}).encode("utf-8")
        fp = _TrackedBodyFP(payload)
        api = _make_bare_api(_FakeHTTPErrorOpener(429, {}, fp))
        status, text = api.req(
            "GET", "https://chatgpt.com/backend-api/conversation/" + CONV_ID, timeout=30, total_timeout=15.0
        )
        self.assertEqual(status, 429)
        self.assertIn("resets_in", text)
        self.assertEqual(api.last_failure_retry_after, 135.0)
        self.assertTrue(fp.read_sizes)
        self.assertTrue(all(0 < s <= 512 for s in fp.read_sizes))
        self.assertTrue(fp.closed_flag)
        self.assertTrue(fp.raw._sock.timeouts)
        self.assertLessEqual(fp.raw._sock.timeouts[0], 2.0)

        gz_payload = gzip.compress(json.dumps({"retry_after": 240}).encode("utf-8"))
        fp_gz = _TrackedBodyFP(gz_payload)
        api_gz = _make_bare_api(_FakeHTTPErrorOpener(429, {"Content-Encoding": "gzip"}, fp_gz))
        status_gz, _ = api_gz.req(
            "GET", "https://chatgpt.com/backend-api/conversation/" + CONV_ID, timeout=30, total_timeout=15.0
        )
        self.assertEqual(status_gz, 429)
        self.assertEqual(api_gz.last_failure_retry_after, 240.0)
        self.assertTrue(fp_gz.closed_flag)

        fp_to = _TrackedBodyFP(b"", raise_on_read=socket.timeout("timed out"))
        api_to = _make_bare_api(_FakeHTTPErrorOpener(429, {"Retry-After": "88"}, fp_to))
        status_to, _ = api_to.req(
            "GET", "https://chatgpt.com/backend-api/conversation/" + CONV_ID, timeout=30, total_timeout=15.0
        )
        self.assertEqual(status_to, 429)
        self.assertEqual(api_to.last_failure_retry_after, 88.0)
        self.assertTrue(fp_to.closed_flag)

        fp_500 = _TrackedBodyFP(b'{"error":"boom"}')
        api_500 = _make_bare_api(_FakeHTTPErrorOpener(500, {}, fp_500))
        status_500, text_500 = api_500.req(
            "GET", "https://chatgpt.com/backend-api/conversation/" + CONV_ID, timeout=30, total_timeout=15.0
        )
        self.assertEqual(status_500, 500)
        self.assertEqual(text_500, "")
        self.assertEqual(fp_500.read_sizes, [])
        self.assertTrue(fp_500.closed_flag)

    def test_http_429_without_sock_skips_body_read_and_falls_back_to_retry_after_header(self):
        payload = json.dumps({"detail": {"rate_limit": {"resets_in": 999}}}).encode("utf-8")
        fp = _TrackedBodyFP(payload, with_sock=False)
        api = _make_bare_api(_FakeHTTPErrorOpener(429, {"Retry-After": "77"}, fp))
        status, text = api.req(
            "GET", "https://chatgpt.com/backend-api/conversation/" + CONV_ID, timeout=30, total_timeout=15.0
        )
        self.assertEqual(status, 429)
        self.assertEqual(text, "")
        self.assertEqual(fp.read_sizes, [])
        self.assertEqual(api.last_failure_retry_after, 77.0)
        self.assertTrue(fp.closed_flag)

    def test_http_429_slow_trickle_body_aborts_at_total_deadline(self):
        clock = [100.0]
        chunks = [
            b'{"detail":',
            b'{"rate_limit":',
            b'{"resets_in":',
            b"999",
            b"}}}",
        ]

        class _TrickleBodyFP(_TrackedBodyFP):
            def __init__(self):
                super().__init__(b"")
                self._idx = 0

            def read(self, size: int | None = -1) -> bytes:
                self.read_sizes.append(size)
                clock[0] += 0.35
                if self._idx >= len(chunks):
                    return b""
                out = chunks[self._idx]
                self._idx += 1
                return out

        fp = _TrickleBodyFP()
        api = _make_bare_api(_FakeHTTPErrorOpener(429, {"Retry-After": "66"}, fp))
        with patch.object(chatgpt_send.time, "monotonic", side_effect=lambda: clock[0]):
            status, _ = api.req(
                "GET", "https://chatgpt.com/backend-api/conversation/" + CONV_ID, timeout=30, total_timeout=1.0
            )
        self.assertEqual(status, 429)
        self.assertEqual(len(fp.read_sizes), 3)
        self.assertEqual([round(t, 2) for t in fp.raw._sock.timeouts], [1.0, 0.65, 0.30])
        self.assertEqual(api.last_failure_retry_after, 66.0)
        self.assertTrue(fp.closed_flag)

    def test_session_send_records_shared_harvest_pacing_window(self):
        now = time.time()
        sub_ts = _iso(now)
        with self.client._connect() as conn:
            conn.execute(
                "INSERT INTO chatgpt_jobs ("
                "job_id,tenant_id,principal_id,operation,idempotency_key,status,"
                "conversation_id,requested_account,resolved_account,created_at,"
                "started_at,submitted_at,harvest_after,harvest_attempts,phase,outcome_unknown"
                ") VALUES (?,'t1','p1','session.send',?,'running',?,?,?, ?,?,?,?,0,'submitting',0)",
                ("job-send-pace", "idem-send-pace", CONV_ID, "acct1", "acct1", sub_ts, sub_ts, sub_ts, sub_ts),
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
            return_value={"_harvest_pending": True, "conversation_id": CONV_ID, "account": "acct1"}
        )
        min_interval = self.client._get_harvest_account_min_interval_seconds()
        before = time.time()
        self.client._execute_job("job-send-pace")

        pacing_until = self.client._get_harvest_pacing_until("acct1")
        self.assertGreaterEqual(pacing_until, before + min_interval)
        with self.client._connect() as conn:
            saved = conn.execute(
                "SELECT phase, harvest_after FROM chatgpt_jobs WHERE job_id='job-send-pace'"
            ).fetchone()
        self.assertEqual(saved["phase"], "harvesting")
        self.assertGreaterEqual(_ep(saved["harvest_after"]), before + min_interval)
