"""Regression test for #517 (+5L) harvest lineage mapping in outcome-unknown hardening."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from unittest.mock import Mock

from tests.test_so_mcp_p2_speed import ClientTestCase


CONV_ID = "00000000-0000-4000-8000-000000000099"
USER_MESSAGE_ID = str(uuid.uuid4())
ASSISTANT_MESSAGE_ID = "00000000-0000-4000-8000-000000000098"
PROMPT = "the exact submitted prompt"


def _mapping_body():
    return json.dumps({
        "mapping": {
            "user-node": {
                "parent": None,
                "children": ["assistant-node"],
                "message": {
                    "id": USER_MESSAGE_ID,
                    "author": {"role": "user"},
                    "content": {"parts": [PROMPT]},
                },
            },
            "assistant-node": {
                "parent": "user-node",
                "children": [],
                "message": {
                    "id": ASSISTANT_MESSAGE_ID,
                    "author": {"role": "assistant"},
                    "status": "finished_successfully",
                    "end_turn": True,
                    "recipient": "all",
                    "content": {"parts": ["verified reply"]},
                },
            },
        }
    })


class TestCSO517OutcomeUnknownLineageRegression(ClientTestCase):
    def setUp(self):
        super().setUp()
        self.client = self.make_client(enable_async_harvest=False)
        for name in ("ChatGPTAPI", "_scan_mapping"):
            original = getattr(self.client._cli, name)
            self.addCleanup(setattr, self.client._cli, name, original)
        self.client._jitter_fn = lambda _low, _high: 2.5

    def insert_harvest_job(self, *, submitted_at=None, attempts=0):
        submitted_at = submitted_at or (
            datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        )
        with self.client._connect() as conn:
            conn.execute(
                """INSERT INTO chatgpt_jobs (
                    job_id, tenant_id, principal_id, operation,
                    idempotency_key, status, conversation_id,
                    requested_account, resolved_account, created_at,
                    started_at, submitted_at, harvest_after,
                    harvest_attempts, phase, outcome_unknown
                ) VALUES (
                    'job-hardening', 't1', 'p1', 'session.send',
                    'key-hardening', 'running', ?, 'auto', 'acct1', ?,
                    ?, ?, ?, ?, 'harvesting', 0
                )""",
                (
                    CONV_ID,
                    submitted_at,
                    submitted_at,
                    submitted_at,
                    submitted_at,
                    attempts,
                ),
            )
            return conn.execute(
                "SELECT * FROM chatgpt_jobs WHERE job_id='job-hardening'"
            ).fetchone()

    def saved_job(self):
        with self.client._connect() as conn:
            return conn.execute(
                "SELECT * FROM chatgpt_jobs WHERE job_id='job-hardening'"
            ).fetchone()

    def test_successful_http_200_clears_account_rate_limit_strikes_with_lineage(self):
        self.insert_harvest_job()
        with self.client._connect() as conn:
            conn.execute(
                "UPDATE chatgpt_jobs SET base_asst_count=0 WHERE job_id='job-hardening'"
            )
        row = self.saved_job()
        self.client._harvest_account_429_strikes["acct1"] = 3
        self.client._cli.ChatGPTAPI = Mock()
        api = self.client._cli.ChatGPTAPI.return_value
        api.live_tail_once.return_value = (
            None,
            _mapping_body(),
            200,
            None,
        )
        self.client._cli._scan_mapping = Mock(
            return_value=([(ASSISTANT_MESSAGE_ID, "assistant", "reply")], True)
        )

        self.client._harvest_one(row)

        self.assertEqual(self.client._harvest_account_429_strikes["acct1"], 3)
        self.assertEqual(self.client._harvest_account_clean_streaks["acct1"], 1)
        self.assertEqual(self.saved_job()["status"], "succeeded")
