"""Minimal unittest/pytest SQLite fixture mirroring production WAL + chatgpt_jobs DDL."""

from __future__ import annotations

import sqlite3
from pathlib import Path

PRODUCTION_CHATGPT_JOBS_DDL = """
CREATE TABLE IF NOT EXISTS chatgpt_jobs (
  job_id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL,
  principal_id TEXT NOT NULL,
  operation TEXT NOT NULL,
  idempotency_key TEXT NOT NULL,
  status TEXT NOT NULL CHECK(status IN ('queued','running','succeeded','failed')),
  conversation_id TEXT,
  requested_account TEXT,
  resolved_account TEXT,
  prompt_path TEXT,
  created_at TEXT NOT NULL,
  started_at TEXT,
  completed_at TEXT,
  result_json TEXT,
  error_json TEXT,
  outcome_unknown INTEGER NOT NULL DEFAULT 0,
  terminal_version INTEGER NOT NULL DEFAULT 0 CHECK(terminal_version >= 0),
  arguments_json TEXT NOT NULL DEFAULT '{}',
  UNIQUE(tenant_id, principal_id, operation, idempotency_key)
);
CREATE INDEX IF NOT EXISTS idx_chatgpt_jobs_tenant_conv_status
  ON chatgpt_jobs (tenant_id, conversation_id, status);
"""


def open_test_sqlite(db_path: Path) -> sqlite3.Connection:
    """Open a local SQLite connection with production-equivalent WAL and busy_timeout."""
    conn = sqlite3.connect(
        str(db_path),
        timeout=10.0,
        isolation_level=None,
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=10000;")
    conn.execute("PRAGMA journal_mode=WAL;")
    return conn


def init_test_jobs_schema(conn: sqlite3.Connection) -> None:
    """Initialize full production chatgpt_jobs table for write_guard unit tests."""
    conn.executescript(PRODUCTION_CHATGPT_JOBS_DDL)
