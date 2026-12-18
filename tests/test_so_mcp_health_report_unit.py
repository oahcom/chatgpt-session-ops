"""Boundary unit tests for scripts/so_mcp_health_report.py."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from scripts import so_mcp_health_report as hr


def _make_db() -> sqlite3.Connection:
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript(
        """
        CREATE TABLE chatgpt_jobs (
            operation TEXT,
            status TEXT,
            created_at TEXT,
            submitted_at TEXT,
            outcome_unknown INTEGER,
            error_json TEXT,
            resolved_account TEXT,
            requested_account TEXT,
            conversation_id TEXT
        );
        CREATE TABLE chatgpt_session_owners (
            conversation_id TEXT,
            account TEXT
        );
        CREATE TABLE chatgpt_account_health (
            account TEXT,
            state TEXT,
            reason TEXT
        );
        """
    )
    return db


class TestSoMcpHealthReportUnit(unittest.TestCase):
    def test_load_rotation_structured_legacy_and_invalid(self) -> None:
        self.assertEqual(hr.load_rotation(None), [])
        with tempfile.TemporaryDirectory() as tmp:
            structured = Path(tmp) / "structured.json"
            structured.write_text(
                json.dumps(
                    {
                        "order": ["acct1", "", 123],
                        "unavailable": {
                            "acct2": {"reason": "401 unauthorized"},
                            "acct3": "cooldown",
                            "": {"reason": "ignored"},
                        },
                        "operator_disabled": ["acct4", ""],
                    }
                ),
                encoding="utf-8",
            )
            entries = hr.load_rotation(str(structured))
            self.assertEqual(
                entries,
                [
                    {"account": "acct1", "in_rotation_order": True},
                    {"reason": "401 unauthorized", "account": "acct2", "unavailable": True},
                    {"reason": "cooldown", "account": "acct3", "unavailable": True},
                    {"account": "acct4", "operator_disabled": True},
                ],
            )

            legacy_dict = Path(tmp) / "legacy_dict.json"
            legacy_dict.write_text(
                json.dumps({"accounts": {"acct5": {"state": "unauthorized"}, "bad": "skip"}}),
                encoding="utf-8",
            )
            self.assertEqual(
                hr.load_rotation(str(legacy_dict)),
                [{"account": "acct5", "state": "unauthorized"}],
            )

            legacy_list = Path(tmp) / "legacy_list.json"
            legacy_list.write_text(json.dumps([{"name": "acct6"}, "bad"]), encoding="utf-8")
            self.assertEqual(hr.load_rotation(str(legacy_list)), [{"name": "acct6"}])

            bad_json = Path(tmp) / "bad.json"
            bad_json.write_text("{broken", encoding="utf-8")
            self.assertEqual(hr.load_rotation(str(bad_json)), [])

    def test_build_report_aggregates_jobs_health_and_rotations(self) -> None:
        db = _make_db()
        now_iso = datetime.now(timezone.utc).isoformat()
        db.execute(
            "INSERT INTO chatgpt_session_owners VALUES (?, ?)",
            ("conv-1", "acct1"),
        )
        db.executemany(
            "INSERT INTO chatgpt_jobs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("session.send", "succeeded", now_iso, now_iso, 0, None, None, "auto", "conv-1"),
                (
                    "session.create",
                    "failed",
                    now_iso,
                    None,
                    0,
                    json.dumps({"code": "DEPENDENCY_UNAVAILABLE"}),
                    "acct1",
                    "acct1",
                    None,
                ),
                (
                    "session.send",
                    "error",
                    now_iso,
                    now_iso,
                    0,
                    json.dumps({"code": "DEPENDENCY_UNAVAILABLE"}),
                    "acct2",
                    "acct2",
                    None,
                ),
                (
                    "session.create",
                    "failed",
                    now_iso,
                    now_iso,
                    0,
                    json.dumps({"code": "UNAUTHENTICATED"}),
                    None,
                    "acct3",
                    None,
                ),
                ("session.send", "queued", now_iso, None, 0, None, "auto", "auto", None),
            ],
        )
        db.executemany(
            "INSERT INTO chatgpt_account_health VALUES (?, ?, ?)",
            [
                ("acct1", "healthy", None),
                ("acct2", "cooldown_persistence_failed", "disk"),
                ("acct4", "operator_disabled", "manual"),
                ("acct5", "auth_unavailable", "401"),
            ],
        )
        with tempfile.TemporaryDirectory() as tmp:
            rot = Path(tmp) / "rot.json"
            rot.write_text(
                json.dumps(
                    {
                        "order": ["acct1", "acct6"],
                        "unavailable": {"acct4": {"reason": "401"}},
                        "operator_disabled": ["acct4"],
                    }
                ),
                encoding="utf-8",
            )
            report = hr.build_report(db, hours=24, rotation_file=str(rot))

        self.assertEqual(report["overall"], {"total": 5, "success": 1, "failure": 3, "other": 1})
        self.assertEqual(
            report["dependency_unavailable"],
            {
                "session.create": {"pre_submit": 1, "post_submit": 0},
                "session.send": {"pre_submit": 0, "post_submit": 1},
            },
        )
        self.assertEqual(report["accounts"]["acct1"]["success_rate"], 50.0)
        self.assertEqual(report["credential_refresh"], ["acct3", "acct5"])
        self.assertEqual(report["operator_disabled"], ["acct4"])
        self.assertEqual(report["healthy_accounts"], ["acct1", "acct6"])
        db.close()


if __name__ == "__main__":
    unittest.main()
