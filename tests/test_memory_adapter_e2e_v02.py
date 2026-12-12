"""v0.2 contract tests against the real MA memory-stdio executable."""
import hashlib
import json
import os
import random
import shlex
import sqlite3
import tempfile
import threading
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src.session_ops.memory_adapter_client import (
    MemoryAdapterClient, MemoryAdapterError, MemoryProvenance, _compute_payload_digest,
)
from scripts import chatgpt_send as _chatgpt_send_cli
from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient
from src.session_ops.capability import CapabilityAuthoritySnapshot

CAPABILITY_KEY = bytes(range(32))


def resolve_memory_stdio_binary() -> Path | None:
    command = os.environ.get('SO_MEMORY_ADAPTER_COMMAND', '').strip()
    if not command:
        return Path('/home/ubuntu/.cache/ma-target/debug/memory-stdio')
    try:
        parsed = json.loads(command)
        argv = parsed if isinstance(parsed, list) else shlex.split(command)
    except (json.JSONDecodeError, TypeError, ValueError):
        argv = shlex.split(command)
    if not argv or not isinstance(argv[0], str) or not argv[0]:
        return None
    return Path(argv[0])


BINARY = resolve_memory_stdio_binary()
REQUIRE = os.environ.get('SO_MEMORY_ADAPTER_REQUIRE_E2E') == '1'


def real_memory_stdio_available():
    try:
        return BINARY is not None and BINARY.is_file()
    except OSError:
        return False


@unittest.skipUnless(real_memory_stdio_available(), 'real memory-stdio binary unavailable')
class MemoryAdapterV02E2E(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='so-ma-v02-')
        os.chmod(self.tmp.name, 0o700)
        self.db = str(Path(self.tmp.name) / 'isolated.sqlite3')
        self.command = [str(BINARY), '--db', self.db]
        self.client = MemoryAdapterClient(self.command, timeout_seconds=20)
        self.wid = 'wi_' + str(uuid.uuid4())
        self.sid = 'session-' + str(uuid.uuid4())
        self.content = 'v02-e2e-' + str(uuid.uuid4())
        self.prov = MemoryProvenance('execution_result', 'e2e-test', '2026-11-30T12:00:00Z')
        self.key = 'e2e-key-' + str(uuid.uuid4())
        self.metadata = {"confidentiality_level": "public"}
        self.payload = {
            "work_item_id": self.wid,
            "session_id": self.sid,
            "content": self.content,
            "provenance": {
                "source_type": self.prov.source_type,
                "source_id": self.prov.source_id,
                "captured_at": self.prov.captured_at,
            },
            "metadata": self.metadata,
        }
        self.digest = _compute_payload_digest(
            content=self.content,
            metadata=self.metadata,
            provenance=self.prov,
            session_id=self.sid,
            work_item_id=self.wid,
        )

    def tearDown(self):
        self.tmp.cleanup()

    def store(self, **kw):
        args = dict(
            work_item_id=self.wid,
            session_id=self.sid,
            content=self.content,
            provenance=self.prov,
            metadata=self.metadata,
            idempotency_key=self.key,
            payload_digest=self.digest,
        )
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
                                 provenance=self.prov, metadata=self.metadata,
                                 idempotency_key=self.key, payload_digest=self.digest)
        self.assertEqual(first.memory_id, second.memory_id)

    def test_e2e_5_store_receipt_replay_and_scope_isolated(self):
        stored = self.store()
        self.assertEqual(self.store().memory_id, stored.memory_id)
        other = 'wi_' + str(uuid.uuid4())
        hidden = self.client.retrieve(work_item_id=other, query=self.content)
        self.assertFalse(any(e.content == self.content for e in hidden.entries))
        hidden_session = self.client.retrieve(work_item_id=self.wid, session_id='other-session',
                                              query=self.content)
        self.assertFalse(any(e.content == self.content for e in hidden_session.entries))
        changed = dict(self.payload, content=self.content + '-conflict')
        changed_digest = _compute_payload_digest(
            content=changed['content'], metadata=self.metadata, provenance=self.prov,
            session_id=self.sid, work_item_id=self.wid,
        )
        with self.assertRaises(MemoryAdapterError):
            self.store(content=changed['content'], payload_digest=changed_digest)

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
            self.assertTrue(real_memory_stdio_available(), str(BINARY))


@unittest.skipUnless(real_memory_stdio_available(), 'real memory-stdio binary unavailable')
class SessionHarvestMemoryE2E(unittest.TestCase):
    """Harvest store/retrieve against the real memory-stdio.

    Scope of the proof: SO signs a capability with the real key, the real
    adapter verifies it, and a non-public harvest is read back through
    ``cross_session=True``. The authority snapshot passed to the client is
    built by this test, so this suite does not exercise the production
    SessionLink -> snapshot resolution in ``mcp_server``.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='so-harvest-e2e-')
        os.chmod(self.tmp.name, 0o700)
        self.contract_version = patch.dict(
            os.environ, {'SO_MCP_MEMORY_CONTRACT_VERSION': '0.2'}
        )
        self.contract_version.start()
        self.addCleanup(self.contract_version.stop)
        root = Path(self.tmp.name)
        self.so_db, self.ma_db = root / 'so.sqlite3', root / 'ma.sqlite3'
        self.key_file = root / 'cap.key'
        self.key_file.write_bytes(CAPABILITY_KEY)
        self.key_file.chmod(0o600)
        self.command = [
            str(BINARY), '--db', str(self.ma_db),
            '--capability-key-file', str(self.key_file),
        ]
        self.wid = 'wi_' + str(uuid.uuid4())
        self.sid, self.tenant, self.principal = str(uuid.uuid4()), 'tenant-a', 'principal-a'
        self.content = 'harvest-e2e-' + str(uuid.uuid4())
        conn = sqlite3.connect(self.so_db)
        conn.executescript('''
          CREATE TABLE work_item_owners(work_item_id TEXT,tenant_id TEXT,owner_principal_id TEXT);
          CREATE TABLE chatgpt_session_owners(conversation_id TEXT,tenant_id TEXT,principal_id TEXT,account TEXT,created_at TEXT);
          CREATE TABLE session_links(link_id TEXT,session_id TEXT,work_item_id TEXT,unlinked_at TEXT);
          CREATE TABLE chatgpt_jobs(job_id TEXT PRIMARY KEY,tenant_id TEXT,principal_id TEXT,operation TEXT,status TEXT,phase TEXT,conversation_id TEXT,resolved_account TEXT,harvest_attempts INTEGER,base_asst_count INTEGER,result_json TEXT,completed_at TEXT,arguments_json TEXT,harvest_after TEXT);
          CREATE TABLE chatgpt_session_send_attempts(job_id TEXT PRIMARY KEY, state TEXT, updated_at TEXT);
          CREATE TABLE chatgpt_account_cooldowns(account TEXT PRIMARY KEY, cooldown_until TEXT, updated_at TEXT NOT NULL);
          CREATE TABLE chatgpt_memory_harvests(job_id TEXT PRIMARY KEY,work_item_id TEXT,session_id TEXT,idempotency_key TEXT UNIQUE,payload_digest TEXT,payload_json TEXT,status TEXT,memory_id TEXT,request_id TEXT,updated_at TEXT);
        ''')
        conn.execute('INSERT INTO work_item_owners VALUES(?,?,?)', (self.wid,self.tenant,self.principal))
        conn.execute('INSERT INTO chatgpt_session_owners VALUES(?,?,?,?,?)', (self.sid,self.tenant,self.principal,'acct1','now'))
        conn.execute('INSERT INTO session_links VALUES(?,?,?,NULL)', ('link-'+str(uuid.uuid4()),self.sid,self.wid))
        conn.commit(); conn.close(); self.so_db.chmod(0o600)

    def tearDown(self):
        self.tmp.cleanup()

    def client(self):
        client = ChatGPTDirectClient.__new__(ChatGPTDirectClient)
        client.database_path = self.so_db
        client._db_lock = threading.RLock()
        client.memory_adapter_command = self.command

        # Real SO capability issuance for harvest and reconciliation.
        client.memory_capability_key = CAPABILITY_KEY
        client.memory_capability_signer = None
        client.memory_capability_enabled = True

        client._locks_guard = threading.Lock()
        client._harvest_rate_limit_lock = threading.Lock()
        client._harvest_get_locks = {}
        client._harvest_account_cooldowns = {}
        client._harvest_account_last_get = {}
        client._harvest_account_429_strikes = {}
        client._harvest_account_429_generations = {}
        client._harvest_account_min_interval_seconds = 0.0
        client._harvest_initial_delay_seconds = 0.0
        client._jitter_fn = random.uniform
        raw = json.dumps({
            "mapping": {
                "user-1": {
                    "id": "user-1",
                    "parent": None,
                    "children": ["assistant-1"],
                    "message": {
                        "id": "user-1",
                        "author": {"role": "user"},
                        "content": {"parts": ["e2e prompt"]},
                    },
                },
                "assistant-1": {
                    "id": "assistant-1",
                    "parent": "user-1",
                    "children": [],
                    "message": {
                        "id": "assistant-1",
                        "author": {"role": "assistant"},
                        "status": "finished_successfully",
                        "end_turn": True,
                        "recipient": "all",
                        "content": {"parts": [self.content]},
                        "create_time": 1.0,
                    },
                },
            },
            "current_node": "assistant-1",
        })
        api = SimpleNamespace(live_tail_once=lambda *a, **k: (None, raw, 200, None))
        client._cli = SimpleNamespace(
            ChatGPTAPI=lambda **k: api,
            _scan_mapping=_chatgpt_send_cli._scan_mapping,
            _split_parts=_chatgpt_send_cli._split_parts,
            _assistant_text=_chatgpt_send_cli._assistant_text,
            _as_ctime=_chatgpt_send_cli._as_ctime,
            parse_utc_epoch=_chatgpt_send_cli.parse_utc_epoch,
        )
        client.events_store = None
        client._notify_job_waiters = lambda: None
        return client

    def retrieve_harvest_with_cross_session_capability(self):
        def snapshot_provider(
            *,
            work_item_id,
            session_id,
            operation,
            current_spawn_depth,
        ):
            if operation not in (
                "memory.retrieve",
                "memory.retrieve_cross_session",
            ):
                raise AssertionError(
                    "unexpected capability operation %r" % (operation,)
                )
            if current_spawn_depth != 0:
                raise AssertionError("unexpected capability spawn depth")

            return CapabilityAuthoritySnapshot(
                principal_id=self.principal,
                tenant_id=self.tenant,
                work_item_id=work_item_id,
                session_id=session_id,
                scope="read",
                session_link_active=True,
            )

        reader = MemoryAdapterClient(
            self.command,
            contract_version="0.2",
            capability_key=CAPABILITY_KEY,
            capability_snapshot_provider=snapshot_provider,
        )
        return reader.retrieve(
            work_item_id=self.wid,
            session_id=self.sid,
            query=self.content,
            cross_session=True,
        )

    def job(self, *, owner_tenant=None, session_tenant=None, work_item_id=None, bind_work_item_arg=True):
        conn = sqlite3.connect(self.so_db)
        conn.execute('UPDATE work_item_owners SET tenant_id=?', (owner_tenant or self.tenant,))
        conn.execute('UPDATE chatgpt_session_owners SET tenant_id=?', (session_tenant or self.tenant,))
        jid = 'job-' + str(uuid.uuid4())
        conn.execute('INSERT INTO chatgpt_jobs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (jid,self.tenant,self.principal,'session.send','running','harvesting',self.sid,
             'acct1',0,0,None,None,json.dumps(
                 {'work_item_id':work_item_id or self.wid} if bind_work_item_arg else {}),None))
        conn.commit(); conn.row_factory = sqlite3.Row
        row = conn.execute('SELECT * FROM chatgpt_jobs WHERE job_id=?',(jid,)).fetchone()
        conn.close(); return jid,row

    def test_so_ma_f02_a_real_harvest_persists_and_cross_session_retrieves(self):
        client = self.client(); jid,row = self.job(bind_work_item_arg=False)
        ChatGPTDirectClient._harvest_one(client,row)
        with client._connect() as conn:
            job = conn.execute('SELECT status FROM chatgpt_jobs WHERE job_id=?',(jid,)).fetchone()
            memory = conn.execute('SELECT status,memory_id FROM chatgpt_memory_harvests WHERE job_id=?',(jid,)).fetchone()
        self.assertEqual(job['status'],'succeeded')
        self.assertEqual(memory['status'],'PERSISTED')
        self.assertTrue(memory['memory_id'])

        result = self.retrieve_harvest_with_cross_session_capability()

        self.assertTrue(
            any(
                entry.content == self.content
                and entry.work_item_id == self.wid
                and entry.session_id == self.sid
                for entry in result.entries
            ),
            "signed cross-session retrieve must expose the private harvest",
        )

    def test_so_ma_f02_b_lost_store_response_reconciles_without_duplicate(self):
        client = self.client()
        jid, row = self.job()

        real_store = MemoryAdapterClient.store

        def lost_response(**kwargs):
            # Simulate a successful real MA commit followed by a lost response.
            # This client also signs the real store capability.
            retry_client = MemoryAdapterClient(
                self.command,
                contract_version="0.2",
                capability_key=CAPABILITY_KEY,
            )
            real_store(retry_client, **kwargs)
            raise MemoryAdapterError(
                "ADAPTER_TIMEOUT",
                kwargs.get("request_id"),
                "response lost after MA commit",
            )

        with patch.object(
            MemoryAdapterClient,
            "store",
            side_effect=lost_response,
        ):
            ChatGPTDirectClient._harvest_one(client, row)

        with client._connect() as conn:
            job = conn.execute(
                "SELECT status FROM chatgpt_jobs WHERE job_id=?",
                (jid,),
            ).fetchone()
            state = conn.execute(
                "SELECT status FROM chatgpt_memory_harvests WHERE job_id=?",
                (jid,),
            ).fetchone()

        self.assertEqual(job["status"], "succeeded")
        self.assertEqual(state["status"], "OUTCOME_UNKNOWN")

        # Reconciliation uses the real SO key and re-derives its write
        # snapshot from the current active SessionLink.
        self.assertEqual(
            ChatGPTDirectClient.reconcile_memory_harvests(client),
            1,
        )

        with client._connect() as conn:
            state = conn.execute(
                "SELECT status,memory_id FROM chatgpt_memory_harvests WHERE job_id=?",
                (jid,),
            ).fetchone()

        self.assertEqual(state["status"], "PERSISTED")
        self.assertTrue(state["memory_id"])

        found = self.retrieve_harvest_with_cross_session_capability()

        matching = [
            entry for entry in found.entries
            if entry.content == self.content
            and entry.work_item_id == self.wid
            and entry.session_id == self.sid
        ]
        self.assertEqual(
            len(matching),
            1,
            "reconciliation must not create a duplicate harvest entry",
        )

    def test_so_ma_f02_c_scope_mismatch_fails_closed_without_failing_job(self):
        client = self.client()
        cases = (('tenant-other',None,None),(None,'tenant-other',None),
                 (None,None,'wi_' + str(uuid.uuid4())))
        for owner_tenant, session_tenant, work_item_id in cases:
            jid,row = self.job(owner_tenant=owner_tenant, session_tenant=session_tenant,
                               work_item_id=work_item_id)
            ChatGPTDirectClient._harvest_one(client,row)
            with client._connect() as conn:
                job = conn.execute('SELECT status FROM chatgpt_jobs WHERE job_id=?',(jid,)).fetchone()
                harvest = conn.execute('SELECT status FROM chatgpt_memory_harvests WHERE job_id=?',(jid,)).fetchone()
            self.assertEqual(job['status'],'succeeded')
            self.assertIsNone(harvest)
        found = MemoryAdapterClient(self.command).retrieve(work_item_id=self.wid, query=self.content)
        self.assertFalse(any(e.content == self.content for e in found.entries))
