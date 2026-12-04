"""Behavioral regression tests for Round 7 cross-session retrieve support."""
from __future__ import annotations

import json
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import Mock, patch

from src.session_ops import mcp_server, memory_adapter_client
from src.session_ops.capability import (
    CapabilityAuthoritySnapshot,
    verify_capability,
)
from src.session_ops.mcp_auth import AuthContext
from src.session_ops.memory_adapter_client import (
    MemoryAdapterClient,
    MemoryAdapterError,
)

KEY = bytes(range(32))
WORK_ITEM_ID = "wi_" + str(uuid.uuid4())
IDEMPOTENCY_KEY = str(uuid.uuid4())


class Round7FixTests(unittest.TestCase):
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

    def test_retrieve_cross_session_wire_payload_and_backward_compatibility(self):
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
                session_id=IDEMPOTENCY_KEY,
                query="context",
                capability_snapshot=snapshot,
                cross_session=True,
            )
            client.retrieve(
                work_item_id=WORK_ITEM_ID,
                session_id=IDEMPOTENCY_KEY,
                query="context",
                capability_snapshot=snapshot,
            )

        self.assertEqual(len(requests), 2)

        cross_session_payload = requests[0]["payload"]
        self.assertIs(cross_session_payload["cross_session"], True)
        self.assertEqual(
            cross_session_payload["session_id"],
            IDEMPOTENCY_KEY,
        )
        self.assertEqual(
            cross_session_payload["work_item_id"],
            WORK_ITEM_ID,
        )
        verify_capability(requests[0]["capability"], KEY)
        self.assertEqual(
            requests[0]["capability"]["session_ids"],
            [IDEMPOTENCY_KEY],
        )

        default_payload = requests[1]["payload"]
        self.assertNotIn("cross_session", default_payload)
        self.assertEqual(
            default_payload["session_id"],
            IDEMPOTENCY_KEY,
        )

    def test_retrieve_rejects_non_boolean_cross_session_before_process(self):
        client = MemoryAdapterClient(["fake-adapter"])

        for invalid_value in (1, "true", None):
            with self.subTest(cross_session=invalid_value):
                with patch.object(
                    memory_adapter_client,
                    "_run_bounded_process",
                ) as run_adapter:
                    with self.assertRaises(
                        MemoryAdapterError
                    ) as caught:
                        client.retrieve(
                            work_item_id=WORK_ITEM_ID,
                            query="context",
                            cross_session=invalid_value,
                        )

                self.assertEqual(
                    caught.exception.code,
                    "INVALID_REQUEST",
                )
                self.assertEqual(
                    caught.exception.message,
                    "cross_session must be a boolean",
                )
                run_adapter.assert_not_called()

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

    def _make_create_service(self, *, capability_enabled=True):
        service = mcp_server.MCPToolService.__new__(
            mcp_server.MCPToolService
        )
        service.store = SimpleNamespace(
            database_path="round7-test.sqlite3"
        )
        service.session_ops = SimpleNamespace(
            database_path="round7-test.sqlite3",
            enqueue=Mock(return_value={
                "job_id": "job-1",
                "status": "queued",
                "created_at": "2026-12-04T00:00:00Z",
            }),
        )
        service.memory_adapter_command = ["fake-adapter"]
        service.memory_capability_enabled = capability_enabled
        service.memory_capability_key = (
            KEY if capability_enabled else None
        )
        service.memory_capability_signer = None
        service.events_store = None
        service.work_item_submit_enabled = False

        client = Mock()
        client.retrieve.return_value = SimpleNamespace(entries=())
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
            request_id="round7-request",
        )

    def _run_db_and_enqueue(self, calls):
        def run(function, *, mutation=False):
            calls.append(mutation)
            if mutation:
                return function()
            return None

        return run

    def test_session_create_passes_cross_session_and_pre_link_session_id(self):
        for capability_enabled in (True, False):
            with self.subTest(
                memory_capability_enabled=capability_enabled
            ):
                service, client = self._make_create_service(
                    capability_enabled=capability_enabled
                )
                calls = []

                with (
                    patch.object(
                        service,
                        "_run_db",
                        side_effect=self._run_db_and_enqueue(calls),
                    ),
                    patch.object(
                        service,
                        "_memory_client",
                        return_value=client,
                    ),
                    patch.object(
                        mcp_server.time,
                        "monotonic",
                        side_effect=[100.0, 101.0],
                    ),
                ):
                    result = self._dispatch_create(service)

                self.assertEqual(
                    result["data"]["job_id"],
                    "job-1",
                )
                kwargs = client.retrieve.call_args.kwargs

                if capability_enabled:
                    self.assertIs(kwargs["cross_session"], True)
                    self.assertEqual(
                        kwargs["session_id"],
                        IDEMPOTENCY_KEY,
                    )
                    self.assertEqual(
                        kwargs["capability_snapshot"].session_id,
                        IDEMPOTENCY_KEY,
                    )
                else:
                    self.assertNotIn("cross_session", kwargs)

                self.assertEqual(calls, [False, True])

    def _make_context_service(self, *, capability_enabled):
        service = mcp_server.MCPToolService.__new__(
            mcp_server.MCPToolService
        )
        link = SimpleNamespace(
            link_id="link-1",
            work_item_id=WORK_ITEM_ID,
            session_id=IDEMPOTENCY_KEY,
        )
        service.store = SimpleNamespace(
            get_active_link=Mock(return_value=link)
        )
        service.memory_adapter_command = ["fake-adapter"]
        service.memory_capability_enabled = capability_enabled
        service.memory_capability_key = (
            KEY if capability_enabled else None
        )
        service.memory_capability_signer = None

        client = Mock()
        client.retrieve.return_value = SimpleNamespace(entries=())
        return service, client, link

    def test_session_context_passes_cross_session_when_enabled(self):
        service, client, link = self._make_context_service(
            capability_enabled=True
        )
        snapshot = self._snapshot()

        with (
            patch.object(
                service,
                "_run_db",
                return_value=link,
            ),
            patch.object(
                service,
                "_memory_client",
                return_value=client,
            ),
            patch.object(
                service,
                "_memory_capability_snapshot",
                return_value=snapshot,
            ),
            patch.object(
                mcp_server.time,
                "monotonic",
                return_value=100.0,
            ),
        ):
            service._session_context(
                principal=SimpleNamespace(
                    principal_id="realm:worker",
                    tenant_id="tenant-a",
                ),
                session_id=IDEMPOTENCY_KEY,
                query="context",
                limit=5,
                started=100.0,
            )

        kwargs = client.retrieve.call_args.kwargs
        self.assertIs(kwargs["cross_session"], True)
        self.assertEqual(
            kwargs["capability_snapshot"],
            snapshot,
        )

    def test_session_context_omits_cross_session_when_disabled(self):
        service, client, link = self._make_context_service(
            capability_enabled=False
        )

        with (
            patch.object(
                service,
                "_run_db",
                return_value=link,
            ),
            patch.object(
                service,
                "_memory_client",
                return_value=client,
            ),
            patch.object(
                service,
                "_memory_capability_snapshot",
                return_value=None,
            ),
            patch.object(
                mcp_server.time,
                "monotonic",
                return_value=100.0,
            ),
        ):
            service._session_context(
                principal=SimpleNamespace(
                    principal_id="realm:worker",
                    tenant_id="tenant-a",
                ),
                session_id=IDEMPOTENCY_KEY,
                query="context",
                limit=5,
                started=100.0,
            )

        kwargs = client.retrieve.call_args.kwargs
        self.assertNotIn("cross_session", kwargs)
        self.assertNotIn("capability_snapshot", kwargs)


if __name__ == "__main__":
    unittest.main()
