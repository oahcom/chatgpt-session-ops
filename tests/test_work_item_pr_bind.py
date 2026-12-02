"""Authorization, uniqueness, and idempotency tests for work_item.pr.bind."""

from __future__ import annotations

import sqlite3
import tempfile
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from src.session_ops.authority import (
    Principal,
    PrincipalRecord,
    SecureWorkItemStore,
    StaticPrincipalDirectory,
)
from src.session_ops.mcp_auth import AuthContext, TOOL_REQUIRED_SCOPES
from src.session_ops.mcp_events import MCPEventsStore
from src.session_ops.mcp_server import MCPToolService, TOOL_SCHEMAS


OWNER = Principal("tenant-a", "principal-a")
WRITER = Principal("tenant-a", "principal-b")
UNAUTHORIZED = Principal("tenant-a", "principal-c")
OTHER_TENANT = Principal("tenant-b", "principal-d")
WRITE_SCOPE = "session_ops.work_item.write"
READ_SCOPE = "session_ops.work_item.read"


def auth(principal=OWNER, scopes=(WRITE_SCOPE, READ_SCOPE)):
    return AuthContext(
        principal,
        scopes,
        "issuer",
        principal.principal_id,
        "realm",
    )


class WorkItemPRBindTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.database = Path(self.tmp.name) / "session-ops.sqlite3"
        directory = StaticPrincipalDirectory([
            PrincipalRecord("principal-a", "tenant-a"),
            PrincipalRecord("principal-b", "tenant-a"),
            PrincipalRecord("principal-c", "tenant-a"),
            PrincipalRecord("principal-d", "tenant-b"),
        ])
        self.store = SecureWorkItemStore(
            self.database,
            principal_directory=directory,
        )
        self.store.initialize()
        self.events = MCPEventsStore(
            str(self.database),
            encryption_key=b"x" * 32,
        )
        self.service = MCPToolService(
            self.store,
            events_store=self.events,
        )

    def create_item(self):
        return self.store.create_work_item(
            OWNER,
            idempotency_key=str(uuid.uuid4()),
        )

    def bind(
        self,
        work_item_id,
        *,
        repository="oahcom/chatgpt-session-ops",
        number=123,
        key=None,
        principal=OWNER,
    ):
        return self.service.dispatch(
            "work_item.pr.bind",
            {
                "work_item_id": work_item_id,
                "repository_full_name": repository,
                "pull_request_number": number,
                "idempotency_key": key or str(uuid.uuid4()),
            },
            auth(principal),
        )

    def assert_error(self, result, code):
        self.assertFalse(result["ok"], result)
        self.assertEqual(result["error"]["code"], code)

    def test_bind_resolves_and_activity_lists_pr(self):
        item = self.create_item()
        result = self.bind(item.work_item_id)
        self.assertTrue(result["ok"], result)
        self.assertEqual(
            self.events.resolve_github_work_item(
                "oahcom/chatgpt-session-ops", 123
            ),
            item.work_item_id,
        )

        activity = self.service.dispatch(
            "work_item.activity.list",
            {},
            auth(OWNER, (READ_SCOPE,)),
        )
        self.assertTrue(activity["ok"], activity)
        bindings = activity["data"]["work_items"]["items"][0]["pr_bindings"]
        self.assertEqual(bindings[0]["pull_request_number"], 123)

    def test_same_key_same_arguments_replays(self):
        item = self.create_item()
        key = str(uuid.uuid4())
        first = self.bind(item.work_item_id, key=key)
        replay = self.bind(item.work_item_id, key=key)
        self.assertTrue(first["ok"], first)
        self.assertTrue(replay["ok"], replay)
        self.assertEqual(first["data"], replay["data"])

    def test_same_key_different_arguments_conflicts(self):
        first_item = self.create_item()
        second_item = self.create_item()
        key = str(uuid.uuid4())
        self.assertTrue(self.bind(first_item.work_item_id, key=key)["ok"])
        result = self.bind(second_item.work_item_id, key=key)
        self.assert_error(result, "CONFLICT")

    def test_same_pr_same_work_item_with_new_key_is_idempotent(self):
        item = self.create_item()
        first = self.bind(item.work_item_id, key=str(uuid.uuid4()))
        second = self.bind(item.work_item_id, key=str(uuid.uuid4()))
        self.assertTrue(first["ok"], first)
        self.assertTrue(second["ok"], second)
        self.assertFalse(second["data"]["created"])

    def test_same_pr_different_work_item_conflicts_without_replacing(self):
        first_item = self.create_item()
        second_item = self.create_item()
        self.assertTrue(self.bind(first_item.work_item_id)["ok"])
        result = self.bind(second_item.work_item_id)
        self.assert_error(result, "CONFLICT")
        self.assertEqual(
            self.events.resolve_github_work_item(
                "oahcom/chatgpt-session-ops", 123
            ),
            first_item.work_item_id,
        )

    def test_concurrent_different_work_items_have_one_winner(self):
        first_item = self.create_item()
        second_item = self.create_item()
        barrier = threading.Barrier(2)

        def attempt(work_item_id):
            barrier.wait(timeout=5)
            return self.bind(work_item_id)

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(
                attempt,
                (first_item.work_item_id, second_item.work_item_id),
            ))

        self.assertEqual(sum(result["ok"] for result in results), 1, results)
        self.assertEqual(
            sum(
                not result["ok"]
                and result["error"]["code"] == "CONFLICT"
                for result in results
            ),
            1,
            results,
        )
        with sqlite3.connect(self.database) as db:
            count = db.execute(
                """
                SELECT COUNT(*) FROM github_work_item_pr_bindings
                WHERE repository_full_name = ?
                  AND pull_request_number = 123
                """,
                ("oahcom/chatgpt-session-ops",),
            ).fetchone()[0]
        self.assertEqual(count, 1)

    def test_terminal_work_items_are_rejected(self):
        for terminal_status in ("completed", "cancelled"):
            with self.subTest(status=terminal_status):
                item = self.create_item()
                with sqlite3.connect(self.database) as db:
                    db.execute(
                        "UPDATE work_items SET status = ? WHERE work_item_id = ?",
                        (terminal_status, item.work_item_id),
                    )
                result = self.bind(
                    item.work_item_id,
                    number=200 if terminal_status == "completed" else 201,
                )
                self.assert_error(result, "CONFLICT")

    def test_cross_tenant_and_unauthorized_principals_are_rejected(self):
        item = self.create_item()
        self.assert_error(
            self.bind(item.work_item_id, principal=OTHER_TENANT),
            "NOT_FOUND",
        )
        self.assert_error(
            self.bind(item.work_item_id, principal=UNAUTHORIZED),
            "NOT_FOUND",
        )

    def test_same_tenant_write_grant_allows_binding(self):
        item = self.create_item()
        self.store.grant(
            OWNER,
            item.work_item_id,
            WRITER.principal_id,
            "write",
            idempotency_key=str(uuid.uuid4()),
        )
        result = self.bind(
            item.work_item_id,
            number=456,
            principal=WRITER,
        )
        self.assertTrue(result["ok"], result)

    def test_invalid_arguments_are_rejected(self):
        item = self.create_item()
        valid = {
            "work_item_id": item.work_item_id,
            "repository_full_name": "oahcom/chatgpt-session-ops",
            "pull_request_number": 123,
            "idempotency_key": str(uuid.uuid4()),
        }
        invalid_cases = (
            {"repository_full_name": "owner"},
            {"repository_full_name": "owner/repo/extra"},
            {"repository_full_name": "owner repo/name"},
            {"pull_request_number": 0},
            {"pull_request_number": -1},
            {"pull_request_number": True},
            {"work_item_id": "wi_not-a-uuid"},
            {"idempotency_key": "not-a-uuid"},
            {"unexpected": "property"},
        )
        for replacement in invalid_cases:
            with self.subTest(replacement=replacement):
                arguments = dict(valid)
                arguments.update(replacement)
                result = self.service.dispatch(
                    "work_item.pr.bind",
                    arguments,
                    auth(),
                )
                self.assert_error(result, "INVALID_ARGUMENT")

    def test_missing_events_store_is_dependency_unavailable(self):
        service = MCPToolService(self.store, events_store=None)
        result = service.dispatch(
            "work_item.pr.bind",
            {
                "work_item_id": self.create_item().work_item_id,
                "repository_full_name": "oahcom/chatgpt-session-ops",
                "pull_request_number": 123,
                "idempotency_key": str(uuid.uuid4()),
            },
            auth(),
        )
        self.assert_error(result, "DEPENDENCY_UNAVAILABLE")

    def test_tool_contract_uses_existing_write_scope_and_no_new_scope(self):
        self.assertIn("work_item.pr.bind", TOOL_SCHEMAS)
        self.assertEqual(
            TOOL_REQUIRED_SCOPES["work_item.pr.bind"],
            (WRITE_SCOPE,),
        )
        from src.session_ops.scopes import SUPPORTED_SCOPES
        self.assertEqual(
            SUPPORTED_SCOPES.count("session_ops.work_item.write"),
            1,
        )
        self.assertNotIn("session_ops.github.write", SUPPORTED_SCOPES)


if __name__ == "__main__":
    unittest.main()
