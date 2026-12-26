"""Additive SQLite schema for channel_dispatch_receipts and target_channel."""

from __future__ import annotations

import sqlite3

CHANNEL_DISPATCH_RECEIPTS_REQUIRED_COLUMNS = (
    "receipt_id",
    "job_id",
    "attempt_seq",
    "tenant_id",
    "principal_id",
    "operation",
    "requested_provider",
    "routing_policy",
    "resolved_provider",
    "node_url",
    "state",
    "pre_submit",
    "http_status",
    "error_code",
    "conversation_id",
    "bridge_chat_id",
    "bridge_chat_url",
    "prev_model_count",
    "archive_path",
    "archive_sha256",
    "archive_size",
    "fallback_from_provider",
    "latency_ms",
    "created_at",
    "updated_at",
)


def ensure_channel_dispatch_schema(
    conn: sqlite3.Connection,
    *,
    allow_alter: bool = True,
) -> None:
    """Create additive channel_dispatch_receipts table and target_channel column."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS channel_dispatch_receipts (
            receipt_id TEXT PRIMARY KEY,
            job_id TEXT NOT NULL REFERENCES chatgpt_jobs(job_id) ON DELETE RESTRICT,
            attempt_seq INTEGER NOT NULL CHECK(attempt_seq >= 1),
            tenant_id TEXT NOT NULL,
            principal_id TEXT NOT NULL,
            operation TEXT NOT NULL CHECK(operation IN ('session.create','session.send')),
            requested_provider TEXT NOT NULL CHECK(requested_provider IN ('chatgpt','gemini','auto')),
            routing_policy TEXT NOT NULL CHECK(routing_policy IN ('chatgpt_only','gemini_only','gemini_first')),
            resolved_provider TEXT NOT NULL CHECK(resolved_provider IN ('chatgpt','gemini')),
            node_url TEXT,
            state TEXT NOT NULL CHECK(state IN (
                'PREPARED','POST_STARTED','SUBMITTED','FINALIZED',
                'NOT_SUBMITTED','OUTCOME_UNKNOWN','FALLBACK_TRIGGERED'
            )),
            pre_submit INTEGER,
            http_status INTEGER,
            error_code TEXT,
            conversation_id TEXT,
            bridge_chat_id TEXT,
            bridge_chat_url TEXT,
            prev_model_count INTEGER NOT NULL DEFAULT 0,
            archive_path TEXT,
            archive_sha256 TEXT,
            archive_size INTEGER,
            fallback_from_provider TEXT,
            latency_ms INTEGER,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(job_id, attempt_seq),
            CHECK (state != 'FINALIZED' OR (
                conversation_id IS NOT NULL AND length(trim(conversation_id)) > 0
                AND archive_path IS NOT NULL AND length(trim(archive_path)) > 0
                AND archive_sha256 IS NOT NULL AND length(trim(archive_sha256)) > 0
                AND archive_size IS NOT NULL
                AND archive_size > 0
            ))
        );
        CREATE INDEX IF NOT EXISTS idx_channel_dispatch_receipts_job_created
            ON channel_dispatch_receipts(job_id, created_at);
        CREATE INDEX IF NOT EXISTS idx_channel_dispatch_receipts_created_state
            ON channel_dispatch_receipts(created_at, state, resolved_provider);
        CREATE TRIGGER IF NOT EXISTS trg_channel_dispatch_receipt_no_delete
        BEFORE DELETE ON channel_dispatch_receipts
        BEGIN
            SELECT RAISE(ABORT, 'channel_dispatch_receipts cannot be deleted');
        END;
        CREATE TRIGGER IF NOT EXISTS trg_channel_dispatch_receipt_immutable
        BEFORE UPDATE ON channel_dispatch_receipts
        WHEN OLD.receipt_id IS NOT NEW.receipt_id
          OR OLD.job_id IS NOT NEW.job_id
          OR OLD.attempt_seq IS NOT NEW.attempt_seq
          OR OLD.tenant_id IS NOT NEW.tenant_id
          OR OLD.principal_id IS NOT NEW.principal_id
          OR OLD.operation IS NOT NEW.operation
          OR OLD.requested_provider IS NOT NEW.requested_provider
          OR OLD.routing_policy IS NOT NEW.routing_policy
          OR OLD.resolved_provider IS NOT NEW.resolved_provider
          OR OLD.node_url IS NOT NEW.node_url
          OR OLD.fallback_from_provider IS NOT NEW.fallback_from_provider
          OR OLD.created_at IS NOT NEW.created_at
          OR (OLD.state = 'FINALIZED' AND (
              OLD.state IS NOT NEW.state
              OR OLD.conversation_id IS NOT NEW.conversation_id
              OR OLD.archive_path IS NOT NEW.archive_path
              OR OLD.archive_sha256 IS NOT NEW.archive_sha256
              OR OLD.archive_size IS NOT NEW.archive_size
              OR OLD.bridge_chat_id IS NOT NEW.bridge_chat_id
              OR OLD.bridge_chat_url IS NOT NEW.bridge_chat_url
              OR OLD.pre_submit IS NOT NEW.pre_submit
              OR OLD.http_status IS NOT NEW.http_status
              OR OLD.error_code IS NOT NEW.error_code
              OR OLD.latency_ms IS NOT NEW.latency_ms
          ))
        BEGIN
            SELECT RAISE(ABORT, 'channel_dispatch_receipts identity/finalized evidence is immutable');
        END;
        CREATE TRIGGER IF NOT EXISTS trg_channel_dispatch_receipt_state_transition
        BEFORE UPDATE OF state ON channel_dispatch_receipts
        WHEN NOT (
            OLD.state = NEW.state
            OR (OLD.state = 'PREPARED' AND NEW.state IN ('POST_STARTED','NOT_SUBMITTED','OUTCOME_UNKNOWN','FALLBACK_TRIGGERED'))
            OR (OLD.state = 'POST_STARTED' AND NEW.state IN ('SUBMITTED','FINALIZED','OUTCOME_UNKNOWN'))
            OR (OLD.state = 'POST_STARTED' AND NEW.state = 'NOT_SUBMITTED' AND NEW.pre_submit IS 1)
            OR (OLD.state = 'SUBMITTED' AND NEW.state IN ('FINALIZED','OUTCOME_UNKNOWN'))
            OR (OLD.state = 'NOT_SUBMITTED' AND NEW.state = 'FALLBACK_TRIGGERED')
            OR (OLD.state = 'FALLBACK_TRIGGERED' AND NEW.state IN ('POST_STARTED','SUBMITTED','FINALIZED','NOT_SUBMITTED','OUTCOME_UNKNOWN'))
        )
        BEGIN
            SELECT RAISE(ABORT, 'invalid channel_dispatch_receipts state transition');
        END;
        """
    )
    if not allow_alter:
        return
    receipt_cols = {
        row[1] for row in conn.execute("PRAGMA table_info(channel_dispatch_receipts)").fetchall()
    }
    if "prev_model_count" not in receipt_cols:
        conn.execute(
            "ALTER TABLE channel_dispatch_receipts "
            "ADD COLUMN prev_model_count INTEGER NOT NULL DEFAULT 0"
        )
    columns = {
        row[1] for row in conn.execute("PRAGMA table_info(chatgpt_jobs)").fetchall()
    }
    if "target_channel" not in columns:
        conn.execute(
            "ALTER TABLE chatgpt_jobs "
            "ADD COLUMN target_channel TEXT NOT NULL DEFAULT 'chatgpt' "
            "CHECK(target_channel IN ('chatgpt','gemini','gemini_first'))"
        )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_chatgpt_jobs_status_channel "
        "ON chatgpt_jobs(status, target_channel, created_at)"
    )
