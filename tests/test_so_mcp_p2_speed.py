from __future__ import annotations

import contextlib
import io
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient
from scripts import so_mcp_latency_report as latency


class ClientTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = self.root / "work-items.sqlite3"
        self.accounts = self.root / "accounts"
        self.runtime = self.root / "runtime"
        account = self.accounts / "acct1"
        account.mkdir(parents=True)
        (account / "access_token.txt").write_text("test-token")
        (account / "cookies.json").write_text(
            json.dumps([{"name": "session", "value": "test"}])
        )
        self.runtime.mkdir()
        self.client = None

    def make_client(self, **kwargs):
        self.client = ChatGPTDirectClient(
            self.db,
            repository_root=Path(__file__).resolve().parents[1],
            accounts_dir=self.accounts,
            runtime_dir=self.runtime,
            **kwargs,
        )
        return self.client

    def tearDown(self):
        if self.client is not None:
            self.client.stop()
        self.tmp.cleanup()


class TestHarvestBackoff(ClientTestCase):
    def test_early_dense_probes(self):
        fn = ChatGPTDirectClient._compute_harvest_backoff_seconds
        values = [fn(n, n * 5) for n in range(1, 10)]
        self.assertGreater(len(set(values)), 2)
        self.assertTrue(all(2.0 <= x <= 15.0 for x in values))
        self.assertTrue(any(x <= 5.0 for x in values))

    def test_mid_window(self):
        fn = ChatGPTDirectClient._compute_harvest_backoff_seconds
        values = [fn(n, elapsed) for n, elapsed in
                  ((10, 60), (15, 90), (20, 119))]
        self.assertTrue(all(2.0 <= x <= 15.0 for x in values))

    def test_late_window(self):
        fn = ChatGPTDirectClient._compute_harvest_backoff_seconds
        values = [fn(n, elapsed) for n, elapsed in
                  ((25, 120), (35, 180), (60, 300))]
        self.assertTrue(all(2.0 <= x <= 45.0 for x in values))

    def test_error_bump(self):
        fn = ChatGPTDirectClient._compute_harvest_backoff_seconds
        normal = fn(5, 30)
        error = fn(5, 30, is_error=True)
        self.assertGreaterEqual(error, normal)
        self.assertLessEqual(error, 25.0)

    def test_clamping(self):
        fn = ChatGPTDirectClient._compute_harvest_backoff_seconds
        for value in (fn(0, 0), fn(1, 0), fn(10000, 100000)):
            self.assertGreaterEqual(value, 2.0)
            self.assertLessEqual(value, 45.0)


class TestHarvestElapsed(ClientTestCase):
    def test_iso_z_timestamp(self):
        now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
        row = {
            "submitted_at": "2026-11-30T11:58:00Z",
            "created_at": "2026-11-30T11:50:00Z",
        }
        self.assertAlmostEqual(
            ChatGPTDirectClient._harvest_elapsed_seconds(row, now=now),
            120.0,
        )

    def test_fallback_to_created_at(self):
        now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
        row = {
            "submitted_at": None,
            "created_at": "2026-11-30T11:55:00Z",
        }
        self.assertAlmostEqual(
            ChatGPTDirectClient._harvest_elapsed_seconds(row, now=now),
            300.0,
        )

    def test_invalid_and_missing_timestamps(self):
        for row in (
            {},
            {"submitted_at": "invalid", "created_at": "invalid"},
            {"submitted_at": None, "created_at": None},
        ):
            self.assertEqual(
                ChatGPTDirectClient._harvest_elapsed_seconds(row),
                0.0,
            )


class TestHarvestTermination(ClientTestCase):
    CONV = "00000000-0000-4000-8000-000000000099"

    def insert_job(self, *, submitted_at, attempts):
        with self.client._connect() as conn:
            conn.execute(
                """INSERT INTO chatgpt_jobs (
                    job_id, tenant_id, principal_id, operation,
                    idempotency_key, status, conversation_id,
                    requested_account, resolved_account, created_at,
                    started_at, submitted_at, harvest_after,
                    harvest_attempts, phase, outcome_unknown
                ) VALUES (
                    'job-test', 't1', 'p1', 'session.send',
                    'key-test', 'running', ?, 'auto', 'acct1', ?,
                    ?, ?, ?, ?, 'harvesting', 0
                )""",
                (
                    self.CONV,
                    submitted_at,
                    submitted_at,
                    submitted_at,
                    submitted_at,
                    attempts,
                ),
            )
            return conn.execute(
                "SELECT * FROM chatgpt_jobs WHERE job_id='job-test'"
            ).fetchone()

    def assert_terminal_unknown(self, row):
        with self.client._connect() as conn:
            saved = conn.execute(
                "SELECT * FROM chatgpt_jobs WHERE job_id='job-test'"
            ).fetchone()
        self.assertEqual(saved["status"], "failed")
        self.assertEqual(saved["phase"], "completed")
        self.assertEqual(saved["outcome_unknown"], 1)
        self.assertEqual(
            json.loads(saved["error_json"])["code"],
            "OUTCOME_UNKNOWN",
        )

    def assert_not_terminal_unknown(self, row):
        with self.client._connect() as conn:
            saved = conn.execute(
                "SELECT * FROM chatgpt_jobs WHERE job_id='job-test'"
            ).fetchone()
        self.assertFalse(
            saved["status"] == "failed"
            and saved["phase"] == "completed"
            and saved["outcome_unknown"] == 1
            and json.loads(saved["error_json"] or "{}").get("code")
            == "OUTCOME_UNKNOWN"
        )

    def test_300_seconds_does_not_prematurely_terminate(self):
        self.make_client(
            enable_async_harvest=False,
        )
        old = datetime.now(timezone.utc) - timedelta(seconds=300)
        stamp = old.isoformat().replace("+00:00", "Z")
        row = self.insert_job(submitted_at=stamp, attempts=1)
        self.client._harvest_account_cooldowns["acct1"] = time_value()
        with patch.object(self.client, "_notify_events_dispatcher") as notify:
            self.client._harvest_one(row)
            notify.assert_not_called()
        self.assert_not_terminal_unknown(row)

    def test_configured_wall_clock_deadline_precedes_account_cooldown(self):
        self.make_client(
            enable_async_harvest=False,
        )
        self.client._harvest_max_seconds = 1800.0
        old = datetime.now(timezone.utc) - timedelta(seconds=1801)
        stamp = old.isoformat().replace("+00:00", "Z")
        row = self.insert_job(submitted_at=stamp, attempts=1)
        self.client._harvest_account_cooldowns["acct1"] = time_value()
        with patch.object(self.client, "_notify_events_dispatcher") as notify:
            self.client._harvest_one(row)
            notify.assert_called_once()
        self.assert_terminal_unknown(row)

    def test_attempt_limit_precedes_account_cooldown(self):
        self.make_client(
            enable_async_harvest=False,
        )
        self.client._harvest_max_attempts = 140
        stamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        row = self.insert_job(submitted_at=stamp, attempts=141)
        self.client._harvest_account_cooldowns["acct1"] = time_value()
        with patch.object(self.client, "_notify_events_dispatcher") as notify:
            self.client._harvest_one(row)
            notify.assert_called_once()
        self.assert_terminal_unknown(row)

    def test_harvest_wakeup_during_loop_is_not_lost(self):
        import threading
        import time

        client = self.make_client(enable_async_harvest=False)
        stamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        self.insert_job(submitted_at=stamp, attempts=0)
        wakeup = client._harvest_wakeup
        first_harvest_started = threading.Event()
        release_first_harvest = threading.Event()
        second_harvest_started = threading.Event()
        harvest_calls = 0

        with client._db_lock, client._connect() as conn:
            conn.execute(
                """UPDATE chatgpt_jobs
                   SET status='running', phase='harvesting',
                       harvest_after=NULL
                   WHERE job_id='job-test'"""
            )

        def harvest_one(_row):
            nonlocal harvest_calls
            harvest_calls += 1
            if harvest_calls == 1:
                first_harvest_started.set()
                self.assertTrue(release_first_harvest.wait(timeout=3.0))
            elif harvest_calls == 2:
                second_harvest_started.set()

        client._harvest_one = harvest_one
        loop_thread = threading.Thread(target=client._harvest_loop, daemon=True)
        loop_thread.start()
        try:
            self.assertTrue(first_harvest_started.wait(timeout=3.0))
            wakeup.set()
            started_at = time.monotonic()
            release_first_harvest.set()
            self.assertTrue(second_harvest_started.wait(timeout=0.85))
            self.assertLess(time.monotonic() - started_at, 0.85)
        finally:
            release_first_harvest.set()
            client.stop()
            loop_thread.join(timeout=3.0)
        self.assertFalse(loop_thread.is_alive())
        self.assertGreaterEqual(harvest_calls, 2)

    def test_harvest_due_partial_index_exists(self):
        client = self.make_client(enable_async_harvest=False)
        with client._connect() as conn:
            row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='index' AND name='idx_chatgpt_jobs_harvest_due'"
            ).fetchone()
        self.assertIsNotNone(row)
        self.assertIn("WHERE status='running' AND phase='harvesting'", row["sql"])

    def test_harvest_loop_runs_multiple_accounts_concurrently_without_starvation(self):
        import threading

        client = self.make_client(enable_async_harvest=False)
        base = datetime.now(timezone.utc) - timedelta(seconds=120)
        with client._db_lock, client._connect() as conn:
            # Insert 12 earlier due jobs on acct1 (> old LIMIT 10) plus 1 later due job on acct2.
            for idx in range(12):
                ts = (base + timedelta(seconds=idx)).isoformat(timespec="seconds").replace("+00:00", "Z")
                conn.execute(
                    """INSERT INTO chatgpt_jobs (
                        job_id, tenant_id, principal_id, operation,
                        idempotency_key, status, conversation_id,
                        requested_account, resolved_account, created_at,
                        started_at, submitted_at, harvest_after,
                        harvest_attempts, phase, outcome_unknown
                    ) VALUES (
                        ?, 't1', 'p1', 'session.send',
                        ?, 'running', ?, 'auto', 'acct1', ?,
                        ?, ?, ?, 0, 'harvesting', 0
                    )""",
                    (
                        f"job-acct1-{idx:02d}",
                        f"key-acct1-{idx:02d}",
                        self.CONV,
                        ts,
                        ts,
                        ts,
                        ts,
                    ),
                )
            ts_acct2 = (base + timedelta(seconds=30)).isoformat(timespec="seconds").replace("+00:00", "Z")
            conn.execute(
                """INSERT INTO chatgpt_jobs (
                    job_id, tenant_id, principal_id, operation,
                    idempotency_key, status, conversation_id,
                    requested_account, resolved_account, created_at,
                    started_at, submitted_at, harvest_after,
                    harvest_attempts, phase, outcome_unknown
                ) VALUES (
                    'job-acct2-00', 't1', 'p1', 'session.send',
                    'key-acct2-00', 'running', ?, 'auto', 'acct2', ?,
                    ?, ?, ?, 0, 'harvesting', 0
                )""",
                (self.CONV, ts_acct2, ts_acct2, ts_acct2, ts_acct2),
            )

        acct1_entered = threading.Event()
        release_acct1 = threading.Event()
        acct2_entered = threading.Event()
        state_lock = threading.Lock()
        acct1_active = 0
        acct1_max_concurrent = 0

        def fake_harvest_one(row):
            nonlocal acct1_active, acct1_max_concurrent
            account = row["resolved_account"]
            job_id = row["job_id"]
            if account == "acct1":
                with state_lock:
                    acct1_active += 1
                    acct1_max_concurrent = max(acct1_max_concurrent, acct1_active)
                try:
                    acct1_entered.set()
                    release_acct1.wait(timeout=3.0)
                    with client._db_lock, client._connect() as conn:
                        conn.execute(
                            "UPDATE chatgpt_jobs SET status='succeeded', phase='completed' WHERE job_id=?",
                            (job_id,),
                        )
                finally:
                    with state_lock:
                        acct1_active -= 1
            elif account == "acct2":
                with client._db_lock, client._connect() as conn:
                    conn.execute(
                        "UPDATE chatgpt_jobs SET status='succeeded', phase='completed' WHERE job_id=?",
                        (job_id,),
                    )
                acct2_entered.set()

        client._harvest_one = fake_harvest_one
        loop_thread = threading.Thread(target=client._harvest_loop, daemon=True)
        loop_thread.start()
        try:
            self.assertTrue(acct1_entered.wait(timeout=2.0), "acct1 harvest did not start")
            self.assertTrue(
                acct2_entered.wait(timeout=2.0),
                "acct2 harvest was starved or blocked by acct1",
            )
            self.assertEqual(acct1_max_concurrent, 1)
        finally:
            release_acct1.set()
            client.stop(wait_timeout=3.0)
            loop_thread.join(timeout=3.0)
        self.assertFalse(loop_thread.is_alive())
        self.assertFalse(client.shutdown_timed_out)


def time_value():
    import time
    return time.time() + 3600


class TestSendTailOptimization(ClientTestCase):
    CONV = "00000000-0000-4000-8000-000000000099"

    @staticmethod
    def raw_history():
        return json.dumps({
            "mapping": {
                "parent-message": {
                    "message": {"create_time": 100.0}
                }
            }
        })

    def make_api(self, raw, prefetched=False):
        api = SimpleNamespace(
            account="acct1",
            is_anon=False,
            live_tail_once=Mock(return_value=(None, raw, 200, None)),
            cached_tail=Mock(return_value=None),
            requirements=Mock(side_effect=RuntimeError("STOP")),
        )
        if prefetched:
            api._prefetched_tail_conv_id = self.CONV
            api._prefetched_tail_raw = raw
            api._prefetched_tail = None
        return api

    def invoke_send(self, api):
        from scripts.chatgpt_send import _send_prompt_impl
        with self.assertRaisesRegex(RuntimeError, "STOP"):
            _send_prompt_impl(
                api, self.CONV, "unused.txt", text="test", thinking=False
            )

    def test_prefetched_raw_skips_second_get(self):
        api = self.make_api(self.raw_history(), prefetched=True)
        self.invoke_send(api)
        api.live_tail_once.assert_not_called()

    def test_live_tail_raw_is_parsed(self):
        api = self.make_api(self.raw_history())
        self.invoke_send(api)
        api.live_tail_once.assert_called_once_with(self.CONV)

    def test_mock_without_instance_parser(self):
        api = self.make_api(self.raw_history(), prefetched=True)
        self.assertFalse(hasattr(api, "tail_from_mapping"))
        self.invoke_send(api)
        api.live_tail_once.assert_not_called()

    def test_run_operation_reuses_api_and_prefetches_history(self):
        self.make_client(enable_async_harvest=True)
        self.client._store_owner(self.CONV, "t1", "p1", "acct1")
        raw = self.raw_history()
        api = SimpleNamespace(
            account="acct1",
            live_tail_once=Mock(return_value=(None, raw, 200, None)),
            last_fast_submit_acked=True,
            last_failure_status=None,
        )
        captured = {}

        def send(instance, conv, prompt):
            instance.last_fast_submit_acked = True
            captured["api"] = instance
            captured["conv"] = conv
            captured["prefetched"] = getattr(
                instance, "_prefetched_tail_raw", None
            )
            return 200, "", SimpleNamespace(
                reply_complete=False, send_truncated=False
            )

        row = {
            "operation": "session.send",
            "tenant_id": "t1",
            "principal_id": "p1",
            "requested_account": "auto",
            "conversation_id": self.CONV,
            "prompt_path": "prompt.txt",
            "job_id": "job-test",
            "active_attempt_id": None,
        }
        with patch.object(
            self.client._cli, "ChatGPTAPI", return_value=api
        ) as factory, patch.object(
            self.client._cli, "send_prompt", side_effect=send
        ), patch.object(
            self.client, "_active_accounts", return_value=["acct1"]
        ), patch.object(
            self.client, "_load_rotation_state", return_value={}
        ), patch.object(
            self.client._cli, "is_unavailable", return_value=False
        ):
            result = self.client._run_operation(row)

        self.assertEqual(factory.call_count, 1)
        self.assertIs(captured["api"], api)
        self.assertEqual(captured["conv"], self.CONV)
        self.assertTrue(getattr(captured["api"], "_skip_pre_post_tail", False))
        self.assertEqual(result["_harvest_pending"], True)
        api.live_tail_once.assert_not_called()


class TestLatencyReport(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "jobs.sqlite3"
        self.now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
        with sqlite3.connect(self.db) as conn:
            conn.execute("""
                CREATE TABLE chatgpt_jobs (
                    job_id TEXT PRIMARY KEY,
                    status TEXT, created_at TEXT, started_at TEXT,
                    submitted_at TEXT, completed_at TEXT,
                    harvest_attempts INTEGER, phase TEXT,
                    operation TEXT, resolved_account TEXT, error_json TEXT
                )
            """)
            def stamp(seconds):
                return (self.now - timedelta(seconds=seconds)).isoformat().replace(
                    "+00:00", "Z"
                )

            rows = [
                ("sync", "succeeded", 3600, 3590, None, 3580, 0),
                ("async1", "succeeded", 7200, 7190, 7180, 7150, 4),
                ("async2", "succeeded", 10800, 10790, 10780, 10750, 2),
                ("stuck", "running", 1000, 950, 900, None, 3),
            ]
            for jid, status, created, started, submitted, completed, attempts in rows:
                conn.execute("""
                    INSERT INTO chatgpt_jobs VALUES (
                        ?, ?, ?, ?, ?, ?, ?, 'completed',
                        'session.send', 'acct1', NULL
                    )
                """, (
                    jid, status, stamp(created), stamp(started),
                    stamp(submitted) if submitted else None,
                    stamp(completed) if completed else None,
                    attempts,
                ))

    def tearDown(self):
        self.tmp.cleanup()

    def build(self, **kwargs):
        return latency.build_latency_report(
            self.db, now=self.now, **kwargs
        )

    def test_build_metrics_and_histogram(self):
        report = self.build()
        self.assertEqual(report["summary"]["jobs"], 4)
        self.assertEqual(report["summary"]["succeeded"], 3)
        self.assertEqual(report["summary"]["stuck"], 1)
        self.assertTrue(report["hourly"])
        histogram = {
            (x["attempts"], x["status"]): x["count"]
            for x in report["harvest_attempts"]
        }
        self.assertEqual(histogram[(4, "succeeded")], 1)
        self.assertEqual(histogram[(3, "running")], 1)

    def test_hour_filter(self):
        report = self.build(hours=2)
        self.assertEqual(report["summary"]["jobs"], 3)
        self.assertEqual(report["summary"]["succeeded"], 2)

    def test_stuck_detection(self):
        report = self.build(stuck_seconds=300)
        self.assertEqual(len(report["stuck_jobs"]), 1)
        self.assertEqual(report["stuck_jobs"][0]["job_id"], "stuck")

    def test_format_report(self):
        output = latency.format_report(self.build())
        self.assertIn("SO MCP ChatGPT latency report", output)
        self.assertIn("Hourly latency", output)
        self.assertIn("Harvest attempts", output)
        self.assertIn("stuck", output)

    def test_json_cli(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = latency.main(["--db", str(self.db), "--json"])
        self.assertEqual(result, 0)
        self.assertIn("hourly", json.loads(output.getvalue()))

    def test_text_cli(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = latency.main(["--db", str(self.db)])
        self.assertEqual(result, 0)
        self.assertIn("Hourly latency", output.getvalue())

    def test_cli_hours_filter(self):
        output = io.StringIO()
        with patch.object(
            latency, "datetime", wraps=datetime
        ) as mocked_datetime, contextlib.redirect_stdout(output):
            mocked_datetime.now.return_value = self.now
            result = latency.main([
                "--db", str(self.db), "--hours", "2", "--json"
            ])
        self.assertEqual(result, 0)
        self.assertEqual(json.loads(output.getvalue())["summary"]["jobs"], 3)

    def test_read_only_database(self):
        latency.build_latency_report(self.db, now=self.now)
        with sqlite3.connect(self.db) as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM chatgpt_jobs").fetchone()[0],
                4,
            )

    def test_empty_result_filter(self):
        report = self.build(hours=0.01)
        self.assertEqual(report["summary"]["jobs"], 0)

    def test_invalid_hours(self):
        for bad in (0, -1, float("nan"), float("inf"), float("-inf")):
            with self.subTest(hours=bad):
                with self.assertRaises(ValueError):
                    self.build(hours=bad)
        for arg in ("0", "-5", "nan", "inf", "-inf"):
            with self.subTest(cli_arg=arg):
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    rc = latency.main(["--db", str(self.db), f"--hours={arg}"])
                self.assertEqual(rc, 2)
                self.assertIn("hours", err.getvalue())

    def test_invalid_stuck_seconds_and_cli_error_exit(self):
        for bad in (-1, float("nan"), float("inf"), float("-inf")):
            with self.subTest(stuck_seconds=bad):
                with self.assertRaises(ValueError):
                    self.build(stuck_seconds=bad)
        for arg in ("-5", "nan", "inf", "-inf"):
            with self.subTest(cli_arg=arg):
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    rc = latency.main(["--db", str(self.db), f"--stuck-seconds={arg}"])
                self.assertEqual(rc, 2)
                self.assertIn("stuck_seconds", err.getvalue())

    def test_stuck_age_origin_fallbacks_and_minimal_schema(self):
        minimal_db = Path(self.tmp.name) / "minimal.sqlite3"
        with sqlite3.connect(minimal_db) as conn:
            conn.execute("""
                CREATE TABLE chatgpt_jobs (
                    job_id TEXT PRIMARY KEY,
                    status TEXT, created_at TEXT, started_at TEXT,
                    submitted_at TEXT, completed_at TEXT,
                    harvest_attempts INTEGER
                )
            """)
            t_created = (self.now - timedelta(seconds=600)).isoformat().replace("+00:00", "Z")
            t_sub = (self.now - timedelta(seconds=400)).isoformat().replace("+00:00", "Z")
            conn.execute(
                "INSERT INTO chatgpt_jobs VALUES ('q-created', 'queued', ?, NULL, NULL, NULL, 0)",
                (t_created,),
            )
            conn.execute(
                "INSERT INTO chatgpt_jobs VALUES ('r-submitted', 'running', ?, NULL, ?, NULL, 1)",
                (t_created, t_sub),
            )
        report = latency.build_latency_report(
            minimal_db, now=self.now.replace(tzinfo=None), stuck_seconds=300
        )
        by_id = {item["job_id"]: item for item in report["stuck_jobs"]}
        self.assertEqual(by_id["q-created"]["age_origin"], "created_at")
        self.assertIsNone(by_id["q-created"]["phase"])
        self.assertEqual(by_id["r-submitted"]["age_origin"], "submitted_at")
        self.assertEqual(report["stuck_jobs"][0]["job_id"], "q-created")

    def test_missing_required_columns_and_no_stuck_format(self):
        bad_db = Path(self.tmp.name) / "bad.sqlite3"
        with sqlite3.connect(bad_db) as conn:
            conn.execute("CREATE TABLE chatgpt_jobs (job_id TEXT)")
        with self.assertRaisesRegex(RuntimeError, "chatgpt_jobs missing columns"):
            latency.build_latency_report(bad_db, now=self.now)

        output = latency.format_report(self.build(stuck_seconds=10000))
        self.assertIn("Stuck jobs\n  none", output)


if __name__ == "__main__":
    unittest.main()
