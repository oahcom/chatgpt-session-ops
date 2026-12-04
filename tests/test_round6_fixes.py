"""Behavioral regression tests for the Round 6 fixes."""
from __future__ import annotations

import json
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import Mock, patch

from src.session_ops import mcp_server, memory_adapter_client
from src.session_ops.capability import CapabilityAuthoritySnapshot, verify_capability
from src.session_ops.mcp_auth import AuthContext
from src.session_ops.memory_adapter_client import (
    MemoryAdapterClient,
    MemoryAdapterError,
    MemoryProvenance,
)

KEY = bytes(range(32))
WORK_ITEM_ID = "wi_" + str(uuid.uuid4())
IDEMPOTENCY_KEY = str(uuid.uuid4())


class Round6FixTests(unittest.TestCase):
    def _snapshot(self, session_id=IDEMPOTENCY_KEY):
        return CapabilityAuthoritySnapshot(
            principal_id="realm:worker",
            tenant_id="tenant-a",
            work_item_id=WORK_ITEM_ID,
            session_id=session_id,
            scope="read",
            session_link_active=False,
            pre_link_session_create=True,
        )

    def _capture_adapter_request(self, requests):
        def fake_run(command, request_bytes, *args, **kwargs):
            request = json.loads(bytes(request_bytes).decode("utf-8"))
            requests.append(request)
            response = {
                "contract_version": "0.1",
                "request_id": request["request_id"],
                "ok": True,
                "result": {"entries": []},
            }
            return (
                0,
                bytearray((json.dumps(response) + "\n").encode("utf-8")),
                bytearray(),
                False,
                False,
                False,
            )
        return fake_run

    def test_retrieve_wire_session_id_matches_snapshot_with_implicit_and_explicit_id(self):
        requests = []
        snapshot = self._snapshot()
        client = MemoryAdapterClient(
            ["fake-adapter"],
            capability_key=KEY,
            capability_enabled=True,
        )
        with patch.object(
            memory_adapter_client,
            "_run_bounded_process",
            side_effect=self._capture_adapter_request(requests),
        ):
            client.retrieve(
                work_item_id=WORK_ITEM_ID,
                query="context",
                capability_snapshot=snapshot,
            )
            client.retrieve(
                work_item_id=WORK_ITEM_ID,
                query="context",
                session_id=IDEMPOTENCY_KEY,
                capability_snapshot=snapshot,
            )

        self.assertEqual(len(requests), 2)
        for request in requests:
            self.assertEqual(
                request["payload"]["session_id"], IDEMPOTENCY_KEY
            )
            verify_capability(request["capability"], KEY)
            self.assertEqual(
                request["capability"]["session_ids"], [IDEMPOTENCY_KEY]
            )

    def test_retrieve_resolves_provider_snapshot_before_building_payload(self):
        requests = []
        snapshot = self._snapshot(session_id="provider-session")
        provider = Mock(return_value=snapshot)
        client = MemoryAdapterClient(
            ["fake-adapter"],
            capability_key=KEY,
            capability_enabled=True,
            capability_snapshot_provider=provider,
        )
        with patch.object(
            memory_adapter_client,
            "_run_bounded_process",
            side_effect=self._capture_adapter_request(requests),
        ):
            result = client.retrieve(
                work_item_id=WORK_ITEM_ID,
                query="context",
            )

        provider.assert_called_once_with(
            work_item_id=WORK_ITEM_ID,
            session_id=None,
            operation="memory.retrieve",
            current_spawn_depth=0,
        )
        self.assertEqual(len(requests), 1)
        request = requests[0]
        self.assertEqual(
            request["payload"]["session_id"], snapshot.session_id
        )
        self.assertEqual(
            request["capability"]["session_ids"], [snapshot.session_id]
        )
        verify_capability(request["capability"], KEY)
        self.assertEqual(result.entries, ())

    def test_retrieve_rejects_provider_snapshot_session_mismatch(self):
        requested_session_id = "requested-session-A"
        snapshot = self._snapshot(session_id="authorized-session-B")
        provider = Mock(return_value=snapshot)
        client = MemoryAdapterClient(
            ["fake-adapter"],
            capability_key=KEY,
            capability_enabled=True,
            capability_snapshot_provider=provider,
        )
        with patch.object(
            memory_adapter_client, "_run_bounded_process"
        ) as run_adapter:
            with self.assertRaises(MemoryAdapterError) as caught:
                client.retrieve(
                    work_item_id=WORK_ITEM_ID,
                    session_id=requested_session_id,
                    query="context",
                )

        self.assertEqual(
            caught.exception.code, "CAPABILITY_SCOPE_DENIED"
        )
        run_adapter.assert_not_called()
        provider.assert_called_once_with(
            work_item_id=WORK_ITEM_ID,
            session_id=requested_session_id,
            operation="memory.retrieve",
            current_spawn_depth=0,
        )

    def _auth(self):
        return AuthContext(
            principal=SimpleNamespace(
                principal_id="realm:worker",
                tenant_id="tenant-a",
            ),
            scopes=(
                "session_ops.work_item.write",
                "session_ops.chatgpt.session.write",
                "session_ops.session.write",
                "session_ops.work_item.read",
                "session_ops.session.read",
                "session_ops.chatgpt.session.read",
            ),
            issuer="https://issuer.example",
            subject="worker",
            realm_namespace="realm",
        )

    def _make_create_service(self, *, capability_enabled=True, entries=()):
        service = mcp_server.MCPToolService.__new__(
            mcp_server.MCPToolService
        )
        service.store = SimpleNamespace(
            database_path="round6-test.sqlite3"
        )
        service.session_ops = SimpleNamespace(
            database_path="round6-test.sqlite3",
            enqueue=Mock(return_value={
                "job_id": "job-1",
                "status": "queued",
                "created_at": "2026-12-04T00:00:00Z",
            }),
        )
        service.memory_adapter_command = ["fake-adapter"]
        service.memory_capability_enabled = capability_enabled
        service.memory_capability_key = KEY if capability_enabled else None
        service.memory_capability_signer = None
        service.events_store = None
        service.work_item_submit_enabled = False
        client = Mock()
        client.retrieve.return_value = SimpleNamespace(entries=tuple(entries))
        service._round6_client = client
        return service, client

    def _dispatch_create(self, service):
        return service.dispatch(
            "chatgpt.session.create",
            {
                "account": "auto",
                "work_item_id": WORK_ITEM_ID,
                "idempotency_key": IDEMPOTENCY_KEY,
            },
            self._auth(),
            request_id="round6-request",
        )

    def _run_db_and_enqueue(self, calls):
        def run(function, *, mutation=False):
            calls.append(mutation)
            if mutation:
                return function()
            return None
        return run

    def test_create_passes_capability_snapshot_session_id_to_retrieve(self):
        service, client = self._make_create_service()
        calls = []
        with (
            patch.object(
                service, "_run_db",
                side_effect=self._run_db_and_enqueue(calls),
            ),
            patch.object(
                service, "_memory_client",
                return_value=client,
            ),
            patch.object(
                mcp_server.time, "monotonic",
                side_effect=[100.0, 101.0],
            ),
        ):
            result = self._dispatch_create(service)

        self.assertEqual(result["data"]["job_id"], "job-1")
        kwargs = client.retrieve.call_args.kwargs
        self.assertEqual(kwargs["session_id"], IDEMPOTENCY_KEY)
        self.assertEqual(
            kwargs["capability_snapshot"].session_id,
            IDEMPOTENCY_KEY,
        )
        self.assertEqual(calls, [False, True])

    def test_store_rejects_exhausted_active_request_deadline(self):
        service, _client = self._make_create_service()
        provenance = MemoryProvenance(
            "execution_result",
            "round6",
            "2026-12-04T00:00:00Z",
        )
        token = mcp_server._ACTIVE_REQUEST_DEADLINE.set(20.5)
        try:
            with (
                patch.object(mcp_server.time, "monotonic", return_value=20.0),
                patch.object(service, "_memory_client") as make_client,
            ):
                with self.assertRaises(MemoryAdapterError) as caught:
                    service._store_memory(
                        work_item_id=WORK_ITEM_ID,
                        session_id=IDEMPOTENCY_KEY,
                        content="memory",
                        provenance=provenance,
                    )
        finally:
            mcp_server._ACTIVE_REQUEST_DEADLINE.reset(token)

        self.assertEqual(caught.exception.code, "ADAPTER_TIMEOUT")
        self.assertIn("deadline exhausted", caught.exception.message)
        make_client.assert_not_called()

    def test_store_clamps_adapter_timeout_to_remaining_budget(self):
        service, _client = self._make_create_service()
        provenance = MemoryProvenance(
            "execution_result",
            "round6",
            "2026-12-04T00:00:00Z",
        )
        token = mcp_server._ACTIVE_REQUEST_DEADLINE.set(24.0)
        try:
            with (
                patch.object(mcp_server.time, "monotonic", return_value=20.0),
                patch.object(
                    service, "_memory_client",
                    return_value=SimpleNamespace(
                        store=lambda **kwargs: "stored"
                    ),
                ) as make_client,
            ):
                service._store_memory(
                    work_item_id=WORK_ITEM_ID,
                    session_id=IDEMPOTENCY_KEY,
                    content="memory",
                    provenance=provenance,
                )
        finally:
            mcp_server._ACTIVE_REQUEST_DEADLINE.reset(token)

        make_client.assert_called_once_with(3.5)

    def test_session_context_uses_absolute_deadline_after_queue_delay(self):
        service, _client = self._make_create_service()
        service.store.get_active_link = Mock(
            return_value=SimpleNamespace(
                link_id="link-1",
                work_item_id=WORK_ITEM_ID,
                session_id="session-B",
            )
        )
        token = mcp_server._ACTIVE_REQUEST_DEADLINE.set(105.0)
        try:
            with (
                patch.object(service, "_run_db", return_value=service.store.get_active_link.return_value),
                patch.object(mcp_server.time, "monotonic", return_value=104.7),
                patch.object(service, "_memory_client") as make_client,
            ):
                with self.assertRaises(mcp_server._DeadlineExceeded):
                    service._session_context(
                        principal=SimpleNamespace(
                            principal_id="realm:worker",
                            tenant_id="tenant-a",
                        ),
                        session_id="session-B",
                        query="context",
                        limit=5,
                        started=100.0,
                    )
        finally:
            mcp_server._ACTIVE_REQUEST_DEADLINE.reset(token)

        make_client.assert_not_called()

    def test_create_reserves_enqueue_headroom_and_skips_retrieval(self):
        service, client = self._make_create_service()
        with (
            patch.object(
                service, "_run_db",
                side_effect=lambda function, **kwargs: (
                    function() if kwargs.get("mutation") else None
                ),
            ),
            patch.object(
                service, "_memory_client",
                return_value=client,
            ) as make_client,
            patch.object(
                mcp_server.time, "monotonic",
                side_effect=[100.0, 109.9],
            ),
            self.assertLogs("so-mcp", level="WARNING") as logs,
        ):
            result = self._dispatch_create(service)

        self.assertEqual(result["data"]["job_id"], "job-1")
        make_client.assert_not_called()
        client.retrieve.assert_not_called()
        self.assertTrue(
            any("request deadline exhausted" in line for line in logs.output)
        )

    def test_create_enqueue_runs_as_db_mutation(self):
        service, client = self._make_create_service()
        calls = []
        with (
            patch.object(
                service, "_run_db",
                side_effect=self._run_db_and_enqueue(calls),
            ),
            patch.object(
                service, "_memory_client",
                return_value=client,
            ),
            patch.object(
                mcp_server.time, "monotonic",
                side_effect=[100.0, 101.0],
            ),
        ):
            result = self._dispatch_create(service)

        self.assertEqual(result["data"]["job_id"], "job-1")
        self.assertEqual(calls, [False, True])
        service.session_ops.enqueue.assert_called_once()

    def test_create_enqueue_indeterminate_timeout_is_not_reported_as_success(self):
        service, client = self._make_create_service()

        def run_db(function, *, mutation=False):
            if mutation:
                raise mcp_server._IndeterminateOperation(
                    "database mutation is still running after caller deadline"
                )
            return None

        with (
            patch.object(service, "_run_db", side_effect=run_db),
            patch.object(service, "_memory_client", return_value=client),
            patch.object(
                mcp_server.time, "monotonic",
                side_effect=[100.0, 101.0],
            ),
        ):
            result = self._dispatch_create(service)

        self.assertEqual(result["error"]["code"], "INDETERMINATE")
        self.assertTrue(
            result["error"]["details"]["retry_with_same_idempotency_key"]
        )

    def test_create_bounds_six_large_memory_entries(self):
        entries = tuple(
            SimpleNamespace(
                work_item_id=WORK_ITEM_ID,
                content="x" * 8192,
            )
            for _ in range(6)
        )
        service, client = self._make_create_service(entries=entries)
        with (
            patch.object(
                service, "_run_db",
                side_effect=lambda function, **kwargs: (
                    function() if kwargs.get("mutation") else None
                ),
            ),
            patch.object(
                service, "_memory_client",
                return_value=client,
            ),
            patch.object(
                mcp_server.time, "monotonic",
                side_effect=[100.0, 101.0],
            ),
        ):
            result = self._dispatch_create(service)

        self.assertEqual(result["data"]["job_id"], "job-1")
        arguments = service.session_ops.enqueue.call_args.kwargs["arguments"]
        prompt = arguments["prompt"]
        self.assertLessEqual(
            len(prompt), mcp_server.MAX_CREATE_MEMORY_CONTEXT_CHARS
        )
        self.assertLess(len(prompt), 32768)
        self.assertIn("[Earlier memory context truncated.]", prompt)
        self.assertNotIn("INVALID_ARGUMENT", str(result))


if __name__ == "__main__":
    unittest.main()
