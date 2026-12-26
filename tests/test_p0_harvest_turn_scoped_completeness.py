"""Tests for turn-scoped harvest completeness and end_turn=None handling."""

from __future__ import annotations

import json, tempfile, time, unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from scripts.chatgpt_send_pkg import reply_parsing as cli_mod
from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient
from src.session_ops.direct_client_pkg.operation_runner_extract import OperationRunnerExtractMixin


class _Harness(OperationRunnerExtractMixin):
    def __init__(self) -> None:
        self._cli = cli_mod


def _node(nid, parent, role, parts, *, status="finished_successfully", end_turn=True, recipient="all", ctime=100.0):
    msg = {
        "id": nid,
        "author": {"role": role},
        "create_time": ctime,
        "status": status,
        "recipient": recipient,
        "content": {"content_type": "text", "parts": parts},
    }
    if end_turn is not ...:
        msg["end_turn"] = end_turn
    return {"id": nid, "parent": parent, "children": [], "message": msg}


class HarvestTurnScopedCompletenessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.h = _Harness()

    def test_turn2_harvests_with_turn1_structured_and_bad_ctime_e2e(self) -> None:
        now_ep = time.time()
        raw = json.dumps({
            "current_node": "a2",
            "mapping": {
                "u1": _node("u1", None, "user", ["q1"], ctime=now_ep - 60.0),
                "a1": _node("a1", "u1", "assistant", [{"content_type": "badge"}], ctime="bad-ts"),
                "u2": _node("u2", "a1", "user", ["q2"], ctime=now_ep - 2.0),
                "t2": _node("t2", "u2", "assistant", ["tool"], end_turn=False, recipient="python", ctime=now_ep + 1.0),
                "a2": _node("a2", "t2", "assistant", ["final-turn2"], end_turn=None, ctime=now_ep + 2.0),
            },
        })
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            acct_dir = root / "accounts" / "acct1"
            acct_dir.mkdir(parents=True)
            (acct_dir / "access_token.txt").write_text("tok", encoding="utf-8")
            (acct_dir / "cookies.json").write_text("[]", encoding="utf-8")
            c = ChatGPTDirectClient(
                root / "s.db", repository_root=Path(__file__).resolve().parents[1],
                accounts_dir=root / "accounts", runtime_dir=root / "rt", enable_async_harvest=False,
            )
            try:
                c._store_owner("conv-1", "t1", "p1", "acct1")
                now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                with c._db_lock, c._connect() as conn:
                    conn.execute(
                        "INSERT INTO chatgpt_jobs(job_id,tenant_id,principal_id,operation,idempotency_key,"
                        "status,phase,conversation_id,resolved_account,arguments_json,created_at,submitted_at,harvest_after)"
                        " VALUES('j1','t1','p1','session.send','k1','running','harvesting','conv-1','acct1','{}',?,?,?)",
                        (now_iso, now_iso, now_iso),
                    )
                    row = conn.execute("SELECT * FROM chatgpt_jobs WHERE job_id='j1'").fetchone()
                fake_api = mock.Mock()
                fake_api.live_tail_once.return_value = ("", raw, 200, None)
                with (
                    mock.patch.object(c._cli, "ChatGPTAPI", return_value=fake_api),
                    mock.patch.object(c, "_get_harvest_cooldown_until", return_value=0.0),
                    mock.patch.object(c, "_get_harvest_pacing_until", return_value=0.0),
                ):
                    c._harvest_one(row)
                job = c.get_job(job_id="j1", tenant_id="t1", principal_id="p1")
                self.assertEqual(job["status"], "succeeded")
                res = job["result"]
                self.assertEqual(res["response_chars"], len("final-turn2"))
                self.assertEqual(Path(res["archive_path"]).read_text(encoding="utf-8"), "final-turn2")
            finally:
                c.stop()

    def test_flat_mapping_isolates_historical_issues_and_accepts_end_turn_none(self) -> None:
        raw = json.dumps({
            "mapping": {
                "u1": _node("u1", None, "user", ["q1"], ctime=10.0),
                "a1": _node("a1", "u1", "assistant", [{"content_type": "image"}], ctime=11.0),
                "u2": _node("u2", "a1", "user", ["q2"], ctime=20.0),
                "a2": _node("a2", "u2", "assistant", ["ok-flat"], end_turn=None, ctime=21.0),
            },
        })
        replies, complete = self.h._extract_completed_assistant_replies(raw)
        self.assertTrue(complete)
        self.assertEqual(replies, ["ok-flat"])

    def test_target_turn_malformed_structured_or_bad_ctime_rejected(self) -> None:
        for parts, ctime in [([{"content_type": "box"}], 22.0), (["ok"], "not-a-number"), (123, 22.0)]:
            node = _node("a2", "u2", "assistant", parts if isinstance(parts, list) else ["x"], ctime=ctime)
            if not isinstance(parts, list):
                node["message"]["content"]["parts"] = parts
            raw = json.dumps({
                "current_node": "a2",
                "mapping": {"u2": _node("u2", None, "user", ["q2"], ctime=20.0), "a2": node},
            })
            replies, complete = self.h._extract_completed_assistant_replies(raw)
            self.assertFalse(complete)
            self.assertEqual(replies, [])

    def test_end_turn_none_only_when_finished_and_trailing_in_progress_blocked(self) -> None:
        # end_turn=False is rejected even when finished_successfully
        raw_false = json.dumps({
            "current_node": "a1",
            "mapping": {"u1": _node("u1", None, "user", ["q"], ctime=1.0),
                        "a1": _node("a1", "u1", "assistant", ["partial"], end_turn=False, ctime=2.0)},
        })
        self.assertEqual(self.h._extract_completed_assistant_replies(raw_false), ([], True))

        # trailing user-visible in_progress after finished node must mark target incomplete
        raw_trailing = json.dumps({
            "current_node": "a2",
            "mapping": {
                "u1": _node("u1", None, "user", ["q"], ctime=1.0),
                "a1": _node("a1", "u1", "assistant", ["part1"], status="finished_successfully", end_turn=True, ctime=2.0),
                "a2": _node("a2", "a1", "assistant", ["streaming"], status="in_progress", end_turn=None, ctime=3.0),
            },
        })
        replies, complete = self.h._extract_completed_assistant_replies(raw_trailing)
        self.assertFalse(complete)
        self.assertEqual(replies, [])

    def test_empty_mapping_falls_back_to_scan_mapping(self) -> None:
        with mock.patch.object(self.h._cli, "_scan_mapping", return_value=([("m1", "assistant", "fb")], True)):
            self.assertEqual(self.h._extract_completed_assistant_replies("{}"), (["fb"], True))
        with mock.patch.object(self.h._cli, "_scan_mapping", return_value=([("m1", "assistant", "fb")], False)):
            self.assertEqual(self.h._extract_completed_assistant_replies("not-json"), ([], False))
