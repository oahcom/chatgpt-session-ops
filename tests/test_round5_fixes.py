import os
import sys
import time
import unittest
import uuid
import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

from src.session_ops import authority, mcp_server, memory_adapter_client
from src.session_ops.capability import (
    CapabilityAuthoritySnapshot,
    CapabilityError,
    issue_capability,
    verify_capability,
)
from src.session_ops.mcp_auth import AuthContext


KEY = bytes(range(32))
WORK_ITEM_ID = "wi_" + str(uuid.uuid4())
IDEMPOTENCY_KEY = str(uuid.uuid4())
SIGNER = lambda **kwargs: issue_capability(kwargs["snapshot"], KEY, ttl_seconds=kwargs["ttl_seconds"])


class Round5FixTests(unittest.TestCase):
    def test_request_deadline_exceeds_database_deadline(self):
        self.assertGreaterEqual(
            mcp_server.DB_DEADLINE_SECONDS,
            authority.DB_TIMEOUT_SECONDS,
        )
        self.assertGreater(
            mcp_server.REQUEST_DEADLINE_SECONDS,
            mcp_server.DB_DEADLINE_SECONDS
            + mcp_server.DB_OUTER_HEADROOM_SECONDS,
        )
        self.assertGreater(
            mcp_server.REQUEST_DEADLINE_SECONDS,
            mcp_server.DB_DEADLINE_SECONDS,
        )
        self.assertEqual(mcp_server.REQUEST_DEADLINE_SECONDS, 32.0)
        self.assertEqual(mcp_server.DB_DEADLINE_SECONDS, 30.0)

    def test_run_db_clamps_mutation_timeout_to_active_request_deadline(self):
        future = Mock()
        future.cancel.return_value = False
        future.done.return_value = False
        future.result.side_effect = mcp_server.FutureTimeout()
        slots = Mock()
        slots.acquire.return_value = True

        token = mcp_server._ACTIVE_REQUEST_DEADLINE.set(112.0)
        try:
            with (
                patch.object(mcp_server.time, "monotonic", return_value=105.0),
                patch.object(mcp_server, "_DB_SLOTS", slots),
                patch.object(mcp_server._DB_EXECUTOR, "submit", return_value=future),
            ):
                with self.assertRaises(mcp_server._IndeterminateOperation):
                    mcp_server.MCPToolService._run_db(
                        lambda: None, mutation=True
                    )
        finally:
            mcp_server._ACTIVE_REQUEST_DEADLINE.reset(token)

        future.result.assert_called_once_with(timeout=6.5)
        future.add_done_callback.assert_called_once()

    def test_dispatch_preserves_outer_deadline_after_executor_queue_delay(self):
        service = mcp_server.MCPToolService.__new__(
            mcp_server.MCPToolService
        )
        service.store = SimpleNamespace(
            create_work_item=Mock()
        )
        future = Mock()
        future.cancel.return_value = False
        future.done.return_value = False
        future.result.side_effect = mcp_server.FutureTimeout()
        slots = Mock()
        slots.acquire.return_value = True
        request_deadline = 100.0 + mcp_server.REQUEST_DEADLINE_SECONDS

        with (
            patch.object(mcp_server.time, "monotonic", return_value=104.0),
            patch.object(mcp_server, "_DB_SLOTS", slots),
            patch.object(
                mcp_server._DB_EXECUTOR, "submit", return_value=future
            ),
        ):
            envelope = service.dispatch(
                "work_item.create",
                {"kind": "operational", "idempotency_key": IDEMPOTENCY_KEY},
                self._auth(),
                request_id="queued-request",
                request_deadline=request_deadline,
            )

        future.result.assert_called_once_with(timeout=27.5)
        future.cancel.assert_called_once()
        self.assertEqual(envelope["error"]["code"], "INDETERMINATE")
        self.assertTrue(
            envelope["error"]["details"]["retry_with_same_idempotency_key"]
        )
        self.assertEqual(envelope["meta"]["request_id"], "queued-request")
        future.add_done_callback.assert_called_once()

    def test_run_db_rejects_exhausted_request_budget_before_submit(self):
        slots = Mock()
        slots.acquire.return_value = True
        token = mcp_server._ACTIVE_REQUEST_DEADLINE.set(112.0)
        try:
            with (
                patch.object(mcp_server.time, "monotonic", return_value=112.0),
                patch.object(mcp_server, "_DB_SLOTS", slots),
                patch.object(mcp_server._DB_EXECUTOR, "submit") as submit,
            ):
                with self.assertRaises(mcp_server._DeadlineExceeded):
                    mcp_server.MCPToolService._run_db(
                        lambda: None, mutation=True
                    )
        finally:
            mcp_server._ACTIVE_REQUEST_DEADLINE.reset(token)

        submit.assert_not_called()
        slots.acquire.assert_not_called()

    def _make_create_service(self, *, capability_enabled=True):
        service = mcp_server.MCPToolService.__new__(
            mcp_server.MCPToolService
        )
        service.store = SimpleNamespace(
            database_path="round5-test.sqlite3"
        )
        service.session_ops = SimpleNamespace(
            database_path="round5-test.sqlite3",
            enqueue=Mock(return_value={"job_id": "job-1"}),
        )
        service.memory_adapter_command = ["fake-adapter"]
        service.memory_capability_enabled = capability_enabled
        service.memory_capability_key = KEY if capability_enabled else None
        service.memory_capability_signer = None
        service.events_store = None
        service.work_item_submit_enabled = False
        return service

    def _auth(self):
        principal = SimpleNamespace(
            principal_id="realm:worker",
            tenant_id="tenant-a",
        )
        return AuthContext(
            principal=principal,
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

    def _dispatch_create(self, service):
        return service.dispatch(
            "chatgpt.session.create",
            {
                "account": "auto",
                "work_item_id": WORK_ITEM_ID,
                "idempotency_key": IDEMPOTENCY_KEY,
            },
            self._auth(),
            request_id="round5-request",
        )

    def test_create_uses_memory_client_and_valid_capability_snapshot(self):
        service = self._make_create_service()
        prior = SimpleNamespace(entries=())
        client = Mock()
        client.retrieve.return_value = prior
        client.capability_enabled = True

        with (
            patch.object(
                service, "_run_db", side_effect=lambda function, **kwargs: None
            ),
            patch.object(
                service, "_memory_client", return_value=client
            ) as make_client,
            patch.object(
                mcp_server, "_project_job_submission",
                return_value={"job_id": "job-1"},
            ),
        ):
            result = self._dispatch_create(service)

        self.assertEqual(result["data"]["job_id"], "job-1")
        make_client.assert_called_once()
        timeout = make_client.call_args.args[0]
        self.assertGreater(timeout, 0)
        self.assertLessEqual(
            timeout, mcp_server.ADAPTER_DEADLINE_SECONDS
        )

        retrieve_kwargs = client.retrieve.call_args.kwargs
        snapshot = retrieve_kwargs["capability_snapshot"]
        self.assertIsInstance(snapshot, CapabilityAuthoritySnapshot)
        self.assertEqual(snapshot.principal_id, "realm:worker")
        self.assertEqual(snapshot.tenant_id, "tenant-a")
        self.assertEqual(snapshot.work_item_id, WORK_ITEM_ID)
        self.assertEqual(snapshot.session_id, IDEMPOTENCY_KEY)
        self.assertEqual(snapshot.scope, "read")
        self.assertIs(snapshot.session_link_active, False)
        self.assertIs(snapshot.pre_link_session_create, True)

        # Exercise the actual authority issuer and verifier, not merely
        # the snapshot's shape.
        capability = issue_capability(snapshot, KEY)
        verify_capability(capability, KEY)
        self.assertEqual(
            capability["work_item_ids"], [WORK_ITEM_ID]
        )
        self.assertEqual(
            capability["session_ids"], [IDEMPOTENCY_KEY]
        )
        self.assertEqual(
            capability["operations"], ["memory.retrieve"]
        )

    def test_issue_capability_pre_link_session_create_authorization_matrix(self):
        base = dict(
            principal_id="realm:worker",
            tenant_id="tenant-a",
            work_item_id=WORK_ITEM_ID,
            session_id=IDEMPOTENCY_KEY,
            scope="read",
        )

        capability = issue_capability(
            CapabilityAuthoritySnapshot(
                **base,
                session_link_active=False,
                pre_link_session_create=True,
            ),
            KEY,
        )
        verify_capability(capability, KEY)
        self.assertEqual(capability["operations"], ["memory.retrieve"])

        with self.assertRaises(CapabilityError) as write_error:
            issue_capability(
                CapabilityAuthoritySnapshot(
                    **{**base, "scope": "write"},
                    session_link_active=False,
                    pre_link_session_create=True,
                ),
                KEY,
            )
        self.assertEqual(write_error.exception.code, "CAPABILITY_OPERATION_DENIED")

        with self.assertRaises(CapabilityError) as both_error:
            issue_capability(
                CapabilityAuthoritySnapshot(
                    **base,
                    session_link_active=True,
                    pre_link_session_create=True,
                ),
                KEY,
            )
        self.assertEqual(both_error.exception.code, "CAPABILITY_SCOPE_DENIED")

        with self.assertRaises(CapabilityError) as neither_error:
            issue_capability(
                CapabilityAuthoritySnapshot(
                    **base,
                    session_link_active=False,
                    pre_link_session_create=False,
                ),
                KEY,
            )
        self.assertEqual(neither_error.exception.code, "CAPABILITY_SCOPE_DENIED")

    def test_memory_adapter_retrieve_signs_capability_on_wire(self):
        snapshot = CapabilityAuthoritySnapshot(
            principal_id="realm:worker",
            tenant_id="tenant-a",
            work_item_id=WORK_ITEM_ID,
            session_id=IDEMPOTENCY_KEY,
            scope="read",
            session_link_active=False,
            pre_link_session_create=True,
        )
        client = memory_adapter_client.MemoryAdapterClient(
            ["fake-adapter"],
            capability_key=KEY,
            capability_enabled=True,
        )
        captured_requests = []

        def fake_run(command, request_bytes, *args, **kwargs):
            request = json.loads(bytes(request_bytes).decode("utf-8"))
            captured_requests.append(request)
            response = {
                "contract_version": "0.1",
                "request_id": request["request_id"],
                "ok": True,
                "result": {"entries": []},
            }
            return (
                0,
                bytearray(
                    (json.dumps(response) + "\n").encode("utf-8")
                ),
                bytearray(),
                False,
                False,
                False,
            )

        with patch.object(
            memory_adapter_client,
            "_run_bounded_process",
            side_effect=fake_run,
        ):
            result = client.retrieve(
                work_item_id=WORK_ITEM_ID,
                query="context",
                capability_snapshot=snapshot,
            )

        self.assertEqual(result.entries, ())
        request = captured_requests[0]
        self.assertIn("capability", request)
        verify_capability(request["capability"], KEY)
        self.assertEqual(
            request["capability"]["session_ids"], [IDEMPOTENCY_KEY]
        )
        self.assertEqual(
            request["capability"]["operations"], ["memory.retrieve"]
        )

    def test_create_clamps_adapter_timeout_to_remaining_request_budget(self):
        service = self._make_create_service(capability_enabled=False)
        client = Mock()
        client.retrieve.return_value = SimpleNamespace(entries=())

        # Dispatch starts at 100; the adapter budget is calculated at 106.
        with (
            patch.object(
                service, "_run_db", side_effect=lambda function, **kwargs: None
            ),
            patch.object(
                service, "_memory_client", return_value=client
            ) as make_client,
            patch.object(
                mcp_server.time, "monotonic",
                side_effect=[100.0, 126.0],
            ),
            patch.object(
                mcp_server, "_project_job_submission",
                return_value={"job_id": "job-1"},
            ),
        ):
            self._dispatch_create(service)

        self.assertEqual(make_client.call_args.args[0], 4.0)
        self.assertIsNone(
            client.retrieve.call_args.kwargs["capability_snapshot"]
        )

    def test_create_skips_memory_retrieval_when_request_budget_exhausted(self):
        service = self._make_create_service(capability_enabled=True)

        with (
            patch.object(
                service, "_run_db", side_effect=lambda function, **kwargs: None
            ),
            patch.object(
                service, "_memory_client"
            ) as make_client,
            patch.object(
                mcp_server.time, "monotonic",
                side_effect=[100.0, 133.0],
            ),
            patch.object(
                mcp_server, "_project_job_submission",
                return_value={"job_id": "job-1"},
            ),
            self.assertLogs("so-mcp", level="WARNING") as logs,
        ):
            result = self._dispatch_create(service)

        self.assertEqual(result["data"]["job_id"], "job-1")
        make_client.assert_not_called()
        self.assertTrue(
            any("request deadline exhausted" in line
                for line in logs.output)
        )

    def test_gateway_worker_capability_precedence(self):
        cases = (
            ("false", False),
            ("0", False),
            ("", True),
            (None, True),
            ("true", True),
            ("1", True),
        )

        for env_value, expected in cases:
            with self.subTest(environment=env_value):
                with patch.dict(os.environ, {}, clear=False):
                    os.environ.pop(
                        "SO_MCP_MEMORY_CAPABILITY_ENABLED", None
                    )
                    if env_value is not None:
                        os.environ[
                            "SO_MCP_MEMORY_CAPABILITY_ENABLED"
                        ] = env_value

                    gateway = mcp_server.MCPToolService(
                        object(),
                        memory_capability_key=KEY,
                        memory_capability_enabled=None,
                    )

                    worker = memory_adapter_client.build_memory_adapter_client(
                        [sys.executable, "-c", "pass"],
                        capability_key=KEY,
                        capability_enabled=None,
                    )

                self.assertIs(
                    gateway.memory_capability_enabled, expected
                )
                self.assertIs(worker.capability_enabled, expected)

                if not expected:
                    self.assertIsNone(gateway.memory_capability_key)
                    self.assertIsNone(gateway.memory_capability_signer)
                    self.assertIsNone(worker.capability_key)
                    self.assertIsNone(worker.capability_signer)
                else:
                    self.assertEqual(gateway.memory_capability_key, KEY)
                    self.assertEqual(worker.capability_key, KEY)

    def test_explicit_false_overrides_injected_signing_material(self):
        gateway = mcp_server.MCPToolService(
            object(),
            memory_capability_key=KEY,
            memory_capability_enabled=False,
        )
        worker = memory_adapter_client.build_memory_adapter_client(
            [sys.executable, "-c", "pass"],
            capability_key=KEY,
            capability_enabled=False,
        )

        self.assertFalse(gateway.memory_capability_enabled)
        self.assertFalse(worker.capability_enabled)
        self.assertIsNone(gateway.memory_capability_key)
        self.assertIsNone(worker.capability_key)

    def test_injected_signer_enables_gateway_and_worker_capabilities(self):
        gateway = mcp_server.MCPToolService(
            object(),
            memory_capability_signer=SIGNER,
            memory_capability_enabled=None,
        )
        worker = memory_adapter_client.build_memory_adapter_client(
            [sys.executable, "-c", "pass"],
            capability_signer=SIGNER,
            capability_enabled=None,
        )

        self.assertTrue(gateway.memory_capability_enabled)
        self.assertIs(gateway.memory_capability_signer, SIGNER)
        self.assertTrue(worker.capability_enabled)
        self.assertIs(worker.capability_signer, SIGNER)

    def test_disabled_builder_does_not_pass_capability_kwargs_to_legacy_stub(self):
        class MinimalMemoryAdapterClient:
            def __init__(self, command, *, timeout_seconds=10.0):
                self.command = command
                self.timeout_seconds = timeout_seconds

        with patch.object(
            memory_adapter_client,
            "MemoryAdapterClient",
            MinimalMemoryAdapterClient,
        ):
            client = memory_adapter_client.build_memory_adapter_client(
                ["fake-adapter"],
                capability_key=KEY,
                capability_signer=SIGNER,
                capability_enabled=False,
            )

        self.assertEqual(client.command, ["fake-adapter"])
        self.assertEqual(client.timeout_seconds, 10.0)

    def test_invalid_environment_value_is_rejected_by_both(self):
        with patch.dict(os.environ, {
            "SO_MCP_MEMORY_CAPABILITY_ENABLED": "sometimes",
        }):
            with self.assertRaises(ValueError):
                mcp_server.MCPToolService(
                    object(), memory_capability_key=KEY
                )
            with self.assertRaises(ValueError):
                memory_adapter_client.build_memory_adapter_client(
                    [sys.executable, "-c", "pass"],
                    capability_key=KEY,
                )

    def test_explicit_true_without_signing_material_fails_closed(self):
        with patch.dict(os.environ, {
            "SO_MCP_MEMORY_CAPABILITY_ENABLED": "false",
            "SO_MCP_MEMORY_CAPABILITY_KEY": "",
            "SO_MCP_MEMORY_CAPABILITY_KEY_FILE": "",
        }):
            with self.assertRaises(ValueError):
                mcp_server.MCPToolService(
                    object(), memory_capability_enabled=True
                )
            with self.assertRaises(ValueError):
                memory_adapter_client.build_memory_adapter_client(
                    [sys.executable, "-c", "pass"],
                    capability_enabled=True,
                )


if __name__ == "__main__":
    unittest.main()
