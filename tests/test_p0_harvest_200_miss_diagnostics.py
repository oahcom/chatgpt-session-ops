"""Regression tests for P0 harvest HTTP 200 miss diagnostic logging."""

from __future__ import annotations

import json
import logging
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient


class TestP0Harvest200MissDiagnostics(unittest.TestCase):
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

    def test_http_200_miss_emits_sampled_diagnostic_logs_without_sensitive_content(self):
        """Root cause C: HTTP 200 misses emit sampled structured diagnostics without leaking prompt/token."""
        now_dt = datetime.now(timezone.utc)
        now_ep = now_dt.timestamp()
        conv_id = "00000000-0000-4000-8000-000000000103"
        job_id = "cgj_00000000-0000-4000-8000-000000000103"
        self._insert_harvesting_job(
            job_id=job_id, conv_id=conv_id, submitted_dt=now_dt, base_asst_count=1, harvest_attempts=0
        )
        secret_prompt = "TOP_SECRET_PROMPT_DO_NOT_LOG_999"
        secret_token = "sk-secret-token-never-log"
        raw_streaming = json.dumps(
            {
                "current_node": "n_a2",
                "mapping": {
                    "n_u2": {
                        "parent": None,
                        "message": {
                            "author": {"role": "user"},
                            "create_time": now_ep - 1.0,
                            "content": {"content_type": "text", "parts": [f"{secret_prompt} {secret_token}"]},
                        },
                    },
                    "n_a2": {
                        "parent": "n_u2",
                        "message": {
                            "author": {"role": "assistant"},
                            "status": "in_progress",
                            "end_turn": False,
                            "recipient": "all",
                            "create_time": now_ep + 2.0,
                            "content": {"content_type": "text", "parts": [secret_prompt]},
                        },
                    },
                },
            }
        )

        def fake_api(account="acct3"):
            return SimpleNamespace(
                account=account,
                live_tail_once=lambda cid, timeout=90: (None, raw_streaming, 200, None),
                last_status=200,
                last_failure_status=None,
            )

        logger_name = "src.session_ops.chatgpt_direct_client"
        with patch.object(self.client._cli, "ChatGPTAPI", side_effect=fake_api):
            with self.assertLogs(logger_name, level="INFO") as cm1:
                self.client._harvest_one(self._get_row(job_id))
            joined1 = "\n".join(cm1.output)
            self.assertIn("chatgpt_harvest_200_miss", joined1)
            self.assertIn("attempts=1", joined1)
            self.assertIn("complete=True", joined1)
            self.assertIn("timed_msgs_count=0", joined1)
            self.assertIn("base_asst_count=1", joined1)
            self.assertIn("latest_node_status=in_progress", joined1)
            self.assertIn("latest_end_turn=False", joined1)
            self.assertIn("latest_ctype=text", joined1)
            self.assertIn(f"raw_bytes={len(raw_streaming.encode('utf-8'))}", joined1)
            self.assertNotIn(secret_prompt, joined1)
            self.assertNotIn(secret_token, joined1)

            with self.assertLogs(logger_name, level="DEBUG") as cm2:
                logging.getLogger(logger_name).debug("sentinel")
                self.client._harvest_one(self._get_row(job_id))
            self.assertNotIn("chatgpt_harvest_200_miss", "\n".join(cm2.output))

            with sqlite3.connect(self.db_path) as conn:
                conn.execute("UPDATE chatgpt_jobs SET harvest_attempts=4 WHERE job_id=?", (job_id,))
            with self.assertLogs(logger_name, level="INFO") as cm5:
                self.client._harvest_one(self._get_row(job_id))
            self.assertIn("chatgpt_harvest_200_miss", "\n".join(cm5.output))
            self.assertIn("attempts=5", "\n".join(cm5.output))

            self.client._harvest_max_seconds = 10.0
            past_iso = (now_dt - timedelta(seconds=12)).strftime("%Y-%m-%dT%H:%M:%SZ")
            with sqlite3.connect(self.db_path) as conn:
                conn.execute(
                    "UPDATE chatgpt_jobs SET harvest_attempts=6, started_at=?, submitted_at=? WHERE job_id=?",
                    (past_iso, past_iso, job_id),
                )
            with self.assertLogs(logger_name, level="WARNING") as cm_final:
                self.client._harvest_one(self._get_row(job_id))
            joined_final = "\n".join(cm_final.output)
            self.assertIn("chatgpt_harvest_200_miss", joined_final)
            self.assertIn("attempts=7", joined_final)
            self.assertIn("chatgpt_harvest_timeout", joined_final)

    def test_summarize_harvest_200_diag_edge_cases(self):
        self.assertEqual(self.client._summarize_harvest_200_diag(None), ("missing", "missing", "missing", 0))
        self.assertEqual(self.client._summarize_harvest_200_diag("not-json"), ("invalid_json", "missing", "missing", 8))
        self.assertEqual(self.client._summarize_harvest_200_diag("[]"), ("invalid_shape", "missing", "missing", 2))
        self.assertEqual(self.client._summarize_harvest_200_diag('{"mapping":{}}'), ("no_mapping", "missing", "missing", 14))
        no_asst = json.dumps({"mapping": {"u1": {"message": {"author": {"role": "user"}}}}})
        self.assertEqual(self.client._summarize_harvest_200_diag(no_asst)[:3], ("no_assistant", "missing", "missing"))
        flat = json.dumps({
            "mapping": {
                "a1": {"message": {"author": {"role": "assistant"}, "status": "finished_successfully", "end_turn": True, "create_time": 10.0, "content": {"content_type": "text"}}},
                "a2": {"message": {"author": {"role": "assistant"}, "status": "in_progress", "end_turn": None, "create_time": 20.0, "content": {"content_type": "code"}}},
            }
        })
        self.assertEqual(self.client._summarize_harvest_200_diag(flat)[:3], ("in_progress", "None", "code"))


if __name__ == "__main__":
    unittest.main()
