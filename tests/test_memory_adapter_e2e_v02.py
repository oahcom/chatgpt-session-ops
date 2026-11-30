"""v0.2 contract tests against the real MA memory-stdio executable."""
import hashlib
import os
import tempfile
import threading
import unittest
import uuid
from pathlib import Path

from src.session_ops.memory_adapter_client import (
    MemoryAdapterClient, MemoryAdapterError, MemoryProvenance, _encode_json_bounded,
)

BINARY = Path('/home/ubuntu/.cache/ma-target/debug/memory-stdio')
REQUIRE = os.environ.get('SO_MEMORY_ADAPTER_REQUIRE_E2E') == '1'


@unittest.skipUnless(BINARY.is_file(), 'real memory-stdio binary unavailable')
class MemoryAdapterV02E2E(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='so-ma-v02-')
        self.db = str(Path(self.tmp.name) / 'isolated.sqlite3')
        self.command = [str(BINARY), '--db', self.db]
        self.client = MemoryAdapterClient(self.command, timeout_seconds=20)
        self.wid = 'wi_' + str(uuid.uuid4())
        self.sid = 'session-' + str(uuid.uuid4())
        self.content = 'v02-e2e-' + str(uuid.uuid4())
        self.prov = MemoryProvenance('execution_result', 'e2e-test', '2026-11-30T12:00:00Z')
        self.key = 'e2e-key-' + str(uuid.uuid4())
        self.payload = {'work_item_id': self.wid, 'session_id': self.sid, 'content': self.content,
                        'provenance': {'source_type': self.prov.source_type, 'source_id': self.prov.source_id,
                                       'captured_at': self.prov.captured_at}, 'metadata': {}}
        self.digest = hashlib.sha256(_encode_json_bounded(self.payload, 65536)).hexdigest()

    def tearDown(self):
        self.tmp.cleanup()

    def store(self, **kw):
        args = dict(work_item_id=self.wid, session_id=self.sid, content=self.content,
                    provenance=self.prov, idempotency_key=self.key, payload_digest=self.digest)
        args.update(kw)
        return self.client.store(**args)

    def test_e2e_1_cross_session_retrieve_by_work_item(self):
        self.store()
        result = self.client.retrieve(work_item_id=self.wid, query=self.content)
        self.assertTrue(any(e.content == self.content and e.session_id == self.sid for e in result.entries))

    def test_e2e_2_same_key_replay_returns_same_receipt(self):
        first, second = self.store(), self.store()
        self.assertEqual(first.memory_id, second.memory_id)

    def test_e2e_3_same_key_different_payload_is_rejected(self):
        self.store()
        with self.assertRaises(MemoryAdapterError):
            self.store(content=self.content + '-conflict')

    def test_e2e_4_receipt_survives_process_restart(self):
        first = self.store()
        restarted = MemoryAdapterClient(self.command, timeout_seconds=20)
        second = restarted.store(work_item_id=self.wid, session_id=self.sid, content=self.content,
                                 provenance=self.prov, idempotency_key=self.key, payload_digest=self.digest)
        self.assertEqual(first.memory_id, second.memory_id)

    def test_e2e_5_get_store_status_persisted_and_scope_isolated(self):
        stored = self.store()
        state = self.client.get_store_status(work_item_id=self.wid, session_id=self.sid,
                                             idempotency_key=self.key, payload_digest=self.digest)
        self.assertEqual(state.status, 'PERSISTED')
        self.assertEqual(state.memory_id, stored.memory_id)
        other = 'wi_' + str(uuid.uuid4())
        hidden = self.client.get_store_status(work_item_id=other, session_id=self.sid,
                                              idempotency_key=self.key, payload_digest=self.digest)
        self.assertEqual(hidden.status, 'NOT_FOUND')
        self.assertIsNone(hidden.memory_id)

    def test_e2e_6_concurrent_same_key_is_atomic(self):
        results, errors = [], []
        def write():
            for attempt in range(8):
                try:
                    results.append(self.store().memory_id)
                    return
                except MemoryAdapterError as exc:
                    # SQLite may transiently report BUSY while independent
                    # stdio processes contend; retry the identical key/payload.
                    if "database is locked" not in str(exc).lower() or attempt == 7:
                        errors.append(exc)
                        return
                    import time
                    time.sleep(0.1 * (attempt + 1))
        threads = [threading.Thread(target=write) for _ in range(6)]
        for thread in threads: thread.start()
        for thread in threads: thread.join(30)
        self.assertFalse(errors, errors)
        self.assertEqual(len(results), 6)
        self.assertEqual(len(set(results)), 1)

    def test_e2e_7_work_item_scope_does_not_cross(self):
        self.store()
        other = 'wi_' + str(uuid.uuid4())
        result = self.client.retrieve(work_item_id=other, query=self.content)
        self.assertFalse(any(e.content == self.content for e in result.entries))


class MemoryAdapterV02Gate(unittest.TestCase):
    def test_real_binary_is_present_when_e2e_is_required(self):
        if REQUIRE:
            self.assertTrue(BINARY.is_file(), str(BINARY))
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertFalse(errors, errors)
        self.assertEqual(len(results), 6)
        self.assertEqual(len(set(results)), 1)

    def test_e2e_7_work_item_scope_does_not_cross(self):
        self.store()
        other = 'wi_' + str(uuid.uuid4())
        result = self.client.retrieve(work_item_id=other, query=self.content)
        self.assertFalse(any(e.content == self.content for e in result.entries))


class MemoryAdapterV02Gate(unittest.TestCase):
    def test_real_binary_is_present_when_e2e_is_required(self):
        if REQUIRE:
            self.assertTrue(BINARY.is_file(), str(BINARY))
