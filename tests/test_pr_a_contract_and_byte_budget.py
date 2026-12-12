import json
import uuid
from unittest.mock import patch
from src.session_ops.authority import Principal
from src.session_ops.mcp_auth import AuthContext
from src.session_ops.chatgpt_direct_client import SessionOpsError

from tests.test_so_mcp_p2_speed import ClientTestCase
from src.session_ops.mcp_server import (
    MAX_STRUCTURED_CONTENT_BYTES,
    MCPToolService,
    _project_job,
    _project_messages,
    _success,
    _validate_arguments,
    build_mcp_server_instructions,
)


def test_tool_surface_and_instructions_follow_optional_events_store():
    without_events = MCPToolService(object(), work_item_submit_enabled=False)
    names_without = set(without_events.list_tool_names())
    assert "work_item.pr.bind" not in names_without
    assert "chatgpt.events.list" not in names_without
    assert "chatgpt.events.ack" not in names_without
    instructions_without = build_mcp_server_instructions(
        available_tools=names_without
    )
    assert "work_item.pr.bind" not in instructions_without
    assert "chatgpt.events." not in instructions_without
    assert "chatgpt.session.create/list/send" in instructions_without
    assert "verified attempt_id" in instructions_without

    with_events = MCPToolService(
        object(), work_item_submit_enabled=False, events_store=object()
    )
    names_with = set(with_events.list_tool_names())
    assert "work_item.pr.bind" in names_with
    assert "chatgpt.events.list" in names_with
    assert "chatgpt.events.ack" in names_with
    instructions_with = build_mcp_server_instructions(
        available_tools=names_with
    )
    assert "work_item.pr.bind" in instructions_with
    assert "chatgpt.events.list/ack" in instructions_with


class TestPRABudgets(ClientTestCase):
    def test_wait_jobs_uses_utf8_byte_budget_for_one_and_many_jobs(self):
        client = self.make_client(
            execution_mode="gateway", enable_async_harvest=False
        )
        source = "漢" * 25000

        for count in (1, 16):
            job_ids = [f"cgj_{uuid.uuid4()}" for _ in range(count)]
            snapshots = {
                job_id: {
                    "job_id": job_id,
                    "operation": "session.create",
                    "status": "succeeded",
                    "terminal_version": 1,
                    "conversation_id": str(uuid.uuid4()),
                    "created_at": "2026-12-03T00:00:00Z",
                    "started_at": "2026-12-03T00:00:00Z",
                    "completed_at": "2026-12-03T00:00:01Z",
                    "result": None,
                    "error": None,
                    "outcome_unknown": False,
                }
                for job_id in job_ids
            }
            with (
                patch.object(
                    client, "get_job",
                    side_effect=lambda **kw: dict(snapshots[kw["job_id"]]),
                ),
                patch.object(
                    client, "read_session",
                    return_value={"messages": [{
                        "role": "assistant", "content": source,
                    }]},
                ),
            ):
                result = client.wait_jobs(
                    principal_id="p1",
                    tenant_id="t1",
                    job_ids=job_ids,
                    timeout_seconds=1,
                    include_reply=True,
                )

            budget = 24576 if count == 1 else 32768 // count
            self.assertEqual(len(result["jobs"]), count)
            self.assertTrue(all(
                job["latest_reply_truncated"] is True
                and job["reply_truncated"] is True
                for job in result["jobs"]
            ))
            self.assertTrue(all(
                len(job["latest_reply"].encode("utf-8")) <= budget
                for job in result["jobs"]
            ))
            self.assertLessEqual(
                sum(len(job["latest_reply"].encode("utf-8"))
                    for job in result["jobs"]),
                32768,
            )
            projected = dict(result)
            projected["jobs"] = [_project_job(job) for job in result["jobs"]]
            encoded = json.dumps(
                _success(projected, "byte-budget"),
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
            self.assertLessEqual(len(encoded), MAX_STRUCTURED_CONTENT_BYTES)

        with self.assertRaises(Exception) as raised:
            client.wait_jobs(
                principal_id="p1",
                tenant_id="t1",
                job_ids=[f"cgj_{uuid.uuid4()}" for _ in range(33)],
                timeout_seconds=1,
                include_reply=True,
            )
        self.assertEqual(raised.exception.code, "INVALID_ARGUMENT")

    def test_read_session_content_offset_reassembles_long_chinese_message(self):
        client = self.make_client(
            execution_mode="all", enable_async_harvest=False
        )
        client._harvest_account_min_interval_seconds = 0.0
        source = "漢" * 25000

        class FakeAPI:
            def live_tail_once(self, conversation_id, timeout):
                return None, "mapping", 200, None

        with (
            patch.object(client, "_owner", return_value={"account": "acct1"}),
            patch.object(client, "_active_accounts", return_value=("acct1",)),
            patch.object(client._cli, "ChatGPTAPI", side_effect=lambda **kw: FakeAPI()),
            patch.object(
                client._cli,
                "_scan_mapping",
                return_value=([("message-1", "assistant", source)], True),
            ),
        ):
            offset = 0
            locked_message_id = None
            pieces = []
            pages = 0
            while True:
                page = client.read_session(
                    principal_id="p1",
                    tenant_id="t1",
                    conversation_id=str(uuid.uuid4()),
                    limit=1,
                    content_offset=offset,
                    message_id=locked_message_id,
                )
                projected = _project_messages(page)
                encoded = json.dumps(
                    _success(projected, "read-page"),
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode("utf-8")
                self.assertLessEqual(len(encoded), MAX_STRUCTURED_CONTENT_BYTES)
                pieces.append(projected["messages"][0]["content"])
                if locked_message_id is None:
                    locked_message_id = projected["content_message_id"]
                pages += 1
                if not projected.get("content_truncated", False):
                    break
                next_offset = projected["next_content_offset"]
                self.assertGreater(next_offset, offset)
                offset = next_offset

        self.assertGreater(pages, 1)
        self.assertEqual("".join(pieces), source)

    def test_read_content_offset_schema_defaults_to_zero_and_rejects_invalid_values(self):
        arguments = {"conversation_id": str(uuid.uuid4())}
        normalized = _validate_arguments("chatgpt.session.read", arguments)
        self.assertEqual(normalized["content_offset"], 0)
        for invalid in (-1, True, "1"):
            with self.assertRaises(ValueError):
                _validate_arguments(
                    "chatgpt.session.read",
                    dict(arguments, content_offset=invalid),
                )

    def test_positive_content_offset_requires_single_message_limit(self):
        with self.assertRaises(ValueError):
            _validate_arguments(
                "chatgpt.session.read",
                {
                    "conversation_id": str(uuid.uuid4()),
                    "content_offset": 1,
                    "limit": 2,
                },
            )

    def test_positive_content_offset_requires_message_id_in_mcp_and_client(self):
        with self.assertRaisesRegex(ValueError, "content_offset > 0 requires message_id"):
            _validate_arguments(
                "chatgpt.session.read",
                {
                    "conversation_id": str(uuid.uuid4()),
                    "content_offset": 1,
                    "limit": 1,
                },
            )

        client = self.make_client(execution_mode="all", enable_async_harvest=False)
        with self.assertRaises(SessionOpsError) as raised:
            client.read_session(
                principal_id="p1",
                tenant_id="t1",
                conversation_id=str(uuid.uuid4()),
                limit=1,
                content_offset=1,
            )
        self.assertEqual("INVALID_ARGUMENT", raised.exception.code)
        self.assertEqual(
            "content_offset > 0 requires message_id",
            str(raised.exception),
        )
    def test_latest_multi_message_page_budget_prioritizes_newest_without_empty_shells(self):
        client = self.make_client(
            execution_mode="all", enable_async_harvest=False
        )
        source = [
            ("old", "assistant", "舊" * 12000),
            ("middle", "assistant", "中" * 12000),
            ("newest", "assistant", "新" * 12000),
        ]

        class FakeAPI:
            def live_tail_once(self, conversation_id, timeout):
                return None, "mapping", 200, None

        with (
            patch.object(client, "_owner", return_value={"account": "acct1"}),
            patch.object(client, "_active_accounts", return_value=("acct1",)),
            patch.object(client._cli, "ChatGPTAPI", side_effect=lambda **kw: FakeAPI()),
            patch.object(client._cli, "_scan_mapping", return_value=(source, True)),
        ):
            page = client.read_session(
                principal_id="p1", tenant_id="t1",
                conversation_id=str(uuid.uuid4()), limit=3,
            )
        self.assertTrue(page["content_truncated"])
        self.assertTrue(page["messages"])
        self.assertEqual(page["messages"][-1]["message_id"], "newest")
        self.assertTrue(all(
            not (message["content"] == ""
                 and message.get("next_content_offset", 0) == 0)
            for message in page["messages"]
        ))

    def test_message_id_locks_content_pagination_to_selected_message(self):
        client = self.make_client(
            execution_mode="all", enable_async_harvest=False
        )
        client._harvest_account_min_interval_seconds = 0.0
        original = "原" * 25000
        rows = [
            ("new-message", "assistant", "new"),
            ("target-message", "assistant", original),
        ]

        class FakeAPI:
            def live_tail_once(self, conversation_id, timeout):
                return None, "mapping", 200, None

        with (
            patch.object(client, "_owner", return_value={"account": "acct1"}),
            patch.object(client, "_active_accounts", return_value=("acct1",)),
            patch.object(client._cli, "ChatGPTAPI", side_effect=lambda **kw: FakeAPI()),
            patch.object(client._cli, "_scan_mapping", return_value=(rows, True)),
        ):
            first = client.read_session(
                principal_id="p1", tenant_id="t1",
                conversation_id=str(uuid.uuid4()), limit=1,
                message_id="target-message",
            )
            second = client.read_session(
                principal_id="p1", tenant_id="t1",
                conversation_id=str(uuid.uuid4()), limit=1,
                content_offset=first["next_content_offset"],
                message_id="target-message",
            )
        self.assertEqual(first["content_message_id"], "target-message")
        self.assertEqual(second["messages"][0]["message_id"], "target-message")
        self.assertFalse(second.get("content_truncated", False))
        self.assertEqual(
            first["messages"][0]["content"] + second["messages"][0]["content"],
            original,
        )

    def test_dense_escaped_content_stays_within_structured_response_limit(self):
        client = self.make_client(
            execution_mode="all", enable_async_harvest=False
        )
        source = ('"\\\n\x00' * 12000)

        class FakeAPI:
            def live_tail_once(self, conversation_id, timeout):
                return None, "mapping", 200, None

        with (
            patch.object(client, "_owner", return_value={"account": "acct1"}),
            patch.object(client, "_active_accounts", return_value=("acct1",)),
            patch.object(client._cli, "ChatGPTAPI", side_effect=lambda **kw: FakeAPI()),
            patch.object(
                client._cli, "_scan_mapping",
                return_value=([("dense", "assistant", source)], True),
            ),
        ):
            page = client.read_session(
                principal_id="p1", tenant_id="t1",
                conversation_id=str(uuid.uuid4()), limit=1,
            )
        encoded = json.dumps(
            _success(_project_messages(page), "dense"),
            ensure_ascii=False, separators=(",", ":"),
        ).encode("utf-8")
        self.assertLessEqual(len(encoded), 63488)

    def test_work_item_pr_bind_without_events_store_fails_closed(self):
        service = MCPToolService(object(), work_item_submit_enabled=False)
        principal = AuthContext(
            Principal("t1", "p1"),
            ["session_ops.work_item.write"],
            "https://issuer.example.test/realm",
            "p1",
            "session_ops",
        )
        result = service.dispatch(
            "work_item.pr.bind",
            {
                "work_item_id": f"wi_{uuid.uuid4()}",
                "repository_full_name": "oahcom/chatgpt-session-ops",
                "pull_request_number": 1,
                "idempotency_key": str(uuid.uuid4()),
            },
            principal,
        )
        self.assertEqual(result["error"]["code"], "DEPENDENCY_UNAVAILABLE")

    def test_submit_enabled_and_disabled_instructions_are_truthful(self):
        disabled = MCPToolService(object(), work_item_submit_enabled=False)
        enabled = MCPToolService(object(), work_item_submit_enabled=True)
        disabled_text = build_mcp_server_instructions(
            available_tools=set(disabled.list_tool_names())
        )
        enabled_text = build_mcp_server_instructions(
            available_tools=set(enabled.list_tool_names())
        )
        self.assertNotIn("work_item.submit", disabled_text)
        self.assertIn("work_item.submit", enabled_text)

    def test_read_session_forward_last_page_budget_trim_sets_next_after(self):
        client = self.make_client(execution_mode="all", enable_async_harvest=False)
        client._harvest_account_min_interval_seconds = 0.0
        ids = ["anchor", "one", "two", "three"]

        class FakeAPI:
            def live_tail_once(self, conversation_id, timeout):
                return None, "mapping", 200, None

        def read(after):
            with (
                patch.object(client, "_owner", return_value={"account": "acct1"}),
                patch.object(client, "_active_accounts", return_value=("acct1",)),
                patch.object(client._cli, "ChatGPTAPI", side_effect=lambda **kw: FakeAPI()),
                patch.object(
                    client._cli, "_scan_mapping",
                    return_value=([(mid, "assistant", mid) for mid in ids], True),
                ),
                patch("src.session_ops.chatgpt_direct_client.SESSION_READ_CONTENT_BUDGET_BYTES", 600),
            ):
                return client.read_session(
                    principal_id="p1", tenant_id="t1",
                    conversation_id=str(uuid.uuid4()), limit=5,
                    after_message_id=after,
                )

        first = read("anchor")
        self.assertTrue(first["content_truncated"])
        self.assertEqual(first["next_after_message_id"], first["messages"][-1]["message_id"])
        self.assertEqual([m["message_id"] for m in first["messages"]], ["one", "two"])
        second = read(first["next_after_message_id"])
        self.assertEqual([m["message_id"] for m in second["messages"]], ["three"])

    def test_read_session_message_id_past_eof_offset_returns_empty_not_not_found(self):
        client = self.make_client(execution_mode="all", enable_async_harvest=False)
        client._harvest_account_min_interval_seconds = 0.0

        class FakeAPI:
            def live_tail_once(self, conversation_id, timeout):
                return None, "mapping", 200, None

        for offset in (5, 6):
            with (
                self.subTest(offset=offset),
                patch.object(client, "_owner", return_value={"account": "acct1"}),
                patch.object(client, "_active_accounts", return_value=("acct1",)),
                patch.object(client._cli, "ChatGPTAPI", side_effect=lambda **kw: FakeAPI()),
                patch.object(
                    client._cli, "_scan_mapping",
                    return_value=([("target", "assistant", "hello")], True),
                ),
            ):
                page = client.read_session(
                    principal_id="p1", tenant_id="t1",
                    conversation_id=str(uuid.uuid4()), limit=1,
                    message_id="target", content_offset=offset,
                )
                self.assertEqual(page["messages"][0]["content"], "")
                self.assertFalse(page.get("content_truncated", False))

    def test_read_session_50_messages_respects_envelope_budget(self):
        client = self.make_client(execution_mode="all", enable_async_harvest=False)

        class FakeAPI:
            def live_tail_once(self, conversation_id, timeout):
                return None, "mapping", 200, None

        rows = [(f"message-{i}", "assistant", f"body-{i}-" + "x" * 100) for i in range(50)]
        with (
            patch.object(client, "_owner", return_value={"account": "acct1"}),
            patch.object(client, "_active_accounts", return_value=("acct1",)),
            patch.object(client._cli, "ChatGPTAPI", side_effect=lambda **kw: FakeAPI()),
            patch.object(client._cli, "_scan_mapping", return_value=(rows, True)),
        ):
            page = client.read_session(
                principal_id="p1", tenant_id="t1",
                conversation_id=str(uuid.uuid4()), limit=50,
            )
        encoded = json.dumps(
            _success(_project_messages(page), "message-49"),
            ensure_ascii=False, separators=(",", ":"),
        ).encode("utf-8")
        self.assertLessEqual(len(encoded), 63488)

    def test_read_session_duplicate_message_ids_stay_within_budget(self):
        client = self.make_client(execution_mode="all", enable_async_harvest=False)

        class FakeAPI:
            def live_tail_once(self, conversation_id, timeout):
                return None, "mapping", 200, None

        rows = [("0.0", "assistant", "a" * 50000) for _ in range(2)]
        with (
            patch.object(client, "_owner", return_value={"account": "acct1"}),
            patch.object(client, "_active_accounts", return_value=("acct1",)),
            patch.object(client._cli, "ChatGPTAPI", side_effect=lambda **kw: FakeAPI()),
            patch.object(client._cli, "_scan_mapping", return_value=(rows, True)),
        ):
            page = client.read_session(
                principal_id="p1", tenant_id="t1",
                conversation_id=str(uuid.uuid4()), limit=20,
            )
        encoded = json.dumps(
            _success(_project_messages(page), "dup"),
            ensure_ascii=False, separators=(",", ":"),
        ).encode("utf-8")
        self.assertLessEqual(len(encoded), 63488)
        self.assertTrue(page["content_truncated"])
        self.assertEqual(len(page["messages"]), 1)

    def test_wait_jobs_propagates_read_session_content_truncated(self):
        client = self.make_client(execution_mode="gateway", enable_async_harvest=False)
        job_id = f"cgj_{uuid.uuid4()}"
        completed_job = {
            "job_id": job_id, "status": "succeeded", "terminal_version": 1,
            "conversation_id": str(uuid.uuid4()),
        }
        with (
            patch.object(client, "get_job", return_value=completed_job),
            patch.object(client, "read_session", return_value={
                "messages": [
                    {"message_id": "assistant", "role": "assistant",
                     "content": "a" * 1000, "content_truncated": True},
                    {"message_id": "user", "role": "user", "content": "z" * 50000},
                ],
            }),
        ):
            result = client.wait_jobs(
                principal_id="p1", tenant_id="t1", job_ids=[job_id],
                timeout_seconds=1, include_reply=True,
            )
        job = result["jobs"][0]
        self.assertTrue(job["reply_truncated"])
        self.assertTrue(job["latest_reply_truncated"])

    def test_read_session_50_messages_with_long_escaped_ids_respects_envelope_budget(self):
        class FakeAPI:
            def live_tail_once(self, conversation_id, timeout):
                return None, "mapping", 200, None

        client = self.make_client(execution_mode="all", enable_async_harvest=False)
        rows = [
            (f'{i:02d}-' + ('"\\\n\x00' * 50), "assistant", "ok")
            for i in range(50)
        ]
        with (
            patch.object(client, "_owner", return_value={"account": "acct1"}),
            patch.object(client, "_active_accounts", return_value=("acct1",)),
            patch.object(client._cli, "ChatGPTAPI", side_effect=lambda **kw: FakeAPI()),
            patch.object(client._cli, "_scan_mapping", return_value=(rows, True)),
        ):
            page = client.read_session(
                principal_id="p1", tenant_id="t1",
                conversation_id=str(uuid.uuid4()), limit=50,
            )
        encoded = json.dumps(
            _success(_project_messages(page), "escaped-ids"),
            ensure_ascii=False, separators=(",", ":"),
        ).encode("utf-8")
        self.assertLessEqual(len(encoded), 63488)
        self.assertTrue(page["content_truncated"])
