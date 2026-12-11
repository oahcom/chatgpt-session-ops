import gzip
import io
import json
import socket
import time
import unittest
import urllib.error
import zlib
from unittest.mock import Mock

import scripts.chatgpt_send as cli


def _make_api():
    api = cli.ChatGPTAPI.__new__(cli.ChatGPTAPI)
    api.is_anon = False
    api.cookie = "c=1"
    api.token = "tok"
    api.account = "acct1"
    api.proxy = ""
    api.fast_submit = False
    api.base_dir = "/tmp"
    return api


class _ChunkResp:
    def __init__(self, chunks, headers=None, status=200):
        self._chunks = list(chunks)
        self.headers = headers or {}
        self.status = status
        self.closed = False

    def read(self, _n=-1):
        return self._chunks.pop(0) if self._chunks else b""

    def close(self):
        self.closed = True


class TestApiTransportRefactor(unittest.TestCase):
    def test_read_stream_until_ack_raw_deflate_and_gzip(self):
        cid = "6b143f15-6b84-83e8-8f85-25afc78b1222"
        payload = f'data: {{"conversation_id": "{cid}"}}\n\ndata: [DONE]\n\n'.encode("utf-8")
        co = zlib.compressobj(level=6, method=zlib.DEFLATED, wbits=-zlib.MAX_WBITS)
        raw_deflate = co.compress(payload) + co.flush()
        sink = []
        resp = _ChunkResp([raw_deflate], headers={"Content-Encoding": "deflate"})
        self.assertTrue(cli.ChatGPTAPI._read_stream_until_ack(resp, sink, until_done=True))
        self.assertEqual(b"".join(sink), raw_deflate)

        gz = gzip.compress(payload)
        sink_gz = []
        resp_gz = _ChunkResp([gz[:12], gz[12:]], headers={"Content-Encoding": "gzip"})
        self.assertTrue(cli.ChatGPTAPI._read_stream_until_ack(resp_gz, sink_gz, until_done=False))

    def test_read_stream_until_ack_deadline_exceeded(self):
        resp = _ChunkResp([b"data: {}\n\n"])
        with self.assertRaises(socket.timeout):
            cli.ChatGPTAPI._read_stream_until_ack(resp, [], deadline=time.monotonic() - 0.1)

    def test_req_return_after_headers_sync_peek_and_non_conv_post(self):
        api = _make_api()
        sse = b'data: {"conversation_id":"6b143f15-6b84-83e8-8f85-25afc78b1222"}\n\ndata: [DONE]\n\n'
        resp = _ChunkResp([sse], headers={"Content-Type": "text/event-stream"}, status=200)
        api._opener = Mock(open=Mock(return_value=resp))
        seen = []
        st, body = api.req(
            "POST", cli.API_BASE + "/backend-api/conversation", {"a": 1},
            on_response_headers=lambda s, h: seen.append((s, h.get("content-type"))),
            return_after_headers=True, defer_sse_drain=False,
        )
        self.assertEqual(st, 200)
        self.assertIn("[DONE]", body)
        self.assertTrue(resp.closed)
        self.assertEqual(seen, [(200, "text/event-stream")])

        resp2 = _ChunkResp([b"ignored"], status=201)
        api._opener = Mock(open=Mock(return_value=resp2))
        st2, body2 = api.req("POST", cli.API_BASE + "/backend-api/other", {"a": 1}, return_after_headers=True)
        self.assertEqual((st2, body2), (201, ""))
        self.assertTrue(resp2.closed)

    def test_req_http_429_skips_body_with_total_timeout_and_urlerror_branches(self):
        api = _make_api()
        fp = io.BytesIO(b"rate limited")
        err = urllib.error.HTTPError("https://chatgpt.com/x", 429, "Too Many", {"Retry-After": "12.5"}, fp)
        api._opener = Mock(open=Mock(side_effect=err))
        st, body = api.req("GET", "https://chatgpt.com/x", total_timeout=5.0)
        self.assertEqual((st, body), (429, ""))
        self.assertEqual(api.last_failure_retry_after, 12.5)
        self.assertTrue(fp.closed)

        api._opener = Mock(open=Mock(side_effect=urllib.error.URLError(socket.timeout("slow"))))
        st_t, body_t = api.req("GET", "https://chatgpt.com/x", timeout=5)
        self.assertEqual(st_t, 0)
        self.assertIn("TIMEOUT_EMPTY", body_t)

        api._opener = Mock(open=Mock(side_effect=urllib.error.URLError("dns fail")))
        st_e, body_e = api.req("GET", "https://chatgpt.com/x", timeout=5)
        self.assertEqual(st_e, 0)
        self.assertTrue(body_e.startswith("EXC "))

    def test_list_conversations_clamping_lease_guard_and_shapes(self):
        api = _make_api()
        calls = []

        def fake_req(_m, _u, **kw):
            calls.append(kw)
            return 200, json.dumps([{"id": "c1", "title": "T", "create_time": 1000}])

        api.req = fake_req
        convs, st, detail = api.list_conversations(
            page_size=2, max_pages=2, timeout=90, total_timeout=None,
            connect_timeout=5, read_timeout=None, deadline_monotonic=time.monotonic() + 20,
        )
        self.assertEqual((st, detail, len(convs)), (200, "", 1))
        self.assertLessEqual(calls[0]["timeout"], 20)
        self.assertLessEqual(calls[0]["total_timeout"], 20)
        self.assertEqual(calls[0]["connect_timeout"], 5)
        self.assertIsNone(calls[0]["read_timeout"])

        api.req = Mock(return_value=(200, "not-json"))
        _, st_j, err_j = api.list_conversations(page_size=2, max_pages=1)
        self.assertEqual((st_j, err_j), (200, "invalid JSON in conversation list"))

        guard_states = iter([True, False])
        api.req = Mock(return_value=(200, json.dumps({"conversations": []})))
        _, st_l, err_l = api.list_conversations(page_size=2, max_pages=1, lease_guard=lambda: next(guard_states))
        self.assertEqual((st_l, err_l), (0, "stale reconciliation fencing token"))


if __name__ == "__main__":
    unittest.main()
