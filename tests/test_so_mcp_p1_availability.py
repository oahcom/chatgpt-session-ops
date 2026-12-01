from __future__ import annotations

import importlib.util
import contextlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
DIRECT_CLIENT_PATH = ROOT / "src" / "session_ops" / "chatgpt_direct_client.py"
CHATGPT_SEND_PATH = ROOT / "scripts" / "chatgpt_send.py"
HEALTH_REPORT_PATH = ROOT / "scripts" / "so_mcp_health_report.py"


def load_module(module_name: str, path: Path):
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError("Unable to load module: %s" % path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def make_private_directory(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)


def create_report_database(path: Path) -> None:
    """Create the minimal report schema and representative P1 evidence."""
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            CREATE TABLE chatgpt_jobs (
                job_id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL,
                principal_id TEXT NOT NULL,
                operation TEXT NOT NULL,
                idempotency_key TEXT NOT NULL,
                status TEXT NOT NULL,
                conversation_id TEXT,
                requested_account TEXT,
                resolved_account TEXT,
                prompt_path TEXT,
                created_at TEXT NOT NULL,
                started_at TEXT,
                completed_at TEXT,
                result_json TEXT,
                error_json TEXT,
                outcome_unknown INTEGER NOT NULL DEFAULT 0,
                payload_hash TEXT,
                phase TEXT,
                harvest_after TEXT,
                harvest_attempts INTEGER NOT NULL DEFAULT 0,
                submitted_at TEXT,
                base_asst_count INTEGER,
                active_attempt_id TEXT
            );

            CREATE TABLE chatgpt_session_owners (
                conversation_id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL,
                principal_id TEXT NOT NULL,
                account TEXT NOT NULL,
                created_at TEXT
            );

            CREATE TABLE chatgpt_account_health (
                account TEXT PRIMARY KEY,
                state TEXT,
                reason TEXT,
                updated_at TEXT
            );
            """
        )

        now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()

        jobs = [
            # session.create: known pre-submit dependency failure
            (
                "create-pre",
                "session.create",
                "failed",
                "auto",
                None,
                None,
                0,
                None,
                {
                    "code": "DEPENDENCY_UNAVAILABLE",
                    "detail": "requirements unavailable before conversation POST",
                    "retryable": True,
                },
            ),
            # session.create: dependency failure after submission boundary
            (
                "create-post",
                "session.create",
                "failed",
                "auto",
                "acct3",
                now,
                0,
                now,
                {
                    "code": "DEPENDENCY_UNAVAILABLE",
                    "detail": "dependency failure after submission",
                    "retryable": False,
                },
            ),
            # session.send: known pre-submit dependency failure
            (
                "send-pre",
                "session.send",
                "failed",
                "auto",
                None,
                None,
                0,
                None,
                {
                    "code": "DEPENDENCY_UNAVAILABLE",
                    "detail": "requirements unavailable before conversation POST",
                    "retryable": True,
                },
            ),
            # session.send: dependency failure after submission boundary
            (
                "send-post",
                "session.send",
                "failed",
                "acct7",
                "acct7",
                now,
                0,
                now,
                {
                    "code": "DEPENDENCY_UNAVAILABLE",
                    "detail": "dependency failure after submission",
                    "retryable": False,
                },
            ),
            # A successful send on the same account contributes to its rate.
            (
                "send-success",
                "session.send",
                "succeeded",
                "acct3",
                "acct3",
                now,
                0,
                now,
                None,
            ),
            # An authentication failure contributes to credential refresh.
            (
                "auth-failure",
                "session.send",
                "failed",
                "acct4",
                "acct4",
                None,
                0,
                None,
                {
                    "code": "UNAUTHENTICATED",
                    "detail": "credentials rejected",
                    "retryable": False,
                },
            ),
        ]

        for (
            job_id,
            operation,
            status,
            requested_account,
            resolved_account,
            submitted_at,
            outcome_unknown,
            completed_at,
            error,
        ) in jobs:
            conn.execute(
                """
                INSERT INTO chatgpt_jobs (
                    job_id, tenant_id, principal_id, operation,
                    idempotency_key, status, conversation_id, requested_account,
                    resolved_account, created_at, completed_at,
                    submitted_at, outcome_unknown, error_json
                ) VALUES (?, 'tenant-a', 'principal-a', ?, ?, ?, ?, ?, ?, ?,
                          ?, ?, ?, ?)
                """,
                (
                    job_id,
                    operation,
                    "idem-" + job_id,
                    status,
                    "conversation-send-pre" if job_id == "send-pre" else None,
                    requested_account,
                    resolved_account,
                    now,
                    completed_at,
                    submitted_at,
                    outcome_unknown,
                    json.dumps(error) if error is not None else None,
                ),
            )

        conn.executemany(
            """
            INSERT INTO chatgpt_session_owners (
                conversation_id, tenant_id, principal_id, account, created_at
            ) VALUES (?, 'tenant-a', 'principal-a', ?, ?)
            """,
            [
                ("conversation-send-pre", "acct3", now),
                ("conversation-send-post", "acct7", now),
                ("conversation-auth-failure", "acct4", now),
            ],
        )

        conn.executemany(
            """
            INSERT INTO chatgpt_account_health (
                account, state, reason, updated_at
            ) VALUES (?, ?, ?, ?)
            """,
            [
                ("acct1", "healthy", "", now),
                ("acct3", "healthy", "", now),
                (
                    "acct4",
                    "auth_unavailable",
                    "HTTP 401 credentials rejected",
                    now,
                ),
                ("acct5", "healthy", "", now),
                ("acct6", "healthy", "", now),
                ("acct7", "healthy", "", now),
                ("acct8", "healthy", "", now),
            ],
        )
        conn.commit()
    finally:
        conn.close()


def create_rotation_file(path: Path) -> None:
    path.write_text(
        json.dumps(
            {
                "order": [
                    "acct1",
                    "acct2",
                    "acct3",
                    "acct4",
                    "acct6",
                    "acct5",
                    "acct7",
                    "acct8",
                ],
                "unavailable": {
                    "acct6": {
                        "reason": "HTTP 401（认证失效，需重新提取凭据）",
                        "at": "2026-11-30T06:00:00Z",
                        "epoch": 1796039926.7,
                        "ttl": 21600.0,
                    }
                },
                "operator_disabled": ["acct5"],
                "created": {"not-an-account": True},
                "failures": {"not-an-account": 4},
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )


def walk_values(value):
    """Yield nested dict/list values for report-schema-tolerant assertions."""
    yield value
    if isinstance(value, dict):
        for child in value.values():
            yield from walk_values(child)
    elif isinstance(value, list):
        for child in value:
            yield from walk_values(child)


def find_nested_key(value, key):
    for item in walk_values(value):
        if isinstance(item, dict) and key in item:
            yield item[key]


class TestP1CooldownPolicy(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cli = load_module(
            "chatgpt_send_p1_availability_tests",
            CHATGPT_SEND_PATH,
        )

    def test_cooldown_constants_are_separate(self):
        self.assertEqual(self.cli.COOLDOWN_429, 180)
        self.assertEqual(self.cli.COOLDOWN_403, 900)
        self.assertEqual(self.cli.COOLDOWN_5XX, 30)

    def test_429_retry_after_is_bounded(self):
        compute = self.cli.compute_account_cooldown

        self.assertEqual(compute(429, retry_after=1), 5)
        self.assertEqual(compute(429, retry_after=5), 5)
        self.assertEqual(compute(429, retry_after=120), 120)
        self.assertEqual(compute(429, retry_after=3600), 3600)
        self.assertEqual(compute(429, retry_after=99999), 3600)

    def test_429_invalid_retry_after_uses_default(self):
        compute = self.cli.compute_account_cooldown

        for value in (None, 0, -1, float("nan"), float("inf"), "invalid"):
            with self.subTest(retry_after=value):
                self.assertEqual(
                    compute(429, retry_after=value),
                    self.cli.COOLDOWN_429,
                )

    def test_403_uses_its_own_cooldown(self):
        self.assertEqual(
            self.cli.compute_account_cooldown(403),
            self.cli.COOLDOWN_403,
        )

    def test_5xx_uses_short_transient_cooldown(self):
        compute = self.cli.compute_account_cooldown

        for status in (500, 501, 502, 503, 504, 599):
            with self.subTest(status=status):
                self.assertEqual(compute(status), self.cli.COOLDOWN_5XX)

    def test_transport_failure_uses_fifteen_seconds(self):
        self.assertEqual(
            self.cli.compute_account_cooldown(0),
            15,
        )

    def test_small_healthy_pool_caps_transient_cooldown_at_fifteen(self):
        compute = self.cli.compute_account_cooldown

        for pool_size in (1, 2, 3):
            with self.subTest(pool_size=pool_size):
                self.assertEqual(
                    compute(503, healthy_pool_size=pool_size),
                    15,
                )
                self.assertEqual(
                    compute(0, healthy_pool_size=pool_size),
                    15,
                )

    def test_pool_larger_than_three_does_not_apply_small_pool_cap(self):
        self.assertEqual(
            self.cli.compute_account_cooldown(
                503,
                healthy_pool_size=4,
            ),
            self.cli.COOLDOWN_5XX,
        )

    def test_non_transient_statuses_have_no_transient_cooldown(self):
        compute = self.cli.compute_account_cooldown

        for status in (400, 401, 404, 413, 422):
            with self.subTest(status=status):
                self.assertEqual(compute(status), 0)

    def test_attempt_create_uses_healthy_pool_size_for_5xx_cooldown(self):
        from unittest.mock import patch

        class StubAPI:
            last_failure_stage = "conversation"
            last_failure_submitted = False
            last_status = 503

        attempts = []

        def run_with_pool(pool):
            st = {
                "failures": {},
                "unavailable": {},
                "operator_disabled": [],
            }
            with (
                patch.object(self.cli, "ChatGPTAPI", return_value=StubAPI()),
                patch.object(self.cli, "send_prompt", return_value=(503, None, None)),
                patch.object(
                    self.cli,
                    "mutate_rotation",
                    side_effect=lambda fn: (fn(st), st)[1],
                ),
                patch.object(self.cli, "_rotation_primary", return_value=pool),
            ):
                self.cli._attempt_create(
                    st, "acct1", "prompt.txt", attempts
                )
            return st

        small_pool_state = run_with_pool(["acct1", "acct2", "acct3"])
        self.assertEqual(
            small_pool_state["unavailable"]["acct1"]["ttl"], 15
        )

        large_pool_state = run_with_pool(
            ["acct1", "acct2", "acct3", "acct4"]
        )
        self.assertEqual(
            large_pool_state["unavailable"]["acct1"]["ttl"], 30
        )


class TestPreSubmitRetryHelpers(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        module = load_module(
            "chatgpt_direct_client_p1_availability_tests",
            DIRECT_CLIENT_PATH,
        )
        cls.client_class = module.ChatGPTDirectClient

    def make_api(
        self,
        *,
        stage="requirements",
        certainty="NOT_SUBMITTED",
        failure_status=503,
    ):
        api = mock.Mock()
        api.last_send_stage = stage
        api.last_send_certainty = certainty
        api.last_failure_status = failure_status
        return api

    def test_requirements_transport_failure_is_transient(self):
        api = self.make_api(failure_status=0)
        self.assertTrue(
            self.client_class._is_pre_submit_transient_requirements_failure(
                api,
                0,
            )
        )

    def test_requirements_5xx_is_transient(self):
        for status in (500, 502, 503, 504):
            with self.subTest(status=status):
                api = self.make_api(failure_status=status)
                self.assertTrue(
                    self.client_class._is_pre_submit_transient_requirements_failure(
                        api,
                        status,
                    )
                )

    def test_401_403_429_are_not_transient(self):
        for status in (401, 403, 429):
            with self.subTest(status=status):
                api = self.make_api(failure_status=status)
                self.assertFalse(
                    self.client_class._is_pre_submit_transient_requirements_failure(
                        api,
                        status,
                    )
                )

    def test_non_requirements_failure_is_not_transient(self):
        api = self.make_api(
            stage="conversation",
            failure_status=503,
        )
        self.assertFalse(
            self.client_class._is_pre_submit_transient_requirements_failure(
                api,
                503,
            )
        )

    def test_unknown_or_submitted_certainty_is_not_transient(self):
        for certainty in (None, "UNKNOWN", "SUBMITTED"):
            with self.subTest(certainty=certainty):
                api = self.make_api(
                    certainty=certainty,
                    failure_status=503,
                )
                self.assertFalse(
                    self.client_class._is_pre_submit_transient_requirements_failure(
                        api,
                        503,
                    )
                )

    def make_delay_client(self, jitter_fn):
        client = self.client_class.__new__(self.client_class)
        client._pre_submit_retry_base_delay = 0.25
        client._pre_submit_retry_max_delay = 1.5
        client._jitter_fn = jitter_fn
        return client

    def test_retry_delay_uses_jitter_and_exponential_ceiling(self):
        calls = []

        def deterministic_jitter(low, high):
            calls.append((low, high))
            return high / 2

        client = self.make_delay_client(deterministic_jitter)

        self.assertEqual(client._pre_submit_retry_delay(1), 0.125)
        self.assertEqual(client._pre_submit_retry_delay(2), 0.25)
        self.assertEqual(client._pre_submit_retry_delay(3), 0.5)
        self.assertEqual(
            calls,
            [
                (0.0, 0.25),
                (0.0, 0.5),
                (0.0, 1.0),
            ],
        )

    def test_retry_delay_is_capped(self):
        client = self.make_delay_client(
            lambda low, high: high * 100
        )
        self.assertEqual(client._pre_submit_retry_delay(10), 1.5)

    def test_invalid_jitter_falls_back_to_ceiling(self):
        client = self.make_delay_client(
            lambda low, high: float("nan")
        )
        self.assertEqual(client._pre_submit_retry_delay(1), 0.25)


class TestDurableRetryGate(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        module = load_module(
            "chatgpt_direct_client_durable_gate_tests",
            DIRECT_CLIENT_PATH,
        )
        cls.client_class = module.ChatGPTDirectClient

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        os.chmod(self.root, 0o700)
        self.db_path = self.root / "work-items.sqlite3"

        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE chatgpt_jobs (
                job_id TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                submitted_at TEXT,
                outcome_unknown INTEGER NOT NULL DEFAULT 0,
                active_attempt_id TEXT
            );

            CREATE TABLE chatgpt_session_create_receipts (
                job_id TEXT NOT NULL,
                attempt_id TEXT NOT NULL,
                state TEXT NOT NULL,
                PRIMARY KEY(job_id, attempt_id)
            );
            """
        )
        conn.execute(
            """
            INSERT INTO chatgpt_jobs (
                job_id, status, submitted_at, outcome_unknown,
                active_attempt_id
            ) VALUES ('job-create', 'running', NULL, 0, 'attempt-1')
            """
        )
        conn.execute(
            """
            INSERT INTO chatgpt_session_create_receipts (
                job_id, attempt_id, state
            ) VALUES ('job-create', 'attempt-1', 'PREPARED')
            """
        )
        conn.execute(
            """
            INSERT INTO chatgpt_jobs (
                job_id, status, submitted_at, outcome_unknown,
                active_attempt_id
            ) VALUES ('job-send', 'running', NULL, 0, NULL)
            """
        )
        conn.commit()
        conn.close()

        self.client = self.client_class.__new__(self.client_class)
        self.client._db_lock = __import__("threading").RLock()
        def connect():
            conn = sqlite3.connect(self.db_path, timeout=5)
            conn.row_factory = sqlite3.Row
            return contextlib.closing(conn)

        self.client._connect = connect

    def update_job(self, job_id, **fields):
        allowed = {
            "status",
            "submitted_at",
            "outcome_unknown",
            "active_attempt_id",
        }
        if not fields or any(key not in allowed for key in fields):
            raise AssertionError("Unexpected test job field")
        assignments = ", ".join("%s=?" % key for key in fields)
        values = list(fields.values()) + [job_id]
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "UPDATE chatgpt_jobs SET %s WHERE job_id=?" % assignments,
                values,
            )
            conn.commit()
        finally:
            conn.close()

    def update_receipt(self, state):
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                """
                UPDATE chatgpt_session_create_receipts
                SET state=?
                WHERE job_id='job-create' AND attempt_id='attempt-1'
                """,
                (state,),
            )
            conn.commit()
        finally:
            conn.close()

    def test_create_retry_allowed_only_for_running_prepared_attempt(self):
        self.assertTrue(
            self.client._pre_submit_retry_state_allows(
                "job-create",
                attempt_id="attempt-1",
                require_prepared_receipt=True,
            )
        )

    def test_create_retry_denied_after_post_started(self):
        self.update_receipt("POST_STARTED")
        self.assertFalse(
            self.client._pre_submit_retry_state_allows(
                "job-create",
                attempt_id="attempt-1",
                require_prepared_receipt=True,
            )
        )

    def test_create_retry_denied_after_submitted(self):
        self.update_receipt("SUBMITTED")
        self.assertFalse(
            self.client._pre_submit_retry_state_allows(
                "job-create",
                attempt_id="attempt-1",
                require_prepared_receipt=True,
            )
        )

    def test_create_retry_denied_after_outcome_unknown(self):
        self.update_job("job-create", outcome_unknown=1)
        self.assertFalse(
            self.client._pre_submit_retry_state_allows(
                "job-create",
                attempt_id="attempt-1",
                require_prepared_receipt=True,
            )
        )

    def test_create_retry_denied_when_job_is_not_running(self):
        self.update_job("job-create", status="failed")
        self.assertFalse(
            self.client._pre_submit_retry_state_allows(
                "job-create",
                attempt_id="attempt-1",
                require_prepared_receipt=True,
            )
        )

    def test_create_retry_denied_when_job_has_submitted_at(self):
        self.update_job(
            "job-create",
            submitted_at="2026-11-30T06:00:00Z",
        )
        self.assertFalse(
            self.client._pre_submit_retry_state_allows(
                "job-create",
                attempt_id="attempt-1",
                require_prepared_receipt=True,
            )
        )

    def test_create_retry_denied_when_active_attempt_changes(self):
        self.update_job(
            "job-create",
            active_attempt_id="attempt-2",
        )
        self.assertFalse(
            self.client._pre_submit_retry_state_allows(
                "job-create",
                attempt_id="attempt-1",
                require_prepared_receipt=True,
            )
        )

    def test_send_retry_allowed_when_job_is_running_and_unsubmitted(self):
        self.assertTrue(
            self.client._pre_submit_retry_state_allows("job-send")
        )

    def test_send_retry_denied_when_submitted_at_is_set(self):
        self.update_job(
            "job-send",
            submitted_at="2026-11-30T06:00:00Z",
        )
        self.assertFalse(
            self.client._pre_submit_retry_state_allows("job-send")
        )

    def test_send_retry_denied_when_outcome_is_unknown(self):
        self.update_job("job-send", outcome_unknown=1)
        self.assertFalse(
            self.client._pre_submit_retry_state_allows("job-send")
        )

    def test_missing_job_fails_closed(self):
        self.assertFalse(
            self.client._pre_submit_retry_state_allows("does-not-exist")
        )

    def test_missing_receipt_fails_closed_for_create(self):
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                """
                DELETE FROM chatgpt_session_create_receipts
                WHERE job_id='job-create'
                """
            )
            conn.commit()
        finally:
            conn.close()

        self.assertFalse(
            self.client._pre_submit_retry_state_allows(
                "job-create",
                attempt_id="attempt-1",
                require_prepared_receipt=True,
            )
        )


class TestHealthReport(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        os.chmod(self.root, 0o700)

        self.db_path = self.root / "work-items.sqlite3"
        self.rotation_path = self.root / "account-rotation.json"
        create_report_database(self.db_path)
        create_rotation_file(self.rotation_path)

    def run_report(self, *, as_json=False):
        command = [
            sys.executable,
            str(HEALTH_REPORT_PATH),
            "--db",
            str(self.db_path),
            "--hours",
            "24",
            "--rotation-file",
            str(self.rotation_path),
        ]
        if as_json:
            command.append("--json")

        return subprocess.run(
            command,
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            check=False,
        )

    def test_text_report_runs_and_contains_key_sections(self):
        result = self.run_report(as_json=False)
        self.assertEqual(
            result.returncode,
            0,
            msg="stdout:\n%s\nstderr:\n%s" % (result.stdout, result.stderr),
        )

        output = result.stdout.lower()
        self.assertTrue(output.strip())
        self.assertIn("session.create", output)
        self.assertIn("session.send", output)
        self.assertIn("dependency_unavailable", output)

    def test_json_report_is_valid_json(self):
        result = self.run_report(as_json=True)
        self.assertEqual(
            result.returncode,
            0,
            msg="stdout:\n%s\nstderr:\n%s" % (result.stdout, result.stderr),
        )
        report = json.loads(result.stdout)
        self.assertIsInstance(report, dict)

    def test_json_report_contains_create_and_send_dependency_breakdown(self):
        result = self.run_report(as_json=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)

        serialized = json.dumps(report, ensure_ascii=False).lower()
        self.assertIn("session.create", serialized)
        self.assertIn("session.send", serialized)
        self.assertIn("dependency_unavailable", serialized)

        # The report should distinguish jobs known to have failed before
        # submission from jobs whose failure occurred after submission.
        self.assertIn("pre_submit", serialized)
        self.assertIn("post_submit", serialized)

    def test_json_report_recovers_send_account_from_owner_mapping(self):
        result = self.run_report(as_json=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)

        serialized = json.dumps(report, ensure_ascii=False)
        self.assertIn("acct3", serialized)
        self.assertIn("acct7", serialized)

        # The failed send jobs deliberately omit conversation account
        # information in their job rows. Their account attribution must be
        # recovered through chatgpt_session_owners.
        account_stats = list(find_nested_key(report, "accounts"))
        self.assertTrue(
            account_stats,
            msg="JSON report has no accounts section",
        )
        stats_blob = json.dumps(account_stats, ensure_ascii=False)
        self.assertIn("acct3", stats_blob)
        self.assertIn("acct7", stats_blob)

    def test_json_report_credential_refresh_includes_auth_and_rotation_401(self):
        result = self.run_report(as_json=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)

        refresh_values = list(find_nested_key(report, "credential_refresh"))
        self.assertTrue(
            refresh_values,
            msg="JSON report has no credential_refresh section",
        )
        refresh_blob = json.dumps(refresh_values, ensure_ascii=False)

        self.assertIn("acct4", refresh_blob)
        self.assertIn("acct6", refresh_blob)
        self.assertNotIn("acct5", refresh_blob)

    def test_json_report_excludes_metadata_keys_from_healthy_accounts(self):
        result = self.run_report(as_json=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)

        healthy_values = list(find_nested_key(report, "healthy_accounts"))
        self.assertTrue(
            healthy_values,
            msg="JSON report has no healthy_accounts section",
        )
        healthy_blob = json.dumps(healthy_values, ensure_ascii=False)

        self.assertNotIn('"created"', healthy_blob)
        self.assertNotIn('"failures"', healthy_blob)
        self.assertNotIn('"unavailable"', healthy_blob)
        self.assertNotIn("acct5", healthy_blob)
        self.assertNotIn("acct6", healthy_blob)

    def test_load_rotation_normalizes_real_rotation_schema(self):
        module = load_module(
            "so_mcp_health_report_rotation_test",
            HEALTH_REPORT_PATH,
        )
        entries = module.load_rotation(str(self.rotation_path))

        self.assertIsInstance(entries, list)
        self.assertTrue(entries)

        by_account = {}
        for entry in entries:
            if isinstance(entry, dict) and entry.get("account"):
                by_account.setdefault(entry["account"], []).append(entry)

        self.assertIn("acct6", by_account)
        self.assertIn("acct5", by_account)

        self.assertTrue(
            any(
                entry.get("unavailable") is True
                and "401" in str(entry.get("reason", ""))
                for entry in by_account["acct6"]
            )
        )
        self.assertTrue(
            any(
                entry.get("operator_disabled") is True
                for entry in by_account["acct5"]
            )
        )
        self.assertNotIn("created", by_account)
        self.assertNotIn("failures", by_account)

    def test_report_does_not_modify_database_file(self):
        before_bytes = self.db_path.read_bytes()
        before_stat = self.db_path.stat()

        result = self.run_report(as_json=True)
        self.assertEqual(result.returncode, 0, result.stderr)

        after_bytes = self.db_path.read_bytes()
        after_stat = self.db_path.stat()

        self.assertEqual(after_bytes, before_bytes)
        self.assertEqual(after_stat.st_mtime_ns, before_stat.st_mtime_ns)
        self.assertEqual(after_stat.st_size, before_stat.st_size)

    def test_database_can_be_opened_read_only_after_report(self):
        result = self.run_report(as_json=True)
        self.assertEqual(result.returncode, 0, result.stderr)

        uri = self.db_path.resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        try:
            conn.execute("PRAGMA query_only=ON")
            query_only = conn.execute("PRAGMA query_only").fetchone()[0]
            self.assertEqual(query_only, 1)

            with self.assertRaises(sqlite3.OperationalError):
                conn.execute(
                    """
                    INSERT INTO chatgpt_jobs (
                        job_id, tenant_id, principal_id, operation,
                        idempotency_key, status, created_at
                    ) VALUES (
                        'must-not-write', 't', 'p', 'session.send',
                        'must-not-write', 'failed', '2026-11-30T06:00:00Z'
                    )
                    """
                )
        finally:
            conn.close()


class TestRunOperationPreSubmitRetries(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        module = load_module(
            "chatgpt_direct_client_run_operation_retry_tests",
            DIRECT_CLIENT_PATH,
        )
        cls.client_class = module.ChatGPTDirectClient
        cls.error_class = module.SessionOpsError

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        os.chmod(self.root, 0o700)
        self.db_path = self.root / "mcp.sqlite3"
        self.accounts_dir = self.root / "accounts"
        self.accounts_dir.mkdir(mode=0o700)
        self.runtime_dir = self.root / "runtime"
        self.runtime_dir.mkdir(mode=0o700)

        for account in ("acct1", "acct2"):
            account_dir = self.accounts_dir / account
            account_dir.mkdir(mode=0o700)
            (account_dir / "cookies.json").write_text(
                json.dumps([
                    {
                        "name": "session",
                        "value": "test-cookie",
                        "domain": ".chatgpt.com",
                    }
                ]),
                encoding="utf-8",
            )
            (account_dir / "access_token.txt").write_text(
                "test-token",
                encoding="utf-8",
            )

        self.sleeps = []
        self.client = self.client_class(
            self.db_path,
            repository_root=ROOT,
            accounts_dir=self.accounts_dir,
            runtime_dir=self.runtime_dir,
            pre_submit_transient_retries=2,
            pre_submit_retry_base_delay=0.05,
            pre_submit_retry_max_delay=0.2,
            sleep_fn=self.sleeps.append,
            jitter_fn=lambda low, high: high,
        )
        self.addCleanup(self.client.stop)
        self.prompt_path = self.root / "prompt.txt"
        self.prompt_path.write_text("test prompt", encoding="utf-8")

    def _insert_running_job(
        self,
        operation,
        requested_account,
        conversation_id=None,
        attempt_id=None,
    ):
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                """
                INSERT INTO chatgpt_jobs (
                    job_id, tenant_id, principal_id, operation,
                    idempotency_key, status, conversation_id,
                    requested_account, resolved_account, prompt_path,
                    created_at, active_attempt_id
                ) VALUES (?, 'tenant-a', 'principal-a', ?, ?, 'running',
                          ?, ?, ?, ?, ?, ?)
                """,
                (
                    "job-" + operation,
                    operation,
                    "idem-" + operation,
                    conversation_id,
                    requested_account,
                    None if requested_account == "auto" else requested_account,
                    str(self.prompt_path),
                    "2026-11-30T06:00:00+00:00",
                    attempt_id,
                ),
            )
            if operation == "session.send":
                conn.execute(
                    "INSERT INTO chatgpt_session_send_attempts(job_id,attempt_id,idempotency_key,state,created_at,updated_at) VALUES(?,?,?,'PREPARED',?,?)",
                    ("job-" + operation, "ssa-test-" + operation, "idem-" + operation,
                     "2026-11-30T06:00:00+00:00", "2026-11-30T06:00:00+00:00"),
                )
            if attempt_id is not None:
                conn.execute(
                    """
                    INSERT INTO chatgpt_session_create_attempts (
                        attempt_id, job_id, created_at
                    ) VALUES (?, ?, ?)
                    """,
                    (
                        attempt_id,
                        "job-" + operation,
                        "2026-11-30T06:00:00+00:00",
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO chatgpt_session_create_receipts (
                        attempt_id, job_id, tenant_id, principal_id,
                        requested_account, account, state, user_message_id,
                        submitted_at, http_status, conversation_id,
                        archive_path, archive_sha256, archive_size, created_at
                    ) VALUES (?, ?, 'tenant-a', 'principal-a', 'auto',
                              NULL, 'PREPARED', NULL, NULL, NULL, NULL,
                              NULL, NULL, NULL, ?)
                    """,
                    (
                        attempt_id,
                        "job-" + operation,
                        "2026-11-30T06:00:00+00:00",
                    ),
                )
            if operation == "session.send":
                conn.execute(
                    """
                    INSERT INTO chatgpt_session_owners (
                        conversation_id, tenant_id, principal_id, account,
                        created_at
                    ) VALUES (?, 'tenant-a', 'principal-a', ?, ?)
                    """,
                    (
                        conversation_id,
                        requested_account,
                        "2026-11-30T06:00:00+00:00",
                    ),
                )
            conn.commit()
        finally:
            conn.close()

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            return conn.execute(
                "SELECT * FROM chatgpt_jobs WHERE job_id=?",
                ("job-" + operation,),
            ).fetchone()
        finally:
            conn.close()

    def _set_receipt_state(self, state):
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                """
                UPDATE chatgpt_session_create_receipts
                SET state=?
                WHERE attempt_id='attempt-create'
                """,
                (state,),
            )
            conn.commit()
        finally:
            conn.close()

    def _set_submitted_at(self):
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                """
                UPDATE chatgpt_jobs
                SET submitted_at='2026-11-30T06:01:00+00:00'
                WHERE job_id='job-session.send'
                """
            )
            conn.commit()
        finally:
            conn.close()

    def test_create_auto_rotates_pool_and_retries_pre_submit_failure(self):
        row = self._insert_running_job(
            "session.create",
            "auto",
            attempt_id="attempt-create",
        )
        calls = []

        def create_chat_rotating(
            prompt_path,
            result_out=None,
            work_item_context=None,
            account=None,
            primary_pool=None,
        ):
            calls.append(tuple(primary_pool))
            if len(calls) == 1:
                result_out.update({
                    "terminal_cause": "REQUIREMENTS_UNAVAILABLE",
                    "attempts": [{
                        "account": primary_pool[0],
                        "status": 503,
                        "stage": "requirements",
                        "submitted": False,
                    }],
                    "outcomes": {
                        primary_pool[0]: "PRE_SUBMIT_DEPENDENCY_UNAVAILABLE"
                    },
                })
                return 4
            result_out.update({
                "terminal_cause": "SUCCESS",
                "conversation_id": "00000000-0000-4000-8000-000000000001",
                "account": primary_pool[0],
                "outcomes": {primary_pool[0]: 200},
                "attempts": [{
                    "account": primary_pool[0],
                    "status": 200,
                    "conv_id": "00000000-0000-4000-8000-000000000001",
                }],
            })
            return 0

        with mock.patch.object(
            self.client._cli,
            "create_chat_rotating",
            new=create_chat_rotating,
        ), mock.patch.object(
            self.client,
            "_reconcile_session_create",
            return_value={
                "conversation_id": "00000000-0000-4000-8000-000000000001",
                "account": "acct2",
            },
        ):
            self.client._run_operation(row)

        self.assertEqual(
            calls,
            [("acct1", "acct2"), ("acct2", "acct1")],
        )
        self.assertEqual(len(self.sleeps), 1)

    def test_create_does_not_retry_after_receipt_post_started(self):
        row = self._insert_running_job(
            "session.create",
            "auto",
            attempt_id="attempt-create",
        )
        calls = []

        def create_chat_rotating(
            prompt_path,
            result_out=None,
            work_item_context=None,
            account=None,
            primary_pool=None,
        ):
            calls.append(tuple(primary_pool))
            self._set_receipt_state("POST_STARTED")
            result_out.update({
                "terminal_cause": "REQUIREMENTS_UNAVAILABLE",
                "attempts": [{
                    "account": primary_pool[0],
                    "status": 503,
                    "stage": "requirements",
                    "submitted": False,
                }],
                "outcomes": {
                    primary_pool[0]: "PRE_SUBMIT_DEPENDENCY_UNAVAILABLE"
                },
            })
            return 4

        with mock.patch.object(
            self.client._cli,
            "create_chat_rotating",
            new=create_chat_rotating,
        ):
            with self.assertRaises(self.error_class) as cm:
                self.client._run_operation(row)

        self.assertEqual(cm.exception.code, "DEPENDENCY_UNAVAILABLE")
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.sleeps, [])

    def _send_api(self):
        api = mock.Mock()
        api.last_send_stage = None
        api.last_send_certainty = None
        api.last_failure_status = None
        api._last_reply_text = ""
        return api

    def test_send_retries_pre_submit_requirements_failure_on_pinned_account(self):
        row = self._insert_running_job(
            "session.send",
            "acct1",
            conversation_id="conversation-send",
        )
        api = self._send_api()
        calls = []

        def send_prompt(api_arg, conversation_id, prompt_path):
            calls.append((conversation_id, prompt_path))
            if len(calls) == 1:
                api_arg.last_send_stage = "requirements"
                api_arg.last_send_certainty = "NOT_SUBMITTED"
                api_arg.last_failure_status = 0
                return (0, None, None)
            api_arg._last_reply_text = "ok"
            return (
                200,
                "/tmp/receipt",
                mock.Mock(send_truncated=False, reply_complete=True),
            )

        with mock.patch.object(
            self.client._cli,
            "ChatGPTAPI",
            side_effect=lambda **kwargs: self._send_api(),
        ), mock.patch.object(
            self.client._cli,
            "send_prompt",
            side_effect=send_prompt,
        ):
            self.client._run_operation(row)

        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][0], "conversation-send")
        self.assertEqual(calls[1][0], "conversation-send")
        self.assertEqual(len(self.sleeps), 1)

    def test_session_send_known_not_submitted_retry_rearms_attempt(self):
        row = self._insert_running_job(
            "session.send", "acct1", conversation_id="conversation-send"
        )
        calls = []
        transitions = []
        original_checkpoint = self.client._set_session_send_attempt_state

        def checkpoint(job_id, state):
            transitions.append(state)
            return original_checkpoint(job_id, state)

        def send_prompt(api_arg, conversation_id, prompt_path):
            calls.append(conversation_id)
            if len(calls) == 1:
                api_arg.last_send_stage = "requirements"
                api_arg.last_send_certainty = "NOT_SUBMITTED"
                api_arg.last_failure_status = 0
                return (0, None, None)
            api_arg._last_reply_text = "confirmed reply"
            api_arg.last_send_stage = "complete"
            api_arg.last_send_certainty = "SUBMITTED"
            return (200, "/tmp/receipt", mock.Mock(send_truncated=False, reply_complete=True))

        with mock.patch.object(self.client, "_set_session_send_attempt_state", side_effect=checkpoint), \
             mock.patch.object(self.client._cli, "ChatGPTAPI", side_effect=lambda **kwargs: self._send_api()), \
             mock.patch.object(self.client._cli, "send_prompt", side_effect=send_prompt):
            result = self.client._run_operation(row)

        self.assertEqual(result["reply_state"], "captured")
        self.assertEqual(calls, ["conversation-send", "conversation-send"])
        self.assertEqual(
            transitions,
            ["DISPATCH_ARMED", "NOT_SUBMITTED", "PREPARED", "DISPATCH_ARMED"],
        )
        with self.client._connect() as conn:
            state = conn.execute(
                "SELECT state FROM chatgpt_session_send_attempts WHERE job_id=?",
                (row["job_id"],),
            ).fetchone()["state"]
        self.assertEqual(state, "DISPATCH_ARMED")

    def test_session_send_second_dispatch_uncertain_is_not_replayed(self):
        row = self._insert_running_job(
            "session.send", "acct1", conversation_id="conversation-send"
        )
        calls = []

        def send_prompt(api_arg, conversation_id, prompt_path):
            calls.append(conversation_id)
            if len(calls) == 1:
                api_arg.last_send_stage = "requirements"
                api_arg.last_send_certainty = "NOT_SUBMITTED"
                api_arg.last_failure_status = 0
                return (0, None, None)
            api_arg.last_send_stage = "post"
            api_arg.last_send_certainty = "OUTCOME_UNKNOWN"
            api_arg.last_failure_status = 500
            return (500, None, None)

        with mock.patch.object(
            self.client._cli, "ChatGPTAPI", side_effect=lambda **kwargs: self._send_api()
        ), mock.patch.object(self.client._cli, "send_prompt", side_effect=send_prompt):
            with self.assertRaises(self.error_class) as raised:
                self.client._run_operation(row)

        self.assertEqual(raised.exception.code, "OUTCOME_UNKNOWN")
        self.assertEqual(len(calls), 2)
        with self.client._connect() as conn:
            attempt = conn.execute(
                "SELECT state FROM chatgpt_session_send_attempts WHERE job_id=?",
                (row["job_id"],),
            ).fetchone()
            job = conn.execute(
                "SELECT status,outcome_unknown FROM chatgpt_jobs WHERE job_id=?",
                (row["job_id"],),
            ).fetchone()
        self.assertEqual(attempt["state"], "DISPATCH_ARMED")
        self.assertEqual(job["status"], "running")
        self.assertEqual(job["outcome_unknown"], 0)

    def test_send_does_not_retry_after_submitted_at_is_set(self):
        row = self._insert_running_job(
            "session.send",
            "acct1",
            conversation_id="conversation-send",
        )
        api = self._send_api()
        calls = []

        def send_prompt(api_arg, conversation_id, prompt_path):
            calls.append(conversation_id)
            self._set_submitted_at()
            api_arg.last_send_stage = "requirements"
            api_arg.last_send_certainty = "NOT_SUBMITTED"
            api_arg.last_failure_status = 0
            return (0, None, None)

        with mock.patch.object(
            self.client._cli,
            "ChatGPTAPI",
            return_value=api,
        ), mock.patch.object(
            self.client._cli,
            "send_prompt",
            side_effect=send_prompt,
        ):
            with self.assertRaises(self.error_class) as cm:
                self.client._run_operation(row)

        self.assertEqual(cm.exception.code, "DEPENDENCY_UNAVAILABLE")
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.sleeps, [])

    def test_send_does_not_retry_pre_submit_401(self):
        row = self._insert_running_job(
            "session.send",
            "acct1",
            conversation_id="conversation-send",
        )
        api = self._send_api()
        calls = []

        def send_prompt(api_arg, conversation_id, prompt_path):
            calls.append(conversation_id)
            api_arg.last_send_stage = "requirements"
            api_arg.last_send_certainty = "NOT_SUBMITTED"
            api_arg.last_failure_status = 401
            return (401, None, None)

        with mock.patch.object(
            self.client._cli,
            "ChatGPTAPI",
            return_value=api,
        ), mock.patch.object(
            self.client._cli,
            "send_prompt",
            side_effect=send_prompt,
        ):
            with self.assertRaises(self.error_class) as cm:
                self.client._run_operation(row)

        self.assertEqual(cm.exception.code, "UNAUTHENTICATED")
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.sleeps, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)



class TestReadOnlyVaultRuntimeSeparation(unittest.TestCase):
    def test_chatgpt_api_separates_readonly_credentials_from_runtime(self):
        import importlib.util
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            script = Path(__file__).resolve().parents[1] / "scripts" / "chatgpt_send.py"
            spec = importlib.util.spec_from_file_location("chatgpt_send_readonly_regression", script)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)

            auth_base = tmp_path / "readonly-auth"
            runtime_base = tmp_path / "writable-runtime"
            account_dir = auth_base / "accounts" / "acct1"
            account_dir.mkdir(parents=True)
            runtime_base.mkdir()
            (account_dir / "cookies.json").write_text(json.dumps([]), encoding="utf-8")
            (account_dir / "access_token.txt").write_text("test-token", encoding="utf-8")

            auth_base.chmod(0o500)
            try:
                with mock.patch.object(module, "AUTH_BASE", str(auth_base)), \
                     mock.patch.object(module, "BASE", str(runtime_base)), \
                     mock.patch.object(module, "resolve_proxy_info", return_value={"url": "http://127.0.0.1:17891", "source": "test"}), \
                     mock.patch.object(module, "require_proxy", return_value="http://127.0.0.1:17891"):
                    api = module.ChatGPTAPI(account="acct1")
                self.assertEqual(api.cookies, [])
                self.assertEqual(api.token, "test-token")
                expected_runtime = runtime_base / "accounts" / "acct1"
                self.assertEqual(Path(api.base_dir), expected_runtime)
                for directory in ("replies", "conv-api", "timeouts"):
                    path = Path(api.base_dir) / directory
                    path.mkdir(parents=True, exist_ok=True)
                    self.assertTrue(path.is_dir())
                self.assertTrue((account_dir / "cookies.json").is_file())
                self.assertTrue((account_dir / "access_token.txt").is_file())
            finally:
                auth_base.chmod(0o700)
