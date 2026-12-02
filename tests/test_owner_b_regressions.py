import asyncio
import base64
import json
import logging
import uuid
from unittest.mock import patch

import pytest

from src.session_ops.authority import Principal, SecureWorkItemStore
from src.session_ops.mcp_auth import (
    AuthContext,
    CHATGPT_SESSION_READ_SCOPE,
    EVENTS_READ_SCOPE,
)
from src.session_ops.mcp_server import MCPToolService
from src.session_ops.chatgpt_direct_client import (
    ChatGPTDirectClient,
    SessionOpsError,
)
from tests.test_chatgpt_direct_client import make_client


def auth(scope, tenant="t1", principal="p1"):
    return AuthContext(
        issuer="https://issuer.example.com",
        realm_namespace="so-mcp",
        subject=principal,
        scopes=frozenset({scope}),
        principal=Principal(tenant_id=tenant, principal_id=principal),
    )


def initialized_client(tmp_path):
    client = make_client(tmp_path)
    SecureWorkItemStore(client.database_path).initialize()
    return client


def test_harvest_standalone_returns_but_explicit_work_item_denies(tmp_path):
    client = initialized_client(tmp_path)
    try:
        client._store_owner("conv-1", "t1", "p1", "acct1")
        client.memory_adapter_command = ("echo",)
        row = {
            "arguments_json": "{}",
            "operation": "session.send",
            "job_id": "job-standalone",
            "conversation_id": "conv-1",
            "tenant_id": "t1",
            "principal_id": "p1",
            "completed_at": "2026-12-02T00:00:00Z",
        }
        client._persist_harvest_memory(row, "reply")
        with client._connect() as conn:
            assert conn.execute(
                "SELECT COUNT(*) FROM chatgpt_memory_harvests"
            ).fetchone()[0] == 0

        row["arguments_json"] = json.dumps(
            {"work_item_id": "wi-unauthorized"}
        )
        row["job_id"] = "job-unauthorized"
        with pytest.raises(SessionOpsError) as exc:
            client._persist_harvest_memory(row, "reply")
        assert exc.value.code == "PERMISSION_DENIED"
    finally:
        client.stop()


def test_harvest_submit_without_work_item_fails_closed(tmp_path):
    client = initialized_client(tmp_path)
    try:
        assert isinstance(client, ChatGPTDirectClient)
        client.memory_adapter_command = ("echo",)
        client._store_owner("conv-1", "tenant-a", "principal-a", "acct-1")
        row = {
            "operation": "work_item.submit.v1",
            "arguments_json": "{}",
            "conversation_id": "conv-1",
            "job_id": "job-submit-1",
            "tenant_id": "tenant-a",
            "principal_id": "principal-a",
            "completed_at": "2026-12-02T00:00:00Z",
        }
        with pytest.raises(SessionOpsError) as exc:
            client._persist_harvest_memory(row, "reply")
        assert exc.value.code == "PERMISSION_DENIED"
    finally:
        client.stop()


def test_standalone_session_without_work_item_is_allowed(tmp_path):
    client = initialized_client(tmp_path)
    try:
        client.memory_adapter_command = ("echo",)
        client._store_owner("conv-2", "tenant-a", "principal-a", "acct-1")
        row = {
            "operation": "session.send",
            "arguments_json": "{}",
            "conversation_id": "conv-2",
            "job_id": "job-session-1",
            "tenant_id": "tenant-a",
            "principal_id": "principal-a",
            "completed_at": "2026-12-02T00:00:00Z",
        }
        client._persist_harvest_memory(row, "reply")
        with client._connect() as conn:
            assert conn.execute(
                "SELECT count(*) FROM chatgpt_memory_harvests WHERE job_id=?",
                (row["job_id"],),
            ).fetchone()[0] == 0
    finally:
        client.stop()


def test_wait_cursor_three_jobs_over_512_through_client_and_dispatch(tmp_path):
    client = initialized_client(tmp_path)
    try:
        tenant, principal = str(uuid.uuid4()), str(uuid.uuid4())
        job_ids = [f"cgj_{uuid.uuid4()}" for _ in range(3)]
        payload = {
            "v": 1,
            "tenant_id": tenant,
            "principal_id": principal,
            "job_ids": sorted(job_ids),
            "terminal_versions": {job_id: 1 for job_id in job_ids},
        }
        cursor = base64.urlsafe_b64encode(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        ).decode().rstrip("=")
        assert len(cursor) > 512

        def get_job(*, job_id, **kwargs):
            return {
                "job_id": job_id,
                "operation": "session.send",
                "status": "succeeded",
                "terminal_version": 1,
                "conversation_id": None,
                "created_at": "2026-12-02T00:00:00Z",
                "started_at": None,
                "completed_at": None,
                "result": None,
                "error": None,
                "outcome_unknown": False,
            }

        client.get_job = get_job
        service = MCPToolService(object(), session_ops=client)
        response = service.dispatch(
            "chatgpt.job.wait",
            {
                "job_ids": job_ids,
                "timeout_seconds": 1,
                "wait_mode": "all",
                "include_reply": False,
                "wait_cursor": cursor,
            },
            auth(CHATGPT_SESSION_READ_SCOPE, tenant, principal),
        )
        assert response["ok"]
        assert len(response["data"]["wait_cursor"]) > 512
    finally:
        client.stop()


def test_wait_cursor_roundtrip_at_16_job_limit(tmp_path):
    client = initialized_client(tmp_path)
    try:
        tenant, principal = "tenant-a", "principal-a"
        job_ids = [f"cgj_{uuid.uuid4()}" for _ in range(16)]

        def get_job(*, job_id, **kwargs):
            return {
                "job_id": job_id,
                "status": "succeeded",
                "terminal_version": 1,
            }

        client.get_job = get_job
        result = client.wait_jobs(
            tenant_id=tenant,
            principal_id=principal,
            job_ids=job_ids,
            timeout_seconds=1,
            wait_mode="all",
            include_reply=False,
        )
        cursor = result["wait_cursor"]
        assert 512 < len(cursor) <= 4096

        again = client.wait_jobs(
            tenant_id=tenant,
            principal_id=principal,
            job_ids=job_ids,
            timeout_seconds=1,
            wait_mode="all",
            include_reply=False,
            wait_cursor=cursor,
        )
        assert len(again["jobs"]) == 16
        assert again["wait_cursor"]
    finally:
        client.stop()


def test_dispatch_internal_error_logs_tool_and_request_id(tmp_path, caplog):
    client = initialized_client(tmp_path)

    class BrokenEvents:
        def list_events(self, **kwargs):
            raise RuntimeError("controlled regression failure")

    try:
        service = MCPToolService(
            object(), session_ops=client, events_store=BrokenEvents()
        )
        with caplog.at_level(
            logging.ERROR, logger="src.session_ops.mcp_server"
        ):
            response = service.dispatch(
                "chatgpt.events.list",
                {},
                auth(EVENTS_READ_SCOPE),
                request_id="regression-request-1",
            )

        assert not response["ok"]
        assert response["error"]["code"] == "INTERNAL"
        assert "mcp_tool_internal_error" in caplog.text
        assert "chatgpt.events.list" in caplog.text
        assert "regression-request-1" in caplog.text
        assert "Traceback" in caplog.text
    finally:
        client.stop()


def test_dispatch_propagates_asyncio_cancelled_error(tmp_path):
    client = initialized_client(tmp_path)

    class CancelledEvents:
        def list_events(self, **kwargs):
            raise asyncio.CancelledError()

    try:
        service = MCPToolService(
            object(), session_ops=client, events_store=CancelledEvents()
        )
        with pytest.raises(asyncio.CancelledError):
            service.dispatch(
                "chatgpt.events.list", {}, auth(EVENTS_READ_SCOPE)
            )
    finally:
        client.stop()


def test_read_session_matches_float_message_id_to_string_anchor(tmp_path):
    client = initialized_client(tmp_path)

    class FakeAPI:
        def live_tail_once(self, conversation_id, timeout):
            return None, "mapping", 200, None

    try:
        client._store_owner("conv-1", "t1", "p1", "acct1")
        with patch.object(
            client._cli, "ChatGPTAPI", lambda account: FakeAPI()
        ), patch.object(
            client._cli,
            "_scan_mapping",
            lambda raw: (
                [(1.5, "user", "question"), (2.5, "assistant", "answer")],
                True,
            ),
        ):
            result = client.read_session(
                principal_id="p1",
                tenant_id="t1",
                conversation_id="conv-1",
                after_message_id="1.5",
                limit=10,
            )

        assert [m["message_id"] for m in result["messages"]] == ["2.5"]
        assert result["messages"][0]["content"] == "answer"
    finally:
        client.stop()
