"""Tests for repository routing, two-layer Turn-1 baseline injection, and payload_hash compatibility."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from scripts import baseline_prefix
from src.session_ops.authority import Principal
from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient, SessionOpsError
from src.session_ops.mcp_auth import AuthContext
from src.session_ops.mcp_server import MCPToolService, TOOL_SCHEMAS
from src.session_ops.scopes import CHATGPT_SESSION_WRITE_SCOPE


TENANT = "tenant-repo-test"
OWNER = "principal-repo-owner"
WORK_ITEM_LINKED = "wi_11111111-1111-4111-8111-111111111111"
WORK_ITEM_UNLINKED = "wi_22222222-2222-4222-8222-222222222222"


class SessionCreateRepositoryRoutingTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.db_path = self.tmp_path / "shared.sqlite3"
        self._init_authority_db()

    def tearDown(self):
        self._tmp.cleanup()

    def _init_authority_db(self):
        conn = sqlite3.connect(str(self.db_path))
        conn.executescript(
            """
            CREATE TABLE work_items (
                work_item_id TEXT PRIMARY KEY NOT NULL,
                status TEXT NOT NULL,
                github_repository_full_name TEXT
            );
            CREATE TABLE work_item_owners (
                work_item_id TEXT PRIMARY KEY NOT NULL,
                tenant_id TEXT NOT NULL,
                owner_principal_id TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE work_item_grants (
                work_item_id TEXT NOT NULL,
                principal_id TEXT NOT NULL,
                scope TEXT NOT NULL,
                granted_at TEXT NOT NULL,
                PRIMARY KEY (work_item_id, principal_id, scope)
            );
            CREATE TABLE session_links (
                link_id TEXT PRIMARY KEY NOT NULL,
                session_id TEXT NOT NULL,
                work_item_id TEXT NOT NULL,
                linked_at TEXT NOT NULL,
                unlinked_at TEXT
            );
            """
        )
        conn.execute(
            "INSERT INTO work_items VALUES (?, 'active', ?)",
            (WORK_ITEM_LINKED, "oahcom/AiMemoryBrainArchitecture"),
        )
        conn.execute(
            "INSERT INTO work_item_owners VALUES (?, ?, ?, '2026-12-05T00:00:00Z')",
            (WORK_ITEM_LINKED, TENANT, OWNER),
        )
        conn.execute(
            "INSERT INTO work_items VALUES (?, 'active', NULL)",
            (WORK_ITEM_UNLINKED,),
        )
        conn.execute(
            "INSERT INTO work_item_owners VALUES (?, ?, ?, '2026-12-05T00:00:00Z')",
            (WORK_ITEM_UNLINKED, TENANT, OWNER),
        )
        conn.commit()
        conn.close()

    def _dispatch(self, args: dict):
        enqueue_calls = []

        class FakeSessionOps:
            database_path = self.db_path

            def enqueue(self, **kwargs):
                enqueue_calls.append(kwargs)
                return {
                    "job_id": "cgj_test_1",
                    "operation": kwargs["operation"],
                    "status": "queued",
                    "created_at": "2026-12-05T00:00:00Z",
                    "conversation_id": None,
                }

            def get_job(self, *a, **kw):
                return None

            def list_sessions(self, *a, **kw):
                return []

            def read_session(self, *a, **kw):
                return None

        store = SimpleNamespace(database_path=self.db_path)
        service = MCPToolService(store, session_ops=FakeSessionOps())
        auth = AuthContext(
            Principal(TENANT, OWNER),
            {CHATGPT_SESSION_WRITE_SCOPE, "session_ops.work_item.write"},
            "issuer",
            OWNER,
            "realm",
        )
        result = service.dispatch("chatgpt.session.create", args, auth)
        return result, enqueue_calls

    def test_schema_matches_work_item_create_repository_pattern(self):
        create_repo_schema = TOOL_SCHEMAS["chatgpt.session.create"]["properties"]["repository"]
        wi_repo_schema = TOOL_SCHEMAS["work_item.create"]["properties"]["repository_full_name"]
        self.assertEqual(create_repo_schema, wi_repo_schema)
        self.assertNotIn("repository", TOOL_SCHEMAS["chatgpt.session.create"].get("required", []))

    def test_schema_rejects_invalid_repository_values(self):
        for bad in ("../etc/passwd", "/oahcom/repo", "no-slash", "oahcom/repo/extra"):
            result, calls = self._dispatch(
                {
                    "repository": bad,
                    "idempotency_key": "00000000-0000-4000-8000-000000000101",
                }
            )
            self.assertEqual(calls, [])
            self.assertIn("INVALID_ARGUMENT", json.dumps(result, default=str))

    def test_priority_explicit_repository_overrides_work_item_repository(self):
        _res, calls = self._dispatch(
            {
                "work_item_id": WORK_ITEM_LINKED,
                "repository": "oahcom/chatgpt-session-ops",
                "idempotency_key": "00000000-0000-4000-8000-000000000102",
            }
        )
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["arguments"]["repository"], "oahcom/chatgpt-session-ops")

    def test_priority_work_item_repository_used_when_explicit_omitted(self):
        _res, calls = self._dispatch(
            {
                "work_item_id": WORK_ITEM_LINKED,
                "idempotency_key": "00000000-0000-4000-8000-000000000103",
            }
        )
        self.assertEqual(len(calls), 1)
        self.assertEqual(
            calls[0]["arguments"]["repository"],
            "oahcom/AiMemoryBrainArchitecture",
        )

    def test_no_repository_omits_key_for_payload_hash_compatibility(self):
        _res, calls = self._dispatch(
            {
                "work_item_id": WORK_ITEM_UNLINKED,
                "idempotency_key": "00000000-0000-4000-8000-000000000104",
            }
        )
        self.assertEqual(len(calls), 1)
        self.assertNotIn("repository", calls[0]["arguments"])


class DirectClientRepositoryBaselineTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.db_path = self.tmp_path / "direct.sqlite3"
        self.accounts_dir = self.tmp_path / "accounts"
        self.runtime_dir = self.tmp_path / "runtime"
        self.accounts_dir.mkdir()
        self.runtime_dir.mkdir()

        self.global_prompt = self.tmp_path / "global-baseline-prompt.md"
        self.global_prompt.write_text("# Global Rules\n- Unified rule", encoding="utf-8")

        self.repo_dir = self.tmp_path / "repo-baselines"
        aimba_file = self.repo_dir / "oahcom" / "AiMemoryBrainArchitecture" / "BASELINE_PROMPT.md"
        aimba_file.parent.mkdir(parents=True)
        aimba_file.write_text("# AIMBA Repo Rules", encoding="utf-8")

        somcp_file = self.repo_dir / "oahcom" / "chatgpt-session-ops" / "BASELINE_PROMPT.md"
        somcp_file.parent.mkdir(parents=True)
        somcp_file.write_text("# SO-MCP Repo Rules", encoding="utf-8")

        self.legacy_aimba = self.tmp_path / "legacy_aimba_digest.md"
        self.legacy_aimba.write_text("# LEGACY AIMBA DIGEST", encoding="utf-8")

        self.client = ChatGPTDirectClient(
            self.db_path,
            repository_root=Path(__file__).resolve().parents[1],
            accounts_dir=self.accounts_dir,
            runtime_dir=self.runtime_dir,
        )
        self.client._validate_create_account = lambda acct: None

    def tearDown(self):
        if getattr(self.client, "_executor", None) is not None:
            self.client._executor.shutdown(wait=False)
        self._tmp.cleanup()

    def _enqueue_create(self, arguments: dict, idem_key: str):
        created_paths = []
        conn = self.client._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            res = self.client._enqueue_locked(
                conn,
                principal_id=OWNER,
                tenant_id=TENANT,
                operation="session.create",
                arguments=arguments,
                idempotency_key=idem_key,
                created_prompt_paths=created_paths,
                existing_checked=True,
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM chatgpt_jobs WHERE job_id=?",
                (res["job_id"],),
            ).fetchone()
            return res, row
        finally:
            conn.close()

    def test_payload_hash_backward_compatible_when_repository_omitted_or_none(self):
        expected_legacy_hash = hashlib.sha256(
            json.dumps(
                {
                    "operation": "session.create",
                    "arguments": {"account": "auto", "prompt": "ping"},
                },
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()

        with mock.patch.dict(
            os.environ,
            {
                baseline_prefix.ENV_GLOBAL_PROMPT_PATH: str(self.global_prompt),
                baseline_prefix.ENV_REPO_BASELINES_DIR: str(self.repo_dir),
                baseline_prefix.ENV_DIGEST_PATH: str(self.legacy_aimba),
            },
            clear=False,
        ):
            res1, row1 = self._enqueue_create({"account": "auto"}, "idem-compat-1")
            self.assertEqual(row1["payload_hash"], expected_legacy_hash)

            # Passing repository=None with same idempotency_key must match the exact same hash.
            res2, _row2 = self._enqueue_create(
                {"account": "auto", "repository": None},
                "idem-compat-1",
            )
            self.assertEqual(res2["job_id"], res1["job_id"])

            # Prompt must contain ONLY global layer, never legacy AIMBA digest.
            prompt_text = Path(row1["prompt_path"]).read_text(encoding="utf-8")
            self.assertIn("# Global Rules", prompt_text)
            self.assertNotIn("# AIMBA Repo Rules", prompt_text)
            self.assertNotIn("# LEGACY AIMBA DIGEST", prompt_text)

            # Different repository with same idempotency_key must raise CONFLICT.
            with self.assertRaises(SessionOpsError) as ctx:
                self._enqueue_create(
                    {"account": "auto", "repository": "oahcom/chatgpt-session-ops"},
                    "idem-compat-1",
                )
            self.assertEqual(ctx.exception.code, "CONFLICT")

    def test_enqueue_and_retry_not_submitted_embed_matching_repo_baseline(self):
        with mock.patch.dict(
            os.environ,
            {
                baseline_prefix.ENV_GLOBAL_PROMPT_PATH: str(self.global_prompt),
                baseline_prefix.ENV_REPO_BASELINES_DIR: str(self.repo_dir),
                baseline_prefix.ENV_DIGEST_PATH: str(self.legacy_aimba),
            },
            clear=False,
        ):
            res, row = self._enqueue_create(
                {"account": "auto", "prompt": "ping", "repository": "oahcom/chatgpt-session-ops"},
                "idem-repo-somcp",
            )
            first_prompt = Path(row["prompt_path"]).read_text(encoding="utf-8")
            self.assertIn("# Global Rules", first_prompt)
            self.assertIn("# SO-MCP Repo Rules", first_prompt)
            self.assertNotIn("# AIMBA Repo Rules", first_prompt)

            # Simulate retryable NOT_SUBMITTED failure and re-enqueue with same idempotency_key.
            conn = self.client._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "UPDATE chatgpt_session_create_receipts SET state='NOT_SUBMITTED' WHERE job_id=?",
                    (res["job_id"],),
                )
                conn.execute(
                    "UPDATE chatgpt_jobs SET status='failed', outcome_unknown=0, error_json=? WHERE job_id=?",
                    (json.dumps({"retryable": True, "message": "transient"}), res["job_id"]),
                )
                conn.commit()
            finally:
                conn.close()

            retry_res, retry_row = self._enqueue_create(
                {"account": "auto", "prompt": "ping", "repository": "oahcom/chatgpt-session-ops"},
                "idem-repo-somcp",
            )
            self.assertEqual(retry_res["job_id"], res["job_id"])
            self.assertEqual(retry_row["status"], "queued")
            retry_prompt = Path(retry_row["prompt_path"]).read_text(encoding="utf-8")
            self.assertIn("# Global Rules", retry_prompt)
            self.assertIn("# SO-MCP Repo Rules", retry_prompt)
            self.assertNotIn("# AIMBA Repo Rules", retry_prompt)

    def test_session_send_does_not_inject_baseline(self):
        conn = self.client._connect()
        try:
            conn.execute(
                "INSERT INTO chatgpt_session_owners(conversation_id,tenant_id,principal_id,account,created_at) "
                "VALUES(?,?,?,?,?)",
                ("conv-1", TENANT, OWNER, "acct1", "2026-12-05T00:00:00Z"),
            )
            conn.commit()
        finally:
            conn.close()

        self.client._active_accounts = lambda: {"acct1"}
        with mock.patch.dict(
            os.environ,
            {
                baseline_prefix.ENV_GLOBAL_PROMPT_PATH: str(self.global_prompt),
                baseline_prefix.ENV_REPO_BASELINES_DIR: str(self.repo_dir),
            },
            clear=False,
        ):
            created_paths = []
            conn = self.client._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                res = self.client._enqueue_locked(
                    conn,
                    principal_id=OWNER,
                    tenant_id=TENANT,
                    operation="session.send",
                    arguments={"account": "acct1", "conversation_id": "conv-1", "prompt": "follow-up turn"},
                    idempotency_key="idem-send-1",
                    created_prompt_paths=created_paths,
                    existing_checked=True,
                )
                conn.commit()
                row = conn.execute(
                    "SELECT prompt_path FROM chatgpt_jobs WHERE job_id=?",
                    (res["job_id"],),
                ).fetchone()
            finally:
                conn.close()

            send_prompt = Path(row["prompt_path"]).read_text(encoding="utf-8")
            self.assertEqual(send_prompt, "follow-up turn")


if __name__ == "__main__":
    unittest.main()
