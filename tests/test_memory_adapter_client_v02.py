import importlib.util
import sys
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch


MODULE_PATH = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "session_ops"
    / "memory_adapter_client.py"
)

SPEC = importlib.util.spec_from_file_location(
    "memory_adapter_client_v02_under_test",
    MODULE_PATH,
)
if SPEC is None or SPEC.loader is None:
    raise ImportError(f"Cannot load module from {MODULE_PATH}")

client_module = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = client_module
SPEC.loader.exec_module(client_module)


class MemoryAdapterClientV02Tests(unittest.TestCase):
    def setUp(self):
        self.client = client_module.MemoryAdapterClient.__new__(
            client_module.MemoryAdapterClient
        )
        self.client.contract_version = "0.2"
        self.valid_work_item_id = f"wi_{uuid.uuid4()}"
        self.session_id = "session-ascii-001"
        self.provenance = client_module.MemoryProvenance(
            source_type="execution_result",
            source_id="run-001",
            captured_at="2026-11-30T10:00:00Z",
        )

    def test_contract_version_and_operation_sets(self):
        self.assertEqual(client_module.CONTRACT_VERSION_V02, "0.2")
        self.assertEqual(
            client_module.CLIENT_OPERATIONS_BY_VERSION["0.2"],
            frozenset({"store", "retrieve", "compile_context", "get_store_status"}),
        )
        self.assertEqual(
            client_module.CONTRACT_OPERATIONS_BY_VERSION["0.2"],
            frozenset(
                {"store", "retrieve", "compile_context", "get_store_status"}
            ),
        )

    def test_digest_vector_1_ascii(self):
        digest = client_module._compute_payload_digest(
            content="Deploy completed successfully.",
            metadata={"attempt": 1, "environment": "staging"},
            provenance=client_module.MemoryProvenance(
                source_type="execution_result",
                source_id="run-001",
                captured_at="2026-11-30T10:00:00Z",
            ),
            session_id="session-ascii-001",
            work_item_id="wi-001",
        )
        self.assertEqual(
            digest,
            "7a43a89b412497df045058a9f8dced8617514d63ad6580f06f9b350793a18aca",
        )

    def test_digest_vector_2_utf8(self):
        digest = client_module._compute_payload_digest(
            content="已完成跨仓同步与验证。",
            metadata={"说明": "确保 UTF-8 编码", "语言": "简体中文"},
            provenance=client_module.MemoryProvenance(
                source_type="user_instruction",
                source_id="指令-002",
                captured_at="2026-11-30T10:01:00Z",
            ),
            session_id="session-zh-002",
            work_item_id="wi-中文-002",
        )
        self.assertEqual(
            digest,
            "f7c4be01611aad49c59a8bb1234299ab04cfd4d364b56bf3f499735e80df0f23",
        )

    def test_digest_vector_3_nested_metadata(self):
        digest = client_module._compute_payload_digest(
            content="Nested metadata canonicalization test.",
            metadata={
                "checks": [
                    {"name": "digest", "passed": True},
                    {"name": "receipt", "passed": False},
                ],
                "labels": ["storage", "consistency", "v0.2"],
                "retry": {"count": 2, "enabled": True},
            },
            provenance=client_module.MemoryProvenance(
                source_type="external_reference",
                source_id="spec-003",
                captured_at="2026-11-30T10:02:00Z",
            ),
            session_id="session-nested-003",
            work_item_id="wi-nested-003",
        )
        self.assertEqual(
            digest,
            "8fdc0ffa0934e17daa81a074d0eb013e85e549183961bc56eb208f33c5eb1160",
        )

    def _call_store(self, *, idempotency_key=None, payload_digest=None):
        return self.client.store(
            content="Deploy completed successfully.",
            metadata={"attempt": 1, "environment": "staging"},
            provenance=self.provenance,
            session_id=self.session_id,
            work_item_id=self.valid_work_item_id,
            idempotency_key=idempotency_key,
            payload_digest=payload_digest,
        )

    def _assert_store_invalid(self, *, idempotency_key=None, payload_digest=None):
        with patch.object(self.client, "_invoke") as invoke:
            with self.assertRaises(client_module.MemoryAdapterError) as caught:
                self._call_store(
                    idempotency_key=idempotency_key,
                    payload_digest=payload_digest,
                )
        self.assertEqual(caught.exception.code, "INVALID_REQUEST")
        invoke.assert_not_called()

    def test_store_rejects_idempotency_key_without_digest(self):
        self._assert_store_invalid(idempotency_key="idem-001")

    def test_store_rejects_digest_without_idempotency_key(self):
        self._assert_store_invalid(
            payload_digest=(
                "7a43a89b412497df045058a9f8dced8617514d63ad6580f06f9b350793a18aca"
            )
        )

    def test_store_rejects_empty_idempotency_key(self):
        self._assert_store_invalid(
            idempotency_key="",
            payload_digest=(
                "7a43a89b412497df045058a9f8dced8617514d63ad6580f06f9b350793a18aca"
            ),
        )

    def test_store_rejects_non_lowercase_or_invalid_digest(self):
        invalid_digests = (
            "A" * 64,
            "a" * 63,
            "g" * 64,
            "a" * 63 + " ",
        )
        for digest in invalid_digests:
            with self.subTest(digest=digest):
                self._assert_store_invalid(
                    idempotency_key="idem-001",
                    payload_digest=digest,
                )

    def test_invoke_rejects_operation_not_in_client_allowlist(self):
        with self.assertRaises(client_module.MemoryAdapterError) as caught:
            self.client._invoke("unsupported_op", {}, "req-001")
        self.assertEqual(caught.exception.code, "UNSUPPORTED_VERSION")

    def test_get_store_status_persisted(self):
        response = {
            "status": "PERSISTED",
            "memory_id": "memory-001",
            "operation_type": "store",
            "payload_digest": (
                "7a43a89b412497df045058a9f8dced8617514d63ad6580f06f9b350793a18aca"
            ),
        }
        with patch.object(self.client, "_invoke", return_value=response):
            result = self.client.get_store_status(
                work_item_id=self.valid_work_item_id,
                session_id=self.session_id,
                idempotency_key="idem-001",
                payload_digest=response["payload_digest"],
            )

        self.assertIsInstance(result, client_module.StoreStatusResult)
        self.assertEqual(result.status, "PERSISTED")
        self.assertEqual(result.memory_id, "memory-001")
        self.assertEqual(result.operation_type, "store")
        self.assertEqual(result.payload_digest, response["payload_digest"])

    def test_get_store_status_not_found(self):
        response = {"status": "NOT_FOUND"}
        with patch.object(self.client, "_invoke", return_value=response):
            result = self.client.get_store_status(
                work_item_id=self.valid_work_item_id,
                session_id=self.session_id,
                idempotency_key="idem-001",
                payload_digest=(
                    "7a43a89b412497df045058a9f8dced8617514d63ad6580f06f9b350793a18aca"
                ),
            )

        self.assertIsInstance(result, client_module.StoreStatusResult)
        self.assertEqual(result.status, "NOT_FOUND")
        self.assertIsNone(result.memory_id)
        self.assertIsNone(result.operation_type)
        self.assertIsNone(result.payload_digest)

    def test_get_store_status_conflict_rejects_memory_id(self):
        response = {
            "status": "IDEMPOTENCY_CONFLICT",
            "memory_id": "must-not-be-exposed",
        }
        with patch.object(self.client, "_invoke", return_value=response):
            with self.assertRaises(client_module.MemoryAdapterError) as caught:
                self.client.get_store_status(
                    work_item_id=self.valid_work_item_id,
                    session_id=self.session_id,
                    idempotency_key="idem-001",
                    payload_digest=(
                        "7a43a89b412497df045058a9f8dced8617514d63ad6580f06f9b350793a18aca"
                    ),
                )

        self.assertEqual(caught.exception.code, "SERIALIZATION_ERROR")

    def test_get_store_status_persisted_rejects_mismatched_digest(self):
        digest = "a" * 64
        response = {
            "status": "PERSISTED",
            "memory_id": "memory-001",
            "operation_type": "store",
            "payload_digest": "b" * 64,
        }
        with patch.object(self.client, "_invoke", return_value=response):
            with self.assertRaises(client_module.MemoryAdapterError) as caught:
                self.client.get_store_status(
                    work_item_id=self.valid_work_item_id,
                    session_id=self.session_id,
                    idempotency_key="idem-001",
                    payload_digest=digest,
                )
        self.assertEqual(caught.exception.code, "SERIALIZATION_ERROR")

    def test_get_store_status_persisted_rejects_unexpected_operation_type(self):
        digest = "a" * 64
        response = {
            "status": "PERSISTED",
            "memory_id": "memory-001",
            "operation_type": "retrieve",
            "payload_digest": digest,
        }
        with patch.object(self.client, "_invoke", return_value=response):
            with self.assertRaises(client_module.MemoryAdapterError) as caught:
                self.client.get_store_status(
                    work_item_id=self.valid_work_item_id,
                    session_id=self.session_id,
                    idempotency_key="idem-001",
                    payload_digest=digest,
                )
        self.assertEqual(caught.exception.code, "SERIALIZATION_ERROR")


if __name__ == "__main__":
    unittest.main()
