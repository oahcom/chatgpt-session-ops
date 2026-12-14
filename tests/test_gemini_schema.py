"""Unit tests for additive channel_dispatch_receipts schema and immutability triggers."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from src.session_ops.direct_client_pkg.gemini_schema import (
    CHANNEL_DISPATCH_RECEIPTS_REQUIRED_COLUMNS,
    ensure_channel_dispatch_schema,
)


class GeminiSchemaTestCase(unittest.TestCase):
    def test_triggers_and_required_columns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            conn = sqlite3.connect(str(Path(tmp) / "work-items.sqlite3"))
            conn.execute("CREATE TABLE chatgpt_jobs (job_id TEXT PRIMARY KEY, status TEXT NOT NULL, created_at TEXT NOT NULL)")
            ensure_channel_dispatch_schema(conn, allow_alter=True)
            cols = {r[1] for r in conn.execute("PRAGMA table_info(channel_dispatch_receipts)").fetchall()}
            for col in CHANNEL_DISPATCH_RECEIPTS_REQUIRED_COLUMNS:
                self.assertIn(col, cols)
            now = "2099-01-01T00:00:00Z"
            conn.execute("INSERT INTO chatgpt_jobs(job_id,status,created_at,target_channel) VALUES('cgj_1','succeeded',?,'gemini')", (now,))
            conn.execute(
                """INSERT INTO channel_dispatch_receipts(
                       receipt_id, job_id, attempt_seq, tenant_id, principal_id, operation,
                       requested_provider, routing_policy, resolved_provider, node_url, state,
                       conversation_id, archive_path, archive_sha256, archive_size, created_at, updated_at
                   ) VALUES('cdr_1','cgj_1',1,'aimba','p1','session.create','gemini','gemini_first','gemini',
                            'http://127.0.0.1:3394','FINALIZED','11111111-1111-4111-8111-111111111111',
                            '/tmp/r.md','aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',10,?,?)""",
                (now, now),
            )
            conn.commit()
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("DELETE FROM channel_dispatch_receipts WHERE receipt_id='cdr_1'")
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("UPDATE channel_dispatch_receipts SET state='OUTCOME_UNKNOWN' WHERE receipt_id='cdr_1'")
            conn.close()


if __name__ == "__main__":
    unittest.main()
