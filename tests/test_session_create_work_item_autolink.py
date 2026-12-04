"""Tests for atomic WorkItem auto-linking during session.create finalization."""

import json
import re
import sqlite3
import unittest
from types import SimpleNamespace

from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient
from src.session_ops.authority import Principal
from src.session_ops.mcp_auth import AuthContext
from src.session_ops.mcp_server import MCPToolService
from src.session_ops.scopes import CHATGPT_SESSION_WRITE_SCOPE


TENANT = "tenant-a"
OWNER = "principal-owner"
GRANTEE = "principal-grantee"
WORK_ITEM_ID = "wi_12345678-1234-4234-8234-123456789abc"
SESSION_ID = "12345678-1234-4234-8234-123456789abc"
LINK_ID = "sl_12345678-1234-4234-8234-123456789abc"


class SessionCreateAutoLinkTests(unittest.TestCase):
    def setUp(self):
        self.client = object.__new__(ChatGPTDirectClient)
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self._create_schema()
        self._create_work_item()
        self.job = {
            "tenant_id": TENANT,
            "principal_id": OWNER,
            "arguments_json": json.dumps(
                {"account": "acct1", "prompt": "ping",
                 "work_item_id": WORK_ITEM_ID}
            ),
        }

    def tearDown(self):
        self.conn.close()

    def _create_schema(self):
        self.conn.executescript(
            """
            CREATE TABLE work_items (
                work_item_id TEXT PRIMARY KEY,
                status TEXT NOT NULL
            );
            CREATE TABLE work_item_owners (
                work_item_id TEXT PRIMARY KEY,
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
                link_id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                work_item_id TEXT NOT NULL,
                linked_at TEXT NOT NULL,
                unlinked_at TEXT
            );
            CREATE TABLE session_retirements (
                session_id TEXT PRIMARY KEY
            );
            CREATE TABLE authority_landing_events (
                event_id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL
            );
            CREATE TABLE chatgpt_session_owners (
                conversation_id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL,
                principal_id TEXT NOT NULL,
                account TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE chatgpt_jobs (
                job_id TEXT PRIMARY KEY,
                status TEXT NOT NULL
            );
            """
        )

    def _create_work_item(self, *, status="active"):
        self.conn.execute(
            "INSERT INTO work_items VALUES (?, ?)",
            (WORK_ITEM_ID, status),
        )
        self.conn.execute(
            "INSERT INTO work_item_owners VALUES (?, ?, ?, ?)",
            (WORK_ITEM_ID, TENANT, OWNER, "2026-12-03T00:00:00Z"),
        )
        self.conn.commit()

    def _link(self, *, session_id=SESSION_ID, linked_at="2026-12-03T00:00:00Z"):
        return self.client._auto_link_work_item_locked(
            self.conn,
            current_job=self.job,
            conversation_id=session_id,
            linked_at=linked_at,
        )

    def _active_link_count(self):
        return self.conn.execute(
            "SELECT COUNT(*) FROM session_links WHERE unlinked_at IS NULL"
        ).fetchone()[0]

    def test_without_work_item_returns_none(self):
        self.job["arguments_json"] = json.dumps({"account": "acct1"})
        self.assertIsNone(self._link())
        self.assertEqual(self._active_link_count(), 0)

    def test_happy_path_inserts_one_uuid_link(self):
        result = self._link()

        self.assertTrue(result["linked"])
        self.assertFalse(result["reused"])
        self.assertEqual(result["work_item_id"], WORK_ITEM_ID)
        self.assertRegex(
            result["link_id"],
            r"^sl_[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$",
        )
        row = self.conn.execute(
            "SELECT * FROM session_links WHERE session_id = ?",
            (SESSION_ID,),
        ).fetchone()
        self.assertEqual(row["link_id"], result["link_id"])
        self.assertEqual(row["work_item_id"], WORK_ITEM_ID)
        self.assertIsNone(row["unlinked_at"])
        self.assertEqual(self._active_link_count(), 1)

    def test_repeated_finalization_reuses_existing_exclusive_link(self):
        first = self._link()
        second = self._link()

        self.assertTrue(first["linked"])
        self.assertTrue(second["linked"])
        self.assertTrue(second["reused"])
        self.assertEqual(first["link_id"], second["link_id"])
        self.assertEqual(self._active_link_count(), 1)

    def test_no_synthetic_landing_event_is_created(self):
        self._link()
        count = self.conn.execute(
            "SELECT COUNT(*) FROM authority_landing_events"
        ).fetchone()[0]
        self.assertEqual(count, 0)

    def test_terminal_work_item_fails_closed(self):
        for status in ("completed", "cancelled"):
            with self.subTest(status=status):
                self.conn.execute(
                    "UPDATE work_items SET status = ? WHERE work_item_id = ?",
                    (status, WORK_ITEM_ID),
                )
                self.conn.commit()
                result = self._link()
                self.assertFalse(result["linked"])
                self.assertEqual(result["reason"], "work_item_terminal")
                self.assertEqual(self._active_link_count(), 0)
                self.conn.execute(
                    "UPDATE work_items SET status = 'active' WHERE work_item_id = ?",
                    (WORK_ITEM_ID,),
                )
                self.conn.commit()

    def test_revoked_write_grant_fails_closed(self):
        self.job["principal_id"] = GRANTEE
        self.conn.execute(
            "INSERT INTO work_item_grants VALUES (?, ?, 'write', ?)",
            (WORK_ITEM_ID, GRANTEE, "2026-12-03T00:00:00Z"),
        )
        self.conn.commit()
        self.assertTrue(self._link()["linked"])

        self.conn.execute(
            "DELETE FROM work_item_grants WHERE work_item_id = ? AND principal_id = ?",
            (WORK_ITEM_ID, GRANTEE),
        )
        self.conn.execute("DELETE FROM session_links")
        self.conn.commit()

        result = self._link()
        self.assertFalse(result["linked"])
        self.assertEqual(result["reason"], "not_authorized")
        self.assertEqual(self._active_link_count(), 0)

    def test_cross_tenant_fails_closed(self):
        self.job["tenant_id"] = "tenant-other"
        result = self._link()
        self.assertFalse(result["linked"])
        self.assertEqual(result["reason"], "not_authorized")

    def test_unauthorized_principal_fails_closed(self):
        self.job["principal_id"] = "principal-other"
        result = self._link()
        self.assertFalse(result["linked"])
        self.assertEqual(result["reason"], "not_authorized")

    def test_write_grant_authorizes_same_tenant_principal(self):
        self.job["principal_id"] = GRANTEE
        self.conn.execute(
            "INSERT INTO work_item_grants VALUES (?, ?, 'write', ?)",
            (WORK_ITEM_ID, GRANTEE, "2026-12-03T00:00:00Z"),
        )
        self.conn.commit()
        result = self._link()
        self.assertTrue(result["linked"])

    def test_missing_work_item_fails_closed(self):
        self.conn.execute(
            "DELETE FROM work_item_owners WHERE work_item_id = ?",
            (WORK_ITEM_ID,),
        )
        self.conn.execute(
            "DELETE FROM work_items WHERE work_item_id = ?",
            (WORK_ITEM_ID,),
        )
        self.conn.commit()
        result = self._link()
        self.assertFalse(result["linked"])
        self.assertEqual(result["reason"], "not_authorized")

    def test_retired_session_fails_closed(self):
        self.conn.execute(
            "INSERT INTO session_retirements VALUES (?)",
            (SESSION_ID,),
        )
        self.conn.commit()
        result = self._link()
        self.assertFalse(result["linked"])
        self.assertEqual(result["reason"], "session_retired")
        self.assertEqual(self._active_link_count(), 0)

    def test_session_already_linked_to_another_work_item(self):
        other_id = "wi_22345678-1234-4234-8234-123456789abc"
        self.conn.execute(
            "INSERT INTO work_items VALUES (?, 'active')", (other_id,)
        )
        self.conn.execute(
            "INSERT INTO work_item_owners VALUES (?, ?, ?, ?)",
            (other_id, TENANT, OWNER, "2026-12-03T00:00:00Z"),
        )
        self.conn.execute(
            "INSERT INTO session_links VALUES (?, ?, ?, ?, NULL)",
            (LINK_ID, SESSION_ID, other_id, "2026-12-03T00:00:00Z"),
        )
        self.conn.commit()
        result = self._link()
        self.assertFalse(result["linked"])
        self.assertEqual(result["reason"], "session_already_linked")
        self.assertEqual(self._active_link_count(), 1)

    def test_work_item_already_linked_to_another_session(self):
        self.conn.execute(
            "INSERT INTO session_links VALUES (?, ?, ?, ?, NULL)",
            (LINK_ID, "another-session", WORK_ITEM_ID, "2026-12-03T00:00:00Z"),
        )
        self.conn.commit()
        result = self._link()
        self.assertFalse(result["linked"])
        self.assertEqual(result["reason"], "work_item_already_linked")
        self.assertEqual(self._active_link_count(), 1)

    def test_inactive_historical_link_does_not_block_new_link(self):
        self.conn.execute(
            "INSERT INTO session_links VALUES (?, ?, ?, ?, ?)",
            (
                LINK_ID,
                "old-session",
                WORK_ITEM_ID,
                "2026-12-02T00:00:00Z",
                "2026-12-02T01:00:00Z",
            ),
        )
        self.conn.commit()
        result = self._link()
        self.assertTrue(result["linked"])
        self.assertEqual(self._active_link_count(), 1)

    def test_missing_authority_schema_fails_closed(self):
        self.conn.execute("DROP TABLE work_item_grants")
        self.conn.commit()
        result = self._link()
        self.assertFalse(result["linked"])
        self.assertEqual(result["reason"], "authority_schema_unavailable")
        self.assertEqual(self._active_link_count(), 0)

    def test_malformed_job_arguments_fail_closed(self):
        self.job["arguments_json"] = "{"
        result = self._link()
        self.assertFalse(result["linked"])
        self.assertEqual(result["reason"], "invalid_work_item_arguments")
        self.assertEqual(self._active_link_count(), 0)



class SessionCreateDispatchGuardTests(unittest.TestCase):
    def _dispatch(self, *, session_database, store_database, scopes=None):
        enqueue_calls = []

        class SessionOps:
            database_path = session_database

            def enqueue(self, *args, **kwargs):
                enqueue_calls.append((args, kwargs))

            def get_job(self, *args, **kwargs):
                return None

            def list_sessions(self, *args, **kwargs):
                return []

            def read_session(self, *args, **kwargs):
                return None

        store = SimpleNamespace(database_path=store_database)
        service = MCPToolService(store, session_ops=SessionOps())
        auth = AuthContext(
            Principal(TENANT, OWNER),
            set(scopes if scopes is not None else {
                CHATGPT_SESSION_WRITE_SCOPE,
                "session_ops.work_item.write",
            }),
            "issuer",
            OWNER,
            "realm",
        )
        result = service.dispatch(
            "chatgpt.session.create",
            {"work_item_id": WORK_ITEM_ID, "idempotency_key": "00000000-0000-4000-8000-000000000003"},
            auth,
        )
        return result, enqueue_calls

    def _assert_dispatch_error(self, result, enqueue_calls, code):
        self.assertIn(code, json.dumps(result, default=str))
        self.assertEqual(enqueue_calls, [])

    def test_missing_session_ops_database_path_fails_closed(self):
        result, enqueue_calls = self._dispatch(
            session_database=None,
            store_database="/tmp/session-create-work-items.db",
        )
        self._assert_dispatch_error(
            result, enqueue_calls, "DEPENDENCY_UNAVAILABLE"
        )

    def test_missing_store_database_path_fails_closed(self):
        result, enqueue_calls = self._dispatch(
            session_database="/tmp/session-create-work-items.db",
            store_database=None,
        )
        self._assert_dispatch_error(
            result, enqueue_calls, "DEPENDENCY_UNAVAILABLE"
        )

    def test_mismatched_database_paths_fail_closed(self):
        result, enqueue_calls = self._dispatch(
            session_database="/tmp/session-create-queue.db",
            store_database="/tmp/session-create-authority.db",
        )
        self._assert_dispatch_error(
            result, enqueue_calls, "DEPENDENCY_UNAVAILABLE"
        )

    def test_missing_work_item_write_scope_denies_dispatch(self):
        result, enqueue_calls = self._dispatch(
            session_database="/tmp/session-create-work-items.db",
            store_database="/tmp/session-create-work-items.db",
            scopes={CHATGPT_SESSION_WRITE_SCOPE},
        )
        self._assert_dispatch_error(
            result, enqueue_calls, "PERMISSION_DENIED"
        )


if __name__ == "__main__":
    unittest.main()
