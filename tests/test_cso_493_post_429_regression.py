"""Regression tests for #493 conversation POST 429 UNKNOWN invariant and cooldown rotation."""

from __future__ import annotations

import json
import sqlite3
from unittest.mock import patch

import pytest

from scripts import chatgpt_send as sender
from tests.test_chatgpt_direct_client import (
    _stop_direct_clients_after_each_test,
    make_client,
)


def test_chatgpt_conversation_post_429_preserves_unknown_certainty_and_retry_after():
    api = sender.ChatGPTAPI.__new__(sender.ChatGPTAPI)
    api.last_headers = {"retry-after": "45"}
    api.req = lambda *_args, **_kwargs: (429, "rate limited")
    status, _response = api.send(
        "conversation-id", "prompt", "parent-id", "requirements", "proof"
    )
    assert status == 429
    assert api.last_send_certainty == "UNKNOWN"
    assert api.last_failure_stage == "conversation_post"
    assert api.last_failure_submitted is None
    assert api.last_failure_status == 429
    assert api.last_failure_retry_after == 45.0


def test_mcp_session_create_post_429_e2e(tmp_path, monkeypatch):
    c, A1, A2, NS, OU, ts = (
        make_client(tmp_path),
        "acct1",
        "acct2",
        "NOT_SUBMITTED",
        "OUTCOME_UNKNOWN",
        "2026-01-01T00:00:00Z",
    )
    try:
        with patch.object(c, "_execute_job"):
            j1, j2, j3 = [
                c.enqueue(
                    principal_id="p",
                    tenant_id="t",
                    operation="session.create",
                    arguments={"account": a, "prompt": k},
                    idempotency_key=k,
                )["job_id"]
                for a, k in (("auto", "k1"), ("auto", "k2"), (A1, "k3"))
            ]
        cli, rc, cs, rl = c._cli, c._cli.ChatGPTAPI, [], {A1}

        class FA:
            is_anon, last_status, last_body, last_send_certainty = False, 200, "", None
            _rate_seconds_from = staticmethod(rc._rate_seconds_from)
            extract_reply_sse_checked = staticmethod(rc.extract_reply_sse_checked)
            _retry_after = rc._retry_after
            send = rc.send

            def __init__(s, account=A1):
                s.account, s.base_dir, s.last_headers = account, str(c.runtime_dir), {}

            def requirements(s):
                cs.append(("req", s.account))
                return "t", "p"

            def req(s, *a, **kw):
                cs.append(("post", s.account))
                if s.account in rl:
                    s.last_status, s.last_headers, s.last_body = 429, {"retry-after": "80"}, "{}"
                    return 429, "{}"
                s.last_status = 200
                cb = kw.get("on_response_headers")
                cb and cb(200, {})
                return 200, ""

        for k, v in (
            ("ChatGPTAPI", FA),
            ("log_begin", lambda *a, **k: ("t", "/tmp/b")),
            ("log_end", lambda *a, **k: None),
        ):
            monkeypatch.setattr(cli, k, v)
        # Job 1 hits conversation POST 429 on acct1: must NOT downgrade POST_STARTED
        # or rotate to acct2, but MUST persist cooldown and advance cursor.
        c._execute_job(j1)
        assert cs == [("req", A1), ("post", A1)]
        q = lambda cn, j: (
            [
                tuple(r)
                for r in cn.execute(
                    "SELECT account,state,http_status FROM chatgpt_session_create_receipts WHERE job_id=? ORDER BY created_at",
                    (j,),
                )
            ],
            tuple(
                cn.execute(
                    "SELECT status,phase,outcome_unknown,error_json FROM chatgpt_jobs WHERE job_id=?",
                    (j,),
                ).fetchone()
            ),
        )
        with c._connect() as cn:
            r1, w1 = q(cn, j1)
            rot = cli.load_rotation()
        assert (
            r1,
            w1[0],
            w1[2],
            json.loads(w1[3]),
            rot["unavailable"][A1]["ttl"],
            rot["cursor"],
        ) == ([(A1, OU, None)], "failed", 1, {"code": OU, "retryable": False}, 80, 1)
        # Job 2 (independent) skips cooled acct1 and succeeds on acct2 (no deadlock).
        cs.clear()
        c._execute_job(j2)
        assert cs == [("req", A2), ("post", A2)]
        with c._connect() as cn:
            r2, w2 = q(cn, j2)
            cn.execute("UPDATE chatgpt_jobs SET status='running',started_at=? WHERE job_id=?", (ts, j3))
        assert (r2, w2[:3]) == ([(A2, "SUBMITTED", 200)], ("running", "RECONCILE_PENDING", 0))
        # DB triggers must strictly forbid POST_STARTED -> NOT_SUBMITTED even with http_status=429.
        c.mark_session_create_post_started(
            j3, A1, "123e4567-e89b-42d3-a456-426614174088", allowed_accounts=(A1,)
        )
        er = lambda m: pytest.raises(sqlite3.IntegrityError, match=m)
        for s in (f"state='{NS}',http_status=429", f"state='{NS}',http_status=500", f"state='{NS}'"):
            with c._connect() as cn, er("invalid session.create"):
                cn.execute(f"UPDATE chatgpt_session_create_receipts SET {s} WHERE job_id=?", (j3,))
        with sqlite3.connect(c.database_path) as cn:
            cn.execute(
                "INSERT INTO chatgpt_work_item_submit_receipts(attempt_id,job_id,work_item_id,tenant_id,principal_id,account,conversation_id,session_link_id,state,created_at,post_started_at) VALUES('a','j','w','t','p',?,'c','s','POST_STARTED',?,?)",
                (A1, ts, ts),
            )
            for s in (f"state='{NS}',http_status=429", f"state='{NS}'"):
                with er("invalid WorkItem"):
                    cn.execute(f"UPDATE chatgpt_work_item_submit_receipts SET {s} WHERE attempt_id='a'")
    finally:
        c.stop()
