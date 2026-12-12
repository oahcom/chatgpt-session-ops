from __future__ import annotations

import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src.session_ops.chatgpt_direct_client import (
    ChatGPTDirectClient,
    SessionOpsError,
)
from src.session_ops.direct_client_pkg.harvest_pacing_executor import (
    HarvestPacingExecutorMixin,
)
from src.session_ops.direct_client_pkg.snapshot_session_read import (
    SnapshotSessionReadMixin,
)
from tests.test_so_mcp_p2_speed import ClientTestCase


class _MemoryOnlyPacingStub(HarvestPacingExecutorMixin):
    def __init__(self) -> None:
        self._harvest_rate_limit_lock = threading.RLock()
        self._harvest_account_min_interval_seconds = 8.0


class _MissingTablePacingStub(HarvestPacingExecutorMixin):
    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self._db_lock = threading.RLock()
        self._harvest_rate_limit_lock = threading.RLock()
        self._harvest_account_min_interval_seconds = 8.0

    def _connect(self):
        conn = sqlite3.connect(self.db_path, timeout=5)
        conn.row_factory = sqlite3.Row
        return conn


class TestCrossProcessHarvestPacing(ClientTestCase):
    def _make_peer_client(
        self, db_path: Path, *, execution_mode: str = "all"
    ) -> ChatGPTDirectClient:
        root = db_path.parent
        rt_dir = root / f"rt-{execution_mode}-{time.monotonic_ns()}"
        rt_dir.mkdir(parents=True, exist_ok=True)
        acct_dir = root / "accounts"
        acct_dir.mkdir(parents=True, exist_ok=True)
        client = ChatGPTDirectClient(
            database_path=db_path,
            repository_root=root,
            accounts_dir=acct_dir,
            runtime_dir=rt_dir,
            execution_mode=execution_mode,
            enable_async_harvest=False,
        )
        client._active_accounts = lambda: ["acct1", "acct2"]
        return client

    def _seed_owner(
        self,
        client: ChatGPTDirectClient,
        *,
        conv_id: str,
        account: str = "acct1",
        tenant_id: str = "t1",
        principal_id: str = "p1",
    ) -> None:
        with client._db_lock, client._connect() as conn:
            conn.execute(
                "INSERT INTO chatgpt_session_owners(conversation_id, tenant_id, principal_id, account, created_at) "
                "VALUES(?,?,?,?,?)",
                (conv_id, tenant_id, principal_id, account, "2026-12-12T00:00:00Z"),
            )

    def test_cross_process_sqlite_pacing_shared_between_instances(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "shared.sqlite3"
            client_gateway = self._make_peer_client(db_path, execution_mode="gateway")
            client_worker = self._make_peer_client(db_path, execution_mode="worker")
            try:
                now = time.time()
                recorded = client_gateway._record_harvest_account_get("acct1", at_epoch=now)
                self.assertAlmostEqual(recorded, now, places=4)

                # client_worker has an empty in-memory dict, yet reads shared SQLite last_get_at
                self.assertEqual(client_worker._harvest_account_last_get, {})
                pacing_until = client_worker._get_harvest_pacing_until("acct1")
                self.assertAlmostEqual(pacing_until, now + 8.0, places=4)
                self.assertAlmostEqual(
                    client_worker._harvest_account_last_get["acct1"], now, places=4
                )

                # Older timestamp does not regress shared last_get_at
                kept = client_worker._record_harvest_account_get("acct1", at_epoch=now - 5.0)
                self.assertAlmostEqual(kept, now, places=4)
                self.assertAlmostEqual(
                    client_gateway._get_harvest_pacing_until("acct1"), now + 8.0, places=4
                )

                # Clearing removes DB state so a fresh instance sees 0.0
                client_gateway._clear_harvest_account_get("acct1")
                client_fresh = self._make_peer_client(db_path, execution_mode="gateway")
                try:
                    self.assertEqual(client_fresh._get_harvest_pacing_until("acct1"), 0.0)
                finally:
                    client_fresh.stop()
            finally:
                client_gateway.stop()
                client_worker.stop()

    def test_fallback_when_db_unconfigured_or_table_missing(self) -> None:
        mem_only = _MemoryOnlyPacingStub()
        mem_only._record_harvest_account_get("acct1", at_epoch=1000.0)
        self.assertEqual(mem_only._get_harvest_pacing_until("acct1"), 1008.0)

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "empty.sqlite3"
            missing_table = _MissingTablePacingStub(str(db_path))
            missing_table._record_harvest_account_get("acct1", at_epoch=2000.0)
            self.assertEqual(missing_table._get_harvest_pacing_until("acct1"), 2008.0)

    def test_snapshot_sessions_read_session_enforces_cross_process_pacing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "shared.sqlite3"
            conv_id = "00000000-0000-4000-8000-000000000101"

            client_a = self._make_peer_client(db_path, execution_mode="all")
            try:
                self._seed_owner(client_a, conv_id=conv_id, account="acct1")
                calls_a = []
                api_a = SimpleNamespace(
                    live_tail_once=lambda cid, timeout=None: (
                        calls_a.append(cid)
                        or (None, {"mapping": {"m1": {"id": "m1"}}}, 200, None)
                    )
                )
                with patch.object(client_a._cli, "ChatGPTAPI", return_value=api_a), \
                     patch.object(
                         client_a,
                         "_normalize_raw_conversation",
                         return_value=([{"message_id": "m1", "role": "assistant", "content": "ok"}], True),
                     ):
                    res = client_a.read_session(
                        principal_id="p1", tenant_id="t1", conversation_id=conv_id
                    )
                self.assertEqual(len(calls_a), 1)
                self.assertEqual(res["messages"][0]["content"], "ok")
            finally:
                client_a.stop()

            client_b = self._make_peer_client(db_path, execution_mode="all")
            try:
                # Remove cached snapshot so client_b would attempt an upstream GET if not paced
                with client_b._db_lock, client_b._connect() as conn:
                    conn.execute("DELETE FROM chatgpt_conversation_snapshots")

                calls_b = []
                api_b = SimpleNamespace(
                    live_tail_once=lambda cid, timeout=None: (
                        calls_b.append(cid)
                        or (None, {"mapping": {}}, 200, None)
                    )
                )
                with patch.object(client_b._cli, "ChatGPTAPI", return_value=api_b):
                    with self.assertRaises(SessionOpsError) as ctx:
                        client_b.read_session(
                            principal_id="p1", tenant_id="t1", conversation_id=conv_id
                        )
                self.assertEqual(ctx.exception.code, "RESOURCE_EXHAUSTED")
                self.assertEqual(calls_b, [])
            finally:
                client_b.stop()

    def test_snapshot_sessions_read_session_uses_cached_fallback_when_paced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "shared.sqlite3"
            conv_id = "00000000-0000-4000-8000-000000000102"
            client_gateway = self._make_peer_client(db_path, execution_mode="gateway")
            client_worker = self._make_peer_client(db_path, execution_mode="worker")
            try:
                self._seed_owner(client_gateway, conv_id=conv_id, account="acct1")
                with client_gateway._db_lock, client_gateway._connect() as conn:
                    client_gateway._upsert_conversation_snapshot_in_conn(
                        conn,
                        conversation_id=conv_id,
                        tenant_id="t1",
                        principal_id="p1",
                        account="acct1",
                        messages=[{"message_id": "m1", "role": "assistant", "content": "cached"}],
                        complete=True,
                        source="direct_read",
                        source_job_id=None,
                    )
                client_gateway._record_harvest_account_get("acct1")

                calls_w = []
                api_w = SimpleNamespace(
                    live_tail_once=lambda cid, timeout=None: (
                        calls_w.append(cid)
                        or (None, {"mapping": {}}, 200, None)
                    )
                )
                with patch.object(client_worker._cli, "ChatGPTAPI", return_value=api_w):
                    res = client_worker.read_session(
                        principal_id="p1", tenant_id="t1", conversation_id=conv_id
                    )
                self.assertEqual(calls_w, [])
                self.assertEqual(res["messages"][0]["content"], "cached")
            finally:
                client_gateway.stop()
                client_worker.stop()

    def test_snapshot_session_read_mixin_enforces_cross_process_pacing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "shared.sqlite3"
            conv_id = "00000000-0000-4000-8000-000000000103"
            client_gateway = self._make_peer_client(db_path, execution_mode="gateway")
            client_worker = self._make_peer_client(db_path, execution_mode="worker")
            try:
                self._seed_owner(client_gateway, conv_id=conv_id, account="acct1")
                client_gateway._record_harvest_account_get("acct1")

                calls_w = []
                api_w = SimpleNamespace(
                    live_tail_once=lambda cid, timeout=None: (
                        calls_w.append(cid)
                        or (None, {"mapping": {}}, 200, None)
                    )
                )
                with patch.object(client_worker._cli, "ChatGPTAPI", return_value=api_w):
                    with self.assertRaises(SessionOpsError) as ctx:
                        SnapshotSessionReadMixin.read_session(
                            client_worker,
                            principal_id="p1",
                            tenant_id="t1",
                            conversation_id=conv_id,
                        )
                self.assertEqual(ctx.exception.code, "RESOURCE_EXHAUSTED")
                self.assertEqual(calls_w, [])
            finally:
                client_gateway.stop()
                client_worker.stop()

    def test_run_claimed_snapshot_refresh_enforces_cross_process_pacing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "shared.sqlite3"
            conv_id = "00000000-0000-4000-8000-000000000104"
            client_gateway = self._make_peer_client(db_path, execution_mode="gateway")
            client_worker = self._make_peer_client(db_path, execution_mode="worker")
            try:
                self._seed_owner(client_gateway, conv_id=conv_id, account="acct1")
                with client_worker._db_lock, client_worker._connect() as conn:
                    conn.execute(
                        "INSERT INTO chatgpt_snapshot_refresh_requests"
                        "(conversation_id, tenant_id, principal_id, account, status, request_gen, claim_token, requested_at, updated_at) "
                        "VALUES(?,?,?,?,?,?,?,?,?)",
                        (
                            conv_id,
                            "t1",
                            "p1",
                            "acct1",
                            "running",
                            1,
                            "claim-1",
                            "2026-12-12T00:00:00Z",
                            "2026-12-12T00:00:00Z",
                        ),
                    )
                    claimed_row = conn.execute(
                        "SELECT * FROM chatgpt_snapshot_refresh_requests WHERE conversation_id=?",
                        (conv_id,),
                    ).fetchone()

                client_gateway._record_harvest_account_get("acct1")

                calls_w = []
                api_w = SimpleNamespace(
                    live_tail_once=lambda cid, timeout=None: (
                        calls_w.append(cid)
                        or (None, {"mapping": {}}, 200, None)
                    )
                )
                with patch.object(client_worker._cli, "ChatGPTAPI", return_value=api_w):
                    client_worker._run_claimed_snapshot_refresh(claimed_row, "claim-1")

                self.assertEqual(calls_w, [])
                with client_worker._connect() as conn:
                    req = conn.execute(
                        "SELECT status, failed_gen, error_code FROM chatgpt_snapshot_refresh_requests WHERE conversation_id=?",
                        (conv_id,),
                    ).fetchone()
                self.assertEqual(req["status"], "failed")
                self.assertEqual(req["failed_gen"], 1)
                self.assertEqual(req["error_code"], "RESOURCE_EXHAUSTED")
            finally:
                client_gateway.stop()
                client_worker.stop()


if __name__ == "__main__":
    unittest.main()
