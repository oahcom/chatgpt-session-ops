"""MA #29 controlled cross-session pilot using real SO HMAC verification."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.session_ops.capability import (  # noqa: E402
    CapabilityAuthoritySnapshot,
    CapabilityError,
    verify_capability,
)
from src.session_ops.mcp_server import MCPToolService  # noqa: E402
from src.session_ops.memory_adapter_client import (  # noqa: E402
    MemoryAdapterClient,
    MemoryAdapterError,
    MemoryProvenance,
)

KEY = b"ma29-test-key-0123456789abcdef-0000"
NOW = 1_900_000_000
FAKE_MA = r'''import json, os, sys, uuid
sys.path.insert(0, os.environ["SO_TEST_ROOT"])
from src.session_ops.capability import verify_capability, CapabilityError
raw = json.loads(sys.stdin.readline())
cap = raw.get("capability")
key = bytes.fromhex(os.environ["SO_TEST_KEY"])
request_id = raw["request_id"]
version = raw["contract_version"]
state = os.environ["SO_TEST_STATE"]
operation = raw["operation"]
payload = raw["payload"]
required = "memory.store" if operation == "store" else "memory.retrieve"
def emit(ok, value):
    if ok: out = {"contract_version":version,"request_id":request_id,"ok":True,"result":value}
    else: out = {"contract_version":version,"request_id":request_id,"ok":False,"error":{"code":value,"message":value,"retryable":False}}
    print(json.dumps(out))
if os.environ.get("SO_TEST_REQUIRE_CAP", "1") == "1" and cap is None:
    emit(False, "CAPABILITY_INVALID"); raise SystemExit
if cap is not None:
    try:
        verify_capability(cap, key, now=int(os.environ.get("SO_TEST_NOW", "1900000000")))
        if required not in cap["operations"]: raise ValueError("operation")
        if payload["work_item_id"] not in cap["work_item_ids"]: raise ValueError("work item")
        if payload.get("session_id") is not None and payload["session_id"] not in cap["session_ids"]: raise ValueError("session")
        if len(cap["session_ids"]) != 1: raise ValueError("session binding")
    except CapabilityError as e:
        emit(False, e.code); raise SystemExit
    except Exception:
        emit(False, "CAPABILITY_SCOPE_DENIED"); raise SystemExit
if operation == "store":
    try: entries = json.load(open(state))
    except Exception: entries = []
    entry = {"memory_id":"mem_"+str(uuid.uuid4()),"work_item_id":payload["work_item_id"],"session_id":payload["session_id"],"content":payload["content"],"provenance":payload["provenance"],"created_at":"2026-12-02T00:00:00Z","score":1.0}
    entries.append(entry); json.dump(entries, open(state,"w"))
    emit(True,{"memory_id":entry["memory_id"]})
elif operation == "retrieve":
    try: entries = json.load(open(state))
    except Exception: entries = []
    found = [e for e in entries if e["work_item_id"] == payload["work_item_id"] and payload["query"] in e["content"]]
    emit(True,{"entries":found})
elif operation == "get_store_status":
    emit(True,{"status":"NOT_FOUND"})
'''

class CapabilityPilotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = str(Path(self.tmp.name) / "ma.json")
        self.script = Path(self.tmp.name) / "fake_ma.py"
        self.script.write_text(FAKE_MA, encoding="utf-8")
        self.env = dict(os.environ, SO_TEST_ROOT=str(ROOT), SO_TEST_KEY=KEY.hex(), SO_TEST_STATE=self.state, SO_TEST_REQUIRE_CAP="1", SO_TEST_NOW=str(int(time.time())))
        self.wi = "wi_" + str(uuid.uuid4())
        self.client = MemoryAdapterClient([sys.executable, str(self.script)], contract_version="0.2", capability_key=KEY)

    def tearDown(self):
        self.tmp.cleanup()

    def snapshot(self, session, scope="write", work_item=None):
        return CapabilityAuthoritySnapshot("realm:worker", "tenant-a", work_item or self.wi, session, scope, True)

    def call(self, client, method, **kwargs):
        old = os.environ.copy(); os.environ.update(self.env)
        try: return method(**kwargs)
        finally:
            os.environ.clear(); os.environ.update(old)

    def test_session_a_store_session_b_retrieve_same_work_item(self):
        self.call(self.client, self.client.store, work_item_id=self.wi, session_id="session-A", content="typed memory from A", provenance=MemoryProvenance("execution_result", "A", "2026-12-02T00:00:00Z"), capability_snapshot=self.snapshot("session-A"))
        reader = MemoryAdapterClient([sys.executable, str(self.script)], contract_version="0.2", capability_key=KEY)
        result = self.call(reader, reader.retrieve, work_item_id=self.wi, session_id="session-B", query="typed memory", capability_snapshot=self.snapshot("session-B", "read"), cross_session=True)
        self.assertEqual(len(result.entries), 1)
        self.assertEqual(result.entries[0].session_id, "session-A")

    def test_wrong_work_item_snapshot_is_rejected_before_adapter(self):
        with self.assertRaises(MemoryAdapterError) as caught:
            self.call(self.client, self.client.store, work_item_id=self.wi, session_id="session-A", content="x", provenance=MemoryProvenance("execution_result", "A", "2026-12-02T00:00:00Z"), capability_snapshot=self.snapshot("session-A", work_item="wi_"+str(uuid.uuid4())))
        self.assertEqual(caught.exception.code, "CAPABILITY_SCOPE_DENIED", str(caught.exception))

    def test_missing_capability_is_rejected_by_require_mode(self):
        legacy = MemoryAdapterClient([sys.executable, str(self.script)], contract_version="0.2")
        with self.assertRaises(MemoryAdapterError) as caught:
            self.call(legacy, legacy.retrieve, work_item_id=self.wi, session_id="session-B", query="typed memory")
        self.assertEqual(caught.exception.code, "CAPABILITY_INVALID", str(caught.exception))

    def test_expired_capability_is_rejected_in_require_mode(self):
        from src.session_ops.capability import issue_capability
        expired = issue_capability(self.snapshot("session-B", "read"), KEY, now=int(time.time())-400, ttl_seconds=300)
        client = MemoryAdapterClient(
            [sys.executable, str(self.script)], contract_version="0.2",
            capability_signer=lambda **_kwargs: expired,
        )
        with self.assertRaises(MemoryAdapterError) as caught:
            self.call(client, client.retrieve, work_item_id=self.wi, session_id="session-B", query="x", capability_snapshot=self.snapshot("session-B", "read"))
        self.assertEqual(caught.exception.code, "CAPABILITY_EXPIRED")

    def test_expired_capability_is_rejected_by_real_verifier(self):
        from src.session_ops.capability import issue_capability
        cap = issue_capability(self.snapshot("session-B", "read"), KEY, now=NOW-400, ttl_seconds=300)
        with self.assertRaises(CapabilityError) as caught:
            verify_capability(cap, KEY, now=NOW)
        self.assertEqual(caught.exception.code, "CAPABILITY_EXPIRED")

    def test_snapshot_provider_automatically_binds_operation_scope(self):
        client = MemoryAdapterClient(
            [sys.executable, str(self.script)], contract_version="0.2",
            capability_key=KEY,
            capability_snapshot_provider=lambda **kw: self.snapshot(
                kw["session_id"], "read" if kw["operation"] == "memory.retrieve" else "write"
            ),
        )
        result = self.call(
            client, client.retrieve, work_item_id=self.wi,
            session_id="session-B", query="no match",
        )
        self.assertEqual(result.entries, ())

    def test_explicit_capability_enable_requires_signer_or_key(self):
        with self.assertRaises(ValueError):
            MemoryAdapterClient([sys.executable, str(self.script)], capability_enabled=True)

    def test_enabled_client_without_authority_snapshot_fails_before_adapter(self):
        with self.assertRaises(MemoryAdapterError) as caught:
            self.client.retrieve(
                work_item_id=self.wi, session_id="session-B", query="x"
            )
        self.assertEqual(caught.exception.code, "CAPABILITY_SCOPE_DENIED")

    def test_spawn_depth_boundary_is_fail_closed(self):
        with self.assertRaises(MemoryAdapterError) as caught:
            self.client.retrieve(work_item_id=self.wi, session_id="session-B", query="x", capability_snapshot=self.snapshot("session-B", "read"), current_spawn_depth=1)
        self.assertEqual(caught.exception.code, "CAPABILITY_DEPTH_EXCEEDED")

    def test_mcp_session_context_exposes_cross_session_entry_only_under_capability(self):
        entry = SimpleNamespace(
            memory_id="mem-from-A", work_item_id=self.wi,
            session_id="session-A", content="typed memory from A",
            provenance={"source_type": "execution_result"},
            created_at="2026-12-02T00:00:00Z", score=0.99,
        )
        class LinkStore:
            def get_active_link(_self, principal, session_id):
                return SimpleNamespace(
                    link_id="link-B", session_id=session_id,
                    work_item_id=self.wi,
                )
        class FakeClient:
            def __init__(_self, command, **kwargs):
                _self.kwargs = kwargs
            def retrieve(_self, **kwargs):
                self_capability = issue_from_snapshot(kwargs["capability_snapshot"])
                verify_capability(self_capability, KEY)
                if kwargs["capability_snapshot"].session_id != "session-B":
                    raise AssertionError("requester Session was not bound to capability")
                if kwargs.get("session_id") is not None:
                    raise AssertionError("cross-session retrieve must omit the Session filter")
                return SimpleNamespace(entries=(entry,))
        def issue_from_snapshot(snapshot):
            from src.session_ops.capability import issue_capability
            return issue_capability(snapshot, KEY)
        service = MCPToolService(
            LinkStore(), memory_adapter=[sys.executable, str(self.script)],
            memory_capability_key=KEY,
        )
        with patch("src.session_ops.memory_adapter_client.MemoryAdapterClient", FakeClient):
            result = service._session_context(
                principal=SimpleNamespace(principal_id="realm:worker", tenant_id="tenant-a"),
                session_id="session-B", query="typed memory", limit=5,
                started=__import__("time").monotonic(),
            )
        self.assertEqual(result["entries"][0]["session_id"], "session-A")

    def test_mcp_capability_enablement_fails_closed_without_key(self):
        with self.assertRaises(ValueError):
            MCPToolService(object(), memory_capability_enabled=True)

    def test_mcp_environment_key_enables_capabilities(self):
        with patch.dict(os.environ, {
            "SO_MCP_MEMORY_CAPABILITY_ENABLED": "0",
            "SO_MCP_MEMORY_CAPABILITY_KEY": KEY.hex(),
            "SO_MCP_MEMORY_CAPABILITY_KEY_FILE": "",
        }):
            service = MCPToolService(object())

        self.assertFalse(service.memory_capability_enabled)
        self.assertIsNone(service.memory_capability_key)

        with patch.dict(os.environ, {
            "SO_MCP_MEMORY_CAPABILITY_ENABLED": "1",
            "SO_MCP_MEMORY_CAPABILITY_KEY": KEY.hex(),
            "SO_MCP_MEMORY_CAPABILITY_KEY_FILE": "",
        }):
            service = MCPToolService(object())

        self.assertTrue(service.memory_capability_enabled)
        self.assertEqual(service.memory_capability_key, KEY)

    def test_mcp_key_configuration_enables_capabilities(self):
        service = MCPToolService(
            object(), memory_adapter=[sys.executable, str(self.script)],
            memory_capability_key=KEY,
        )
        self.assertTrue(service.memory_capability_enabled)
        self.assertEqual(service.memory_capability_key, KEY)

    def test_get_store_status_uses_retrieve_capability(self):
        # The request reaches MA only with a retrieve-scoped signed envelope.
        result = self.call(self.client, self.client.get_store_status, work_item_id=self.wi, session_id="session-B", idempotency_key="idem-1", payload_digest="0"*64, capability_snapshot=self.snapshot("session-B", "read"))
        self.assertEqual(result.status, "NOT_FOUND")

if __name__ == "__main__":
    unittest.main()
