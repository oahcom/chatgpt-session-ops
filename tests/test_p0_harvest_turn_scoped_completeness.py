"""Tests for turn-scoped harvest completeness and end_turn=None handling."""

from __future__ import annotations

import json, tempfile, time, unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from scripts.chatgpt_send_pkg import reply_parsing as cli_mod
from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient
from src.session_ops.direct_client_pkg.operation_runner_extract import (
    OperationRunnerExtractMixin,
    extract_completed_assistant_reply_for_user_message as _by_user,
)


class _Harness(OperationRunnerExtractMixin):
    _cli = cli_mod


def _node(nid, parent, role, parts, *, status="finished_successfully", end_turn=True, recipient="all", ctime=100.0):
    msg = {"id": nid, "author": {"role": role}, "create_time": ctime, "status": status,
           "recipient": recipient, "content": {"content_type": "text", "parts": parts}, "end_turn": end_turn}
    return {"id": nid, "parent": parent, "children": [], "message": msg}


class HarvestTurnScopedCompletenessTests(unittest.TestCase):
    h = _Harness()
    def _ex(self, raw): return self.h._extract_completed_assistant_replies(raw)

    def test_turn2_harvests_with_turn1_structured_and_bad_ctime_e2e(self) -> None:
        ep = time.time()
        raw = json.dumps({"current_node": "a2", "mapping": {
            "u1": _node("u1", None, "user", ["q1"], ctime=ep - 60),
            "a1": _node("a1", "u1", "assistant", [{"content_type": "badge"}], ctime="bad"),
            "u2": _node("u2", "a1", "user", ["q2"], ctime=ep - 2),
            "t2": _node("t2", "u2", "assistant", ["tool"], end_turn=False, recipient="python", ctime=ep + 1),
            "a2": _node("a2", "t2", "assistant", ["final-turn2"], end_turn=None, ctime=ep + 2),
        }})
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ad = root / "accounts" / "acct1"; ad.mkdir(parents=True)
            (ad / "access_token.txt").write_text("tok", encoding="utf-8")
            (ad / "cookies.json").write_text("[]", encoding="utf-8")
            c = ChatGPTDirectClient(root / "s.db", repository_root=Path(__file__).resolve().parents[1],
                                    accounts_dir=root / "accounts", runtime_dir=root / "rt", enable_async_harvest=False)
            try:
                c._store_owner("conv-1", "t1", "p1", "acct1")
                ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                with c._db_lock, c._connect() as conn:
                    conn.execute(
                        "INSERT INTO chatgpt_jobs(job_id,tenant_id,principal_id,operation,idempotency_key,"
                        "status,phase,conversation_id,resolved_account,arguments_json,created_at,submitted_at,harvest_after)"
                        " VALUES('j1','t1','p1','session.send','k1','running','harvesting','conv-1','acct1','{}',?,?,?)",
                        (ts, ts, ts),
                    )
                    row = conn.execute("SELECT * FROM chatgpt_jobs WHERE job_id='j1'").fetchone()
                api = mock.Mock(); api.live_tail_once.return_value = ("", raw, 200, None)
                with (mock.patch.object(c._cli, "ChatGPTAPI", return_value=api),
                      mock.patch.object(c, "_get_harvest_cooldown_until", return_value=0.0),
                      mock.patch.object(c, "_get_harvest_pacing_until", return_value=0.0)):
                    c._harvest_one(row)
                job = c.get_job(job_id="j1", tenant_id="t1", principal_id="p1")
                self.assertEqual(job["status"], "succeeded")
                self.assertEqual(Path(job["result"]["archive_path"]).read_text(encoding="utf-8"), "final-turn2")
            finally:
                c.stop()

    def test_flat_mapping_and_undated_turn2_user(self) -> None:
        raw = json.dumps({"mapping": {
            "u1": _node("u1", None, "user", ["q1"], ctime=10.0),
            "a1": _node("a1", "u1", "assistant", [{"content_type": "image"}], ctime=11.0),
            "u2": _node("u2", "a1", "user", ["q2"], ctime=None),
            "a2": _node("a2", "u2", "assistant", ["ok-t2"], end_turn=None, ctime=21.0),
        }})
        self.assertEqual(self._ex(raw), (["ok-t2"], True))

    def test_target_turn_malformed_structured_or_bad_ctime_rejected(self) -> None:
        for parts, ct in [([{"content_type": "box"}], 22.0), (["ok"], "bad"), (123, 22.0)]:
            node = _node("a2", "u2", "assistant", parts if isinstance(parts, list) else ["x"], ctime=ct)
            if not isinstance(parts, list):
                node["message"]["content"]["parts"] = parts
            raw = json.dumps({"current_node": "a2", "mapping": {"u2": _node("u2", None, "user", ["q"], ctime=20.0), "a2": node}})
            self.assertEqual(self._ex(raw), ([], False))

    def test_end_turn_false_and_trailing_in_progress_blocked(self) -> None:
        raw_f = json.dumps({"current_node": "a1", "mapping": {
            "u1": _node("u1", None, "user", ["q"], ctime=1.0),
            "a1": _node("a1", "u1", "assistant", ["partial"], end_turn=False, ctime=2.0),
        }})
        self.assertEqual(self._ex(raw_f), ([], True))
        raw_t = json.dumps({"current_node": "a2", "mapping": {
            "u1": _node("u1", None, "user", ["q"], ctime=1.0),
            "a1": _node("a1", "u1", "assistant", ["p1"], ctime=2.0),
            "a2": _node("a2", "a1", "assistant", ["mid"], status="in_progress", end_turn=None, ctime=3.0),
        }})
        self.assertEqual(self._ex(raw_t), ([], False))

    def test_empty_mapping_falls_back_to_scan_mapping(self) -> None:
        with mock.patch.object(cli_mod, "_scan_mapping", return_value=([("m1", "assistant", "fb")], True)):
            self.assertEqual(self._ex("{}"), (["fb"], True))
        with mock.patch.object(cli_mod, "_scan_mapping", return_value=([("m1", "assistant", "fb")], False)):
            self.assertEqual(self._ex("bad"), ([], False))

    def test_user_message_main_path_isolates_turn1_and_blocks_target_issues(self) -> None:
        raw = json.dumps({"current_node": "a2", "mapping": {
            "u1": _node("u1", None, "user", ["q1"], ctime=10.0),
            "a1": _node("a1", "u1", "assistant", [{"content_type": "badge"}], ctime="bad"),
            "u2": _node("u2", "a1", "user", ["q2"], ctime=20.0),
            "a2": _node("a2", "u2", "assistant", ["ok-u2"], end_turn=None, ctime=21.0),
        }})
        self.assertEqual(_by_user(cli_mod, raw, "u2"), ((21.0, "ok-u2"), True))
        raw_bad = json.dumps({"current_node": "a3", "mapping": {
            "u2": _node("u2", None, "user", ["q2"], ctime=20.0),
            "a2": _node("a2", "u2", "assistant", ["done"], ctime=21.0),
            "a3": _node("a3", "a2", "assistant", ["mid"], status="in_progress", end_turn=None, ctime=22.0),
        }})
        self.assertEqual(_by_user(cli_mod, raw_bad, "u2"), (None, False))

    def test_forked_sibling_branch_isolation(self) -> None:
        for bp, kw in ((["x"], {"status": "in_progress", "end_turn": None}), ([{"content_type": "box"}], {})):
            m = {"u1": _node("u1", None, "user", ["q"], ctime=10.0),
                 "a_bad": _node("a_bad", "u1", "assistant", bp, ctime=12.0, **kw),
                 "a_ok": _node("a_ok", "u1", "assistant", ["ok"], ctime=11.0)}
            self.assertEqual(_by_user(cli_mod, json.dumps({"current_node": "a_ok", "mapping": m}), "u1"), ((11.0, "ok"), True))
            self.assertEqual(_by_user(cli_mod, json.dumps({"current_node": "a_bad", "mapping": m}), "u1"), (None, False))

    def test_order_independent_and_earlier_issue_not_masked(self) -> None:
        for bp, bc in [([{"content_type": "box"}], 21.0), ([123], 21.0), (["x"], "bad")]:
            pair = [("u2", _node("u2", None, "user", ["q"], ctime=20.0)),
                    ("a1", _node("a1", "u2", "assistant", bp, ctime=bc)),
                    ("a2", _node("a2", "a1", "assistant", ["cap"], ctime=22.0))]
            for items in (pair, pair[::-1]):
                raw = json.dumps({"current_node": "a2", "mapping": dict(items)})
                self.assertEqual(self._ex(raw), ([], False))
                self.assertEqual(_by_user(cli_mod, raw, "u2"), (None, False))
                if bc != "bad":
                    self.assertEqual(self._ex(json.dumps({"mapping": dict(items)})), ([], False))
