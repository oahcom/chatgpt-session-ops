import os
import sys
import time
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import Mock, patch

from src.session_ops import authority, mcp_server, memory_adapter_client
from src.session_ops.capability import (
    CapabilityAuthoritySnapshot,
    issue_capability,
    verify_capability,
)
from src.session_ops.mcp_auth import AuthContext


KEY = bytes(range(32))
WORK_ITEM_ID = "wi_" + str(uuid.uuid4())
IDEMPOTENCY_KEY = str(uuid.uuid4())


class Round5FixTests(unittest.TestCase):
    def test_request_deadline_exceeds_database_deadline(self):
        self.assertGreaterEqual(
            mcp_server.DB_DEADLINE_SECONDS,
            authority.DB_TIMEOUT_SECONDS,
        )
        self.assertGreater(
            mcp_server.REQUEST_DEADLINE_SECONDS,
            mcp_server.DB_DEADLINE_SECONDS,
        )
        self.assertEqual(mcp_server.REQUEST_DEADLINE_SECONDS, 12.0)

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
        self.assertIs(snapshot.session_link_active, True)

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
                side_effect=[100.0, 106.0],
            ),
            patch.object(
                mcp_server, "_project_job_submission",
                return_value={"job_id": "job-1"},
            ),
        ):
            self._dispatch_create(service)

        self.assertEqual(make_client.call_args.args[0], 6.0)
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
                side_effect=[100.0, 113.0],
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
            (None, True),
            ("true", True),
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
