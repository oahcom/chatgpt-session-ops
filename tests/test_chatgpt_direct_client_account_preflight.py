import sqlite3
import tempfile
import threading
import unittest
import os
from pathlib import Path
from unittest.mock import patch

from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient, SessionOpsError


class _Executor:
    def __init__(self):
        self.submitted = []

    def submit(self, function, *args):
        self.submitted.append((function, args))


class ChatGPTDirectClientAccountPreflightTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.accounts = root / "accounts"
        self.runtime = root / "runtime"
        self.prompts = self.runtime / "prompts"
        self.accounts.mkdir()
        self.prompts.mkdir(parents=True)
        self.runtime.chmod(0o700)
        for account in ("acct1", "acct5"):
            folder = self.accounts / account
            folder.mkdir()
            (folder / "cookies.json").write_text(
                '[{"name":"session","value":"test-cookie","domain":".chatgpt.com"}]'
            )
            (folder / "access_token.txt").write_text("token")

        self.db = root / "state.sqlite3"
        with sqlite3.connect(self.db) as conn:
            conn.executescript("""
                CREATE TABLE chatgpt_account_health (
                    account TEXT PRIMARY KEY, state TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL
                );
                CREATE TABLE chatgpt_jobs (
                    job_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL,
                    principal_id TEXT NOT NULL, operation TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL, status TEXT NOT NULL,
                    conversation_id TEXT, requested_account TEXT,
                    resolved_account TEXT, prompt_path TEXT, created_at TEXT NOT NULL,
                    started_at TEXT, completed_at TEXT, result_json TEXT,
                    error_json TEXT, outcome_unknown INTEGER NOT NULL DEFAULT 0,
                    payload_hash TEXT,
                    UNIQUE(tenant_id, principal_id, operation, idempotency_key)
                );
                INSERT INTO chatgpt_account_health VALUES
                    ('acct5', 'operator_disabled', 'operator disabled; do not reauthenticate', 'now');
            """)
        self.client = ChatGPTDirectClient.__new__(ChatGPTDirectClient)
        self.client.database_path = self.db
        self.client.accounts_dir = self.accounts
        self.client.runtime_dir = self.runtime
        self.client.repository_root = Path(__file__).resolve().parents[1]
        self.client.prompt_dir = self.prompts
        self.client._db_lock = threading.RLock()
        # Run additive schema migrations on the intentionally minimal legacy DB.
        self.client._initialize_database(None)
        # __new__ bypasses the production constructor; mirror its in-memory
        # emergency quarantine state for account-preflight unit tests.
        self.client._emergency_unavailable_accounts = set()
        self.client._executor = _Executor()
        self.client.max_queue_size = 1
        self.client._cli = self.client._load_cli()
        self.client._sync_runtime_accounts()

    def tearDown(self):
        self.tmp.cleanup()

    def _runtime_fixture(self, root):
        accounts = root / "vault" / "accounts"
        source = accounts / "acct1"
        source.mkdir(parents=True)
        (source / "cookies.json").write_text("[]", encoding="utf-8")
        (source / "access_token.txt").write_text("token", encoding="utf-8")
        runtime = root / "runtime"
        runtime.mkdir(mode=0o700)
        client = ChatGPTDirectClient.__new__(ChatGPTDirectClient)
        client.accounts_dir = accounts
        client.runtime_dir = runtime
        client.prompt_dir = runtime / "prompts"
        client.database_path = root / "state.sqlite3"
        return client

    def test_runtime_subdirectories_reject_external_symlinks_without_touching_targets(self):
        for directory in ("logs", "replies", "conv-api", "timeouts"):
            with self.subTest(directory=directory):
                root = Path(tempfile.mkdtemp(dir=self.tmp.name))
                client = self._runtime_fixture(root)
                target = root / "outside"
                target.mkdir()
                marker = target / "marker"
                marker.write_bytes(b"external-data-must-remain-unchanged")
                if directory == "logs":
                    link = client.runtime_dir / directory
                else:
                    account_runtime = client.runtime_dir / "accounts" / "acct1"
                    account_runtime.mkdir(parents=True, mode=0o700)
                    link = account_runtime / directory
                link.symlink_to(target, target_is_directory=True)

                with self.assertRaises(SessionOpsError) as caught:
                    client._prepare_runtime()

                self.assertEqual(caught.exception.code, "DEPENDENCY_UNAVAILABLE")
                self.assertTrue(link.is_symlink())
                self.assertEqual(marker.read_bytes(), b"external-data-must-remain-unchanged")
                self.assertEqual(sorted(p.name for p in target.iterdir()), ["marker"])

    def test_runtime_subdirectories_create_and_reuse_private_directories(self):
        root = Path(tempfile.mkdtemp(dir=self.tmp.name))
        client = self._runtime_fixture(root)
        client._prepare_runtime()
        paths = [
            client.runtime_dir / "logs",
            client.runtime_dir / "accounts" / "acct1" / "replies",
            client.runtime_dir / "accounts" / "acct1" / "conv-api",
            client.runtime_dir / "accounts" / "acct1" / "timeouts",
        ]
        for path in paths:
            self.assertTrue(path.is_dir())
            self.assertEqual(path.stat().st_mode & 0o777, 0o700)
        client._prepare_runtime()
        for path in paths:
            self.assertEqual(path.stat().st_mode & 0o777, 0o700)

    def test_runtime_directory_security_primitives_missing_fails_before_creation(self):
        root = Path(self.tmp.name)
        client = ChatGPTDirectClient.__new__(ChatGPTDirectClient)
        client.accounts_dir = self.accounts
        client.runtime_dir = root / "unsupported-runtime"
        client.prompt_dir = client.runtime_dir / "prompts"
        with patch("src.session_ops.chatgpt_direct_client.os.O_NOFOLLOW", None):
            with self.assertRaisesRegex(SessionOpsError, "require O_DIRECTORY, O_NOFOLLOW"):
                client._prepare_runtime()
        self.assertFalse(client.runtime_dir.exists())

    def test_disabled_pinned_account_is_rejected_before_job_or_prompt_creation(self):
        with self.assertRaises(SessionOpsError) as caught:
            self.client.enqueue(
                principal_id="principal", tenant_id="tenant",
                operation="session.create", arguments={"account": "acct5"},
                idempotency_key="key-disabled",
            )
        self.assertEqual(caught.exception.code, "RESOURCE_EXHAUSTED")
        self.assertIn("operator_disabled", str(caught.exception))
        self.assertIn("do not reauthenticate", str(caught.exception))
        with sqlite3.connect(self.db) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM chatgpt_jobs").fetchone()[0], 0)
        self.assertEqual(list(self.prompts.iterdir()), [])
        self.assertEqual(self.client._executor.submitted, [])

    def test_auto_uses_healthy_pool_and_queues(self):
        result = self.client.enqueue(
            principal_id="principal", tenant_id="tenant",
            operation="session.create", arguments={"account": "auto"},
            idempotency_key="key-auto",
        )
        self.assertEqual(result["status"], "queued")
        self.assertEqual(len(self.client._executor.submitted), 1)

    def test_auto_rejects_when_no_active_accounts_before_enqueue(self):
        with sqlite3.connect(self.db) as conn:
            conn.execute("INSERT INTO chatgpt_account_health VALUES ('acct1','auth_unavailable','401','now')")
        with self.assertRaises(SessionOpsError) as caught:
            self.client.enqueue(
                principal_id="principal", tenant_id="tenant",
                operation="session.create", arguments={"account": "auto"},
                idempotency_key="key-none",
            )
        self.assertEqual(caught.exception.code, "RESOURCE_EXHAUSTED")
        with sqlite3.connect(self.db) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM chatgpt_jobs").fetchone()[0], 0)
        self.assertEqual(list(self.prompts.iterdir()), [])

    def test_database_initialization_seeds_disabled_accounts_without_legacy_gateway(self):
        client = ChatGPTDirectClient.__new__(ChatGPTDirectClient)
        client.database_path = Path(self.tmp.name) / "fresh.sqlite3"
        client._db_lock = threading.RLock()
        client._initialize_database(None)
        with sqlite3.connect(client.database_path) as conn:
            health = {row[0]: row[1] for row in conn.execute(
                "SELECT account,state FROM chatgpt_account_health"
            )}
        self.assertEqual(health["acct4"], "auth_unavailable")
        self.assertEqual(health["acct5"], "operator_disabled")

    def test_queue_capacity_rejects_burst_without_persisting_extra_job(self):
        first = self.client.enqueue(
            principal_id="principal", tenant_id="tenant",
            operation="session.create", arguments={"account": "auto"},
            idempotency_key="key-first",
        )
        self.assertEqual(first["status"], "queued")
        with self.assertRaises(SessionOpsError) as caught:
            self.client.enqueue(
                principal_id="principal", tenant_id="tenant",
                operation="session.create", arguments={"account": "auto"},
                idempotency_key="key-overflow",
            )
        self.assertEqual(caught.exception.code, "RESOURCE_EXHAUSTED")
        self.assertIn("queue is full (1/1)", str(caught.exception))
        with sqlite3.connect(self.db) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM chatgpt_jobs").fetchone()[0], 1)
        self.assertEqual(len(self.client._executor.submitted), 1)
        self.assertEqual(len(list(self.prompts.iterdir())), 1)

    def test_restart_preserves_queued_and_marks_running_outcome_unknown(self):
        with sqlite3.connect(self.db) as conn:
            conn.execute("""INSERT INTO chatgpt_jobs
                (job_id,tenant_id,principal_id,operation,idempotency_key,status,created_at)
                VALUES ('queued-1','tenant','principal','session.create','q1','queued','2026-01-01')""")
            conn.execute("""INSERT INTO chatgpt_jobs
                (job_id,tenant_id,principal_id,operation,idempotency_key,status,created_at)
                VALUES ('running-1','tenant','principal','session.send','r1','running','2026-01-02')""")
        client = ChatGPTDirectClient.__new__(ChatGPTDirectClient)
        client.database_path = self.db
        client._db_lock = threading.RLock()
        client._initialize_database(None)
        with sqlite3.connect(self.db) as conn:
            states = dict(conn.execute("SELECT job_id,status FROM chatgpt_jobs"))
            unknown = conn.execute("SELECT outcome_unknown FROM chatgpt_jobs WHERE job_id='running-1'").fetchone()[0]
        self.assertEqual(states["queued-1"], "queued")
        self.assertEqual(states["running-1"], "failed")
        self.assertEqual(unknown, 1)
        client._executor = _Executor()
        client._recover_queued_jobs()
        self.assertEqual(client._executor.submitted, [(client._execute_job, ("queued-1",))])

    def test_execution_rechecks_pinned_account_health(self):
        with self.assertRaises(SessionOpsError) as caught:
            self.client._validate_create_account("acct5")
        self.assertEqual(caught.exception.code, "RESOURCE_EXHAUSTED")
        self.assertIn("operator_disabled", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
