"""Regression tests for P0 harvest Turn 2+ completeness and end_turn=None handling."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient


def _u(text: str, ctime, *, parent=None, children=None) -> dict:
    node: dict = {
        "message": {
            "author": {"role": "user"},
            "create_time": ctime,
            "content": {"content_type": "text", "parts": [text]},
        }
    }
    if parent is not None or children is not None:
        node["parent"] = parent
    if children is not None:
        node["children"] = children
    return node


def _a(
    parts,
    ctime,
    *,
    status: str = "finished_successfully",
    end_turn=True,
    recipient: str = "all",
    ctype: str = "text",
    parent=None,
    children=None,
    text_field: str | None = None,
) -> dict:
    content: dict = {"content_type": ctype}
    if text_field is not None:
        content["text"] = text_field
    else:
        content["parts"] = parts
    node: dict = {
        "message": {
            "author": {"role": "assistant"},
            "status": status,
            "end_turn": end_turn,
            "recipient": recipient,
            "create_time": ctime,
            "content": content,
        }
    }
    if parent is not None or children is not None:
        node["parent"] = parent
    if children is not None:
        node["children"] = children
    return node


class TestP0HarvestTurnScopedCompleteness(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "work-items.sqlite3"
        self.accounts_dir = self.root / "accounts"
        self.runtime_dir = self.root / "runtime"
        for acct in ("acct1", "acct3"):
            (self.accounts_dir / acct).mkdir(parents=True, exist_ok=True)
            (self.accounts_dir / acct / "access_token.txt").write_text(f"tok_{acct}", encoding="utf-8")
            (self.accounts_dir / acct / "cookies.json").write_text(
                json.dumps([{"name": "session", "value": "test-cookie", "domain": ".chatgpt.com"}]),
                encoding="utf-8",
            )
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        self.client = ChatGPTDirectClient(
            self.db_path,
            repository_root=Path(__file__).resolve().parents[1],
            accounts_dir=self.accounts_dir,
            runtime_dir=self.runtime_dir,
            max_workers=2,
            allow_multi_worker=True,
            enable_async_harvest=False,
        )
        self.client._harvest_account_min_interval_seconds = 0.0

    def tearDown(self):
        self.client.stop()
        self.tmp.cleanup()

    def _insert_harvesting_job(
        self, *, job_id: str, conv_id: str, submitted_dt: datetime, base_asst_count: int = 1, harvest_attempts: int = 0
    ) -> None:
        self.client._store_owner(conv_id, "t1", "p1", "acct3")
        iso = submitted_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """INSERT INTO chatgpt_jobs(
                       job_id, tenant_id, principal_id, operation, idempotency_key,
                       status, conversation_id, requested_account, resolved_account,
                       created_at, started_at, phase, submitted_at, base_asst_count, harvest_attempts
                   ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    job_id, "t1", "p1", "session.send", f"idem-{job_id}", "running",
                    conv_id, "acct3", "acct3", iso, iso, "harvesting", iso, base_asst_count, harvest_attempts,
                ),
            )

    def _get_row(self, job_id: str):
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            return conn.execute("SELECT * FROM chatgpt_jobs WHERE job_id=?", (job_id,)).fetchone()

    def test_turn2_harvests_when_turn1_has_structured_badge_or_missing_bad_create_time(self):
        """Root cause B: historical Turn 1 structured parts or bad/missing create_time must not poison Turn 2."""
        now_dt = datetime.now(timezone.utc)
        now_ep = now_dt.timestamp()
        conv_id = "00000000-0000-4000-8000-000000000101"
        job_id = "cgj_00000000-0000-4000-8000-000000000101"
        self._insert_harvesting_job(job_id=job_id, conv_id=conv_id, submitted_dt=now_dt, base_asst_count=1)

        raw_payload = json.dumps(
            {
                "current_node": "n_a2_final",
                "mapping": {
                    "n_root": {"parent": None, "children": ["n_u1"], "message": None},
                    "n_u1": _u("turn 1 prompt", now_ep - 120.0, parent="n_root", children=["n_a1_badge"]),
                    "n_a1_badge": _a(
                        ["turn 1 answer", {"content_type": "badge", "title": "source"}],
                        "not-a-timestamp",
                        ctype="multimodal_text",
                        parent="n_u1",
                        children=["n_a1_no_ctime"],
                    ),
                    "n_a1_no_ctime": _a(["turn 1 text"], None, parent="n_a1_badge", children=["n_u2"]),
                    "n_u2": _u("turn 2 prompt", now_ep - 1.0, parent="n_a1_no_ctime", children=["n_a2_tool"]),
                    "n_a2_tool": _a(
                        None, now_ep + 1.0, end_turn=False, recipient="python",
                        ctype="code", text_field="print('tool')", parent="n_u2", children=["n_a2_final"],
                    ),
                    "n_a2_final": _a(["Turn 2 clean reply"], now_ep + 5.0, parent="n_a2_tool", children=[]),
                },
            }
        )

        # Whole-tree _scan_mapping contract remains strict (complete=False due to Turn 1).
        _rows, whole_tree_complete = self.client._cli._scan_mapping(raw_payload)
        self.assertFalse(whole_tree_complete)

        # Turn-scoped harvest extraction succeeds cleanly.
        timed, complete = self.client._extract_completed_assistant_replies_with_times(raw_payload, require_complete=True)
        self.assertTrue(complete)
        self.assertEqual(timed[-1][1], "Turn 2 clean reply")

        def fake_api(account="acct3"):
            return SimpleNamespace(
                account=account,
                live_tail_once=lambda cid, timeout=90: (None, raw_payload, 200, None),
                last_status=200,
                last_failure_status=None,
            )

        with patch.object(self.client._cli, "ChatGPTAPI", side_effect=fake_api):
            self.client._harvest_one(self._get_row(job_id))

        row = self._get_row(job_id)
        self.assertEqual(row["status"], "succeeded")
        result = json.loads(row["result_json"])
        self.assertEqual(result["response_chars"], len("Turn 2 clean reply"))

    def test_flat_mapping_without_current_node_ignores_historical_structured_and_missing_ctime(self):
        """Flat mapping (no current_node) also isolates Turn 1 structured/missing-ctime from Turn 2."""
        now_ep = datetime.now(timezone.utc).timestamp()
        flat_payload = json.dumps(
            {
                "mapping": {
                    "n_u1": _u("u1", now_ep - 100.0),
                    "n_a1_badge": _a(["old", {"content_type": "box", "id": "b1"}], now_ep - 90.0, ctype="multimodal_text"),
                    "n_a1_no_ctime": _a(["old no ctime"], None),
                    "n_u2": _u("u2", now_ep - 5.0),
                    "n_a2": _a(["Turn 2 flat ok"], now_ep + 2.0, end_turn=None),
                }
            }
        )
        timed, complete = self.client._extract_completed_assistant_replies_with_times(flat_payload, require_complete=True)
        self.assertTrue(complete)
        self.assertEqual(timed[-1][1], "Turn 2 flat ok")

    def test_target_reply_malformed_or_structured_still_rejected(self):
        """Strict protection on the target reply itself must remain intact."""
        now_ep = datetime.now(timezone.utc).timestamp()
        malformed_target = json.dumps(
            {
                "current_node": "n_a2_bad",
                "mapping": {
                    "n_u1": {**_u("u1", now_ep - 60.0), "parent": None},
                    "n_a1": _a(["a1"], now_ep - 50.0, parent="n_u1"),
                    "n_u2": _u("u2", now_ep - 10.0, parent="n_a1"),
                    "n_a2_bad": _a(["partial", 12345], now_ep + 5.0, parent="n_u2"),
                },
            }
        )
        timed, complete = self.client._extract_completed_assistant_replies_with_times(malformed_target, require_complete=True)
        self.assertFalse(complete)
        self.assertEqual(timed, [])

        structured_target = json.dumps(
            {
                "current_node": "n_a2_struct",
                "mapping": {
                    "n_u2": {**_u("u2", now_ep - 10.0), "parent": None},
                    "n_a2_struct": _a(
                        ["see image", {"content_type": "image_asset_pointer", "asset_pointer": "file://x"}],
                        now_ep + 5.0,
                        ctype="multimodal_text",
                        parent="n_u2",
                    ),
                },
            }
        )
        timed2, complete2 = self.client._extract_completed_assistant_replies_with_times(structured_target, require_complete=True)
        self.assertFalse(complete2)
        self.assertEqual(timed2, [])

    def test_end_turn_none_accepted_when_finished_while_end_turn_false_and_in_progress_blocked(self):
        """Root cause A: finished_successfully + end_turn=None harvests; end_turn=False and in_progress stay blocked."""
        now_dt = datetime.now(timezone.utc)
        now_ep = now_dt.timestamp()
        conv_id = "00000000-0000-4000-8000-000000000102"
        job_id = "cgj_00000000-0000-4000-8000-000000000102"
        self._insert_harvesting_job(job_id=job_id, conv_id=conv_id, submitted_dt=now_dt, base_asst_count=1)

        def _snap(status: str, end_turn, text: str) -> str:
            return json.dumps(
                {
                    "current_node": "n_a2",
                    "mapping": {
                        "n_a1": {**_a(["Turn 1"], now_ep - 60.0), "parent": None},
                        "n_u2": _u("Turn 2", now_ep - 1.0, parent="n_a1"),
                        "n_a2": _a([text], now_ep + 5.0, status=status, end_turn=end_turn, parent="n_u2"),
                    },
                }
            )

        snaps = [
            _snap("in_progress", None, "still thinking..."),
            _snap("finished_successfully", False, "intermediate step"),
            _snap("finished_successfully", None, "Final reply with null end_turn"),
        ]

        def fake_api(account="acct3"):
            raw = snaps.pop(0)
            return SimpleNamespace(
                account=account,
                live_tail_once=lambda cid, timeout=90: (None, raw, 200, None),
                last_status=200,
                last_failure_status=None,
            )

        with patch.object(self.client._cli, "ChatGPTAPI", side_effect=fake_api):
            self.client._harvest_one(self._get_row(job_id))
            self.assertEqual(self._get_row(job_id)["status"], "running")
            self.client._harvest_one(self._get_row(job_id))
            self.assertEqual(self._get_row(job_id)["status"], "running")
            self.client._harvest_one(self._get_row(job_id))
            row = self._get_row(job_id)
            self.assertEqual(row["status"], "succeeded")
            res = json.loads(row["result_json"])
            self.assertEqual(res["response_chars"], len("Final reply with null end_turn"))


if __name__ == "__main__":
    unittest.main()
