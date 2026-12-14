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

ALL_STATES = (
    "PREPARED",
    "POST_STARTED",
    "SUBMITTED",
    "FINALIZED",
    "NOT_SUBMITTED",
    "OUTCOME_UNKNOWN",
    "FALLBACK_TRIGGERED",
)

ALLOWED_TRANSITIONS = {
    "PREPARED": {"PREPARED", "POST_STARTED", "NOT_SUBMITTED", "OUTCOME_UNKNOWN", "FALLBACK_TRIGGERED"},
    "POST_STARTED": {"POST_STARTED", "SUBMITTED", "FINALIZED", "OUTCOME_UNKNOWN"},
    "SUBMITTED": {"SUBMITTED", "FINALIZED", "OUTCOME_UNKNOWN"},
    "FINALIZED": {"FINALIZED"},
    "NOT_SUBMITTED": {"NOT_SUBMITTED", "FALLBACK_TRIGGERED"},
    "OUTCOME_UNKNOWN": {"OUTCOME_UNKNOWN"},
    "FALLBACK_TRIGGERED": {
        "FALLBACK_TRIGGERED",
        "POST_STARTED",
        "SUBMITTED",
        "FINALIZED",
        "NOT_SUBMITTED",
        "OUTCOME_UNKNOWN",
    },
}


class GeminiSchemaTestCase(unittest.TestCase):
    def _setup_db(self, tmp: str, *, allow_alter: bool = True) -> sqlite3.Connection:
        conn = sqlite3.connect(str(Path(tmp) / "work-items.sqlite3"))
        conn.execute(
            "CREATE TABLE chatgpt_jobs (job_id TEXT PRIMARY KEY, status TEXT NOT NULL, created_at TEXT NOT NULL)"
        )
        ensure_channel_dispatch_schema(conn, allow_alter=allow_alter)
        return conn

    def _insert_receipt(
        self, conn: sqlite3.Connection, receipt_id: str, attempt_seq: int, state: str
    ) -> None:
        now = "2099-01-01T00:00:00Z"
        fin = state == "FINALIZED"
        conn.execute(
            """INSERT INTO channel_dispatch_receipts(
                   receipt_id, job_id, attempt_seq, tenant_id, principal_id, operation,
                   requested_provider, routing_policy, resolved_provider, node_url, state,
                   conversation_id, archive_path, archive_sha256, archive_size, created_at, updated_at
               ) VALUES(?, 'cgj_1', ?, 'aimba', 'p1', 'session.create', 'gemini', 'gemini_first', 'gemini',
                        'http://127.0.0.1:3394', ?, ?, ?, ?, ?, ?, ?)""",
            (
                receipt_id,
                attempt_seq,
                state,
                "11111111-1111-4111-8111-111111111111" if fin else None,
                "/tmp/r.md" if fin else None,
                "a" * 64 if fin else None,
                10 if fin else None,
                now,
                now,
            ),
        )
        conn.commit()

    def test_triggers_and_required_columns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            conn = self._setup_db(tmp, allow_alter=True)
            cols = {r[1] for r in conn.execute("PRAGMA table_info(channel_dispatch_receipts)").fetchall()}
            for col in CHANNEL_DISPATCH_RECEIPTS_REQUIRED_COLUMNS:
                self.assertIn(col, cols)
            now = "2099-01-01T00:00:00Z"
            conn.execute("INSERT INTO chatgpt_jobs(job_id,status,created_at,target_channel) VALUES('cgj_1','succeeded',?,'gemini')", (now,))
            self._insert_receipt(conn, "cdr_1", 1, "FINALIZED")
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("DELETE FROM channel_dispatch_receipts WHERE receipt_id='cdr_1'")
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("UPDATE channel_dispatch_receipts SET state='OUTCOME_UNKNOWN' WHERE receipt_id='cdr_1'")
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("UPDATE channel_dispatch_receipts SET archive_sha256=? WHERE receipt_id='cdr_1'", ("b" * 64,))
            conn.close()

    def test_immutable_attribution_columns_locked_on_update(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            conn = self._setup_db(tmp, allow_alter=True)
            now = "2099-01-01T00:00:00Z"
            conn.execute("INSERT INTO chatgpt_jobs(job_id,status,created_at,target_channel) VALUES('cgj_1','running',?,'gemini_first')", (now,))
            conn.execute("INSERT INTO chatgpt_jobs(job_id,status,created_at,target_channel) VALUES('cgj_2','running',?,'chatgpt')", (now,))
            self._insert_receipt(conn, "cdr_attr", 1, "PREPARED")
            tamper_cases = (
                ("receipt_id", "cdr_other"),
                ("job_id", "cgj_2"),
                ("attempt_seq", 2),
                ("tenant_id", "other-tenant"),
                ("principal_id", "p2"),
                ("operation", "session.send"),
                ("requested_provider", "chatgpt"),
                ("routing_policy", "chatgpt_only"),
                ("resolved_provider", "chatgpt"),
                ("node_url", "http://127.0.0.1:3393"),
                ("fallback_from_provider", "gemini"),
                ("created_at", "2099-01-02T00:00:00Z"),
            )
            for col, new_val in tamper_cases:
                with self.subTest(column=col):
                    with self.assertRaises(sqlite3.IntegrityError):
                        conn.execute(
                            f"UPDATE channel_dispatch_receipts SET {col}=? WHERE receipt_id='cdr_attr'",
                            (new_val,),
                        )
                    conn.rollback()
            conn.close()

    def test_state_transition_full_matrix_including_fallback_triggered(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            conn = self._setup_db(tmp, allow_alter=True)
            conn.execute(
                "INSERT INTO chatgpt_jobs(job_id,status,created_at,target_channel) VALUES('cgj_1','running','2099-01-01T00:00:00Z','gemini_first')"
            )
            conn.commit()
            seq = 0
            for old_state in ALL_STATES:
                for new_state in ALL_STATES:
                    seq += 1
                    rid = f"cdr_{seq}"
                    self._insert_receipt(conn, rid, seq, old_state)
                    allowed = new_state in ALLOWED_TRANSITIONS[old_state]
                    with self.subTest(old_state=old_state, new_state=new_state):
                        sql = (
                            "UPDATE channel_dispatch_receipts SET state=?, conversation_id=?, "
                            "archive_path=?, archive_sha256=?, archive_size=? WHERE receipt_id=?"
                            if new_state == "FINALIZED" and old_state != "FINALIZED"
                            else "UPDATE channel_dispatch_receipts SET state=? WHERE receipt_id=?"
                        )
                        params = (
                            (new_state, "22222222-2222-4222-8222-222222222222", "/tmp/f.md", "c" * 64, 12, rid)
                            if new_state == "FINALIZED" and old_state != "FINALIZED"
                            else (new_state, rid)
                        )
                        if allowed:
                            conn.execute(sql, params)
                            conn.commit()
                        else:
                            with self.assertRaises(sqlite3.IntegrityError):
                                conn.execute(sql, params)
                            conn.rollback()

            # POST_STARTED -> NOT_SUBMITTED requires pre_submit=1
            seq += 1
            self._insert_receipt(conn, f"cdr_{seq}", seq, "POST_STARTED")
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "UPDATE channel_dispatch_receipts SET state='NOT_SUBMITTED', pre_submit=0 WHERE receipt_id=?",
                    (f"cdr_{seq}",),
                )
            conn.rollback()
            conn.execute(
                "UPDATE channel_dispatch_receipts SET state='NOT_SUBMITTED', pre_submit=1 WHERE receipt_id=?",
                (f"cdr_{seq}",),
            )
            conn.commit()
            conn.close()

    def test_allow_alter_false_boundary_and_idempotency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            conn = self._setup_db(tmp, allow_alter=False)
            tables = {
                r[0]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            self.assertIn("channel_dispatch_receipts", tables)
            job_cols = {r[1] for r in conn.execute("PRAGMA table_info(chatgpt_jobs)").fetchall()}
            self.assertNotIn("target_channel", job_cols)
            indexes = {
                r[0]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
            }
            self.assertNotIn("idx_chatgpt_jobs_status_channel", indexes)

            # Enabling allow_alter=True adds target_channel + index and is idempotent
            ensure_channel_dispatch_schema(conn, allow_alter=True)
            ensure_channel_dispatch_schema(conn, allow_alter=True)
            job_cols_after = {r[1] for r in conn.execute("PRAGMA table_info(chatgpt_jobs)").fetchall()}
            self.assertIn("target_channel", job_cols_after)
            indexes_after = {
                r[0]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
            }
            self.assertIn("idx_chatgpt_jobs_status_channel", indexes_after)
            conn.close()

    def test_requested_provider_and_finalized_non_blank_checks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            conn = self._setup_db(tmp, allow_alter=True)
            now = "2099-01-01T00:00:00Z"
            conn.execute(
                "INSERT INTO chatgpt_jobs(job_id,status,created_at,target_channel) VALUES('cgj_1','running',?,'gemini')",
                (now,),
            )
            conn.commit()

            for bad_provider in ("claude", "", "GEMINI"):
                with self.subTest(bad_provider=bad_provider):
                    with self.assertRaises(sqlite3.IntegrityError):
                        conn.execute(
                            """INSERT INTO channel_dispatch_receipts(
                                   receipt_id, job_id, attempt_seq, tenant_id, principal_id, operation,
                                   requested_provider, routing_policy, resolved_provider, state,
                                   created_at, updated_at
                               ) VALUES('cdr_bad_prov', 'cgj_1', 1, 'aimba', 'p1', 'session.create',
                                        ?, 'gemini_only', 'gemini', 'PREPARED', ?, ?)""",
                            (bad_provider, now, now),
                        )
                    conn.rollback()

            for idx, ok_provider in enumerate(("chatgpt", "gemini", "auto"), start=1):
                conn.execute(
                    """INSERT INTO channel_dispatch_receipts(
                           receipt_id, job_id, attempt_seq, tenant_id, principal_id, operation,
                           requested_provider, routing_policy, resolved_provider, state,
                           created_at, updated_at
                       ) VALUES(?, 'cgj_1', ?, 'aimba', 'p1', 'session.create',
                                ?, 'gemini_first', 'gemini', 'PREPARED', ?, ?)""",
                    (f"cdr_ok_{idx}", idx, ok_provider, now, now),
                )
            conn.commit()

            blank_cases = (
                ("   ", "/tmp/r.md", "a" * 64),
                ("11111111-1111-4111-8111-111111111111", "  ", "a" * 64),
                ("11111111-1111-4111-8111-111111111111", "/tmp/r.md", ""),
            )
            for idx, (cid, apath, asha) in enumerate(blank_cases, start=10):
                with self.subTest(cid=cid, apath=apath, asha=asha):
                    with self.assertRaises(sqlite3.IntegrityError):
                        conn.execute(
                            """INSERT INTO channel_dispatch_receipts(
                                   receipt_id, job_id, attempt_seq, tenant_id, principal_id, operation,
                                   requested_provider, routing_policy, resolved_provider, state,
                                   conversation_id, archive_path, archive_sha256, archive_size,
                                   created_at, updated_at
                               ) VALUES(?, 'cgj_1', ?, 'aimba', 'p1', 'session.create',
                                        'gemini', 'gemini_only', 'gemini', 'FINALIZED',
                                        ?, ?, ?, 10, ?, ?)""",
                            (f"cdr_blank_{idx}", idx, cid, apath, asha, now, now),
                        )
                    conn.rollback()
            conn.close()

    def test_finalized_auxiliary_audit_columns_locked_on_update(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            conn = self._setup_db(tmp, allow_alter=True)
            now = "2099-01-01T00:00:00Z"
            conn.execute(
                "INSERT INTO chatgpt_jobs(job_id,status,created_at,target_channel) VALUES('cgj_1','succeeded',?,'gemini')",
                (now,),
            )
            self._insert_receipt(conn, "cdr_fin_aux", 1, "FINALIZED")
            tamper_cases = (
                ("bridge_chat_id", "chat_tampered"),
                ("bridge_chat_url", "https://gemini.google.com/app/tampered"),
                ("pre_submit", 1),
                ("http_status", 500),
                ("error_code", "TAMPERED_ERR"),
                ("latency_ms", 9999),
            )
            for col, new_val in tamper_cases:
                with self.subTest(column=col):
                    with self.assertRaises(sqlite3.IntegrityError):
                        conn.execute(
                            f"UPDATE channel_dispatch_receipts SET {col}=? WHERE receipt_id='cdr_fin_aux'",
                            (new_val,),
                        )
                    conn.rollback()
            conn.close()


if __name__ == "__main__":
    unittest.main()
