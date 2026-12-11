"""Domain mixin: database_schema."""

from __future__ import annotations

from .common import *  # noqa: F401,F403


class DatabaseSchemaMixin:
    def _initialize_database(self, legacy_database_path):
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        with self._db_lock, self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            secure_sqlite_artifacts(self.database_path)
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS chatgpt_session_owners (
                    conversation_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    principal_id TEXT NOT NULL,
                    account TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_chatgpt_owners_principal
                    ON chatgpt_session_owners(tenant_id, principal_id, created_at DESC);
                CREATE TABLE IF NOT EXISTS chatgpt_account_health (
                    account TEXT PRIMARY KEY,
                    state TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS chatgpt_account_cooldowns (
                    account TEXT PRIMARY KEY,
                    cooldown_until TEXT,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS chatgpt_submit_account_cooldowns (
                    account TEXT PRIMARY KEY,
                    cooldown_until TEXT,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS chatgpt_conversation_snapshots (
                    conversation_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    principal_id TEXT NOT NULL,
                    account TEXT NOT NULL,
                    schema_version INTEGER NOT NULL DEFAULT 1,
                    snapshot_epoch INTEGER NOT NULL DEFAULT 1,
                    snapshot_seq INTEGER NOT NULL DEFAULT 1,
                    messages_json TEXT NOT NULL,
                    complete INTEGER NOT NULL DEFAULT 0,
                    source TEXT NOT NULL,
                    source_job_id TEXT,
                    captured_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_chatgpt_snapshots_captured_at
                    ON chatgpt_conversation_snapshots(captured_at ASC);
                CREATE TABLE IF NOT EXISTS chatgpt_snapshot_refresh_requests (
                    conversation_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    principal_id TEXT NOT NULL,
                    account TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('pending','running','succeeded','failed')),
                    request_gen INTEGER NOT NULL DEFAULT 1,
                    completed_gen INTEGER NOT NULL DEFAULT 0,
                    failed_gen INTEGER NOT NULL DEFAULT 0,
                    claim_token TEXT,
                    lease_expires_at TEXT,
                    rerun_requested INTEGER NOT NULL DEFAULT 0,
                    error_code TEXT,
                    error_detail TEXT,
                    retryable INTEGER NOT NULL DEFAULT 0,
                    requested_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT
                );
                CREATE TABLE IF NOT EXISTS chatgpt_worker_heartbeat (
                    worker_role TEXT PRIMARY KEY,
                    pid INTEGER NOT NULL,
                    loop_seq INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );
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
                CREATE TABLE IF NOT EXISTS chatgpt_session_send_attempts (
                    job_id TEXT PRIMARY KEY NOT NULL REFERENCES chatgpt_jobs(job_id) ON DELETE RESTRICT,
                    attempt_id TEXT NOT NULL UNIQUE,
                    idempotency_key TEXT NOT NULL,
                    state TEXT NOT NULL CHECK(state IN (
                        'PREPARED','DISPATCH_ARMED','SUBMITTED','FINALIZED',
                        'OUTCOME_UNKNOWN','NOT_SUBMITTED','RECONCILIATION_BLOCKED'
                    )),
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TRIGGER IF NOT EXISTS trg_session_send_attempt_identity_immutable
                BEFORE UPDATE ON chatgpt_session_send_attempts
                WHEN OLD.job_id != NEW.job_id OR OLD.attempt_id != NEW.attempt_id
                  OR OLD.idempotency_key != NEW.idempotency_key OR OLD.created_at != NEW.created_at
                BEGIN SELECT RAISE(ABORT, 'session.send attempt identity is immutable'); END;
                CREATE TRIGGER IF NOT EXISTS trg_session_send_attempt_state_transition
                BEFORE UPDATE OF state ON chatgpt_session_send_attempts
                WHEN NOT (
                    OLD.state=NEW.state OR
                    (OLD.state='PREPARED' AND NEW.state IN ('DISPATCH_ARMED','NOT_SUBMITTED')) OR
                    (OLD.state='DISPATCH_ARMED' AND NEW.state IN ('SUBMITTED','FINALIZED','OUTCOME_UNKNOWN','NOT_SUBMITTED')) OR
                    (OLD.state='SUBMITTED' AND NEW.state IN ('FINALIZED','OUTCOME_UNKNOWN')) OR
                    (OLD.state='NOT_SUBMITTED' AND NEW.state='PREPARED') OR
                    (OLD.state='OUTCOME_UNKNOWN' AND NEW.state='RECONCILIATION_BLOCKED') OR
                    (OLD.state='RECONCILIATION_BLOCKED' AND NEW.state='RECONCILIATION_BLOCKED')
                )
                BEGIN SELECT RAISE(ABORT, 'invalid session.send attempt state transition'); END;
                CREATE TABLE IF NOT EXISTS chatgpt_session_create_receipts (
                    job_id TEXT PRIMARY KEY NOT NULL REFERENCES chatgpt_jobs(job_id) ON DELETE RESTRICT,
                    tenant_id TEXT NOT NULL,
                    principal_id TEXT NOT NULL,
                    requested_account TEXT NOT NULL,
                    account TEXT,
                    state TEXT NOT NULL CHECK(state IN (
                        'PREPARED','POST_STARTED','SUBMITTED','FINALIZED','OUTCOME_UNKNOWN','NOT_SUBMITTED'
                    )),
                    user_message_id TEXT,
                    submitted_at TEXT,
                    http_status INTEGER,
                    conversation_id TEXT,
                    archive_path TEXT,
                    archive_sha256 TEXT,
                    archive_size INTEGER,
                    created_at TEXT NOT NULL,
                    CHECK (state != 'FINALIZED' OR
                           (conversation_id IS NOT NULL AND archive_path IS NOT NULL
                            AND archive_sha256 IS NOT NULL AND archive_size IS NOT NULL
                            AND archive_size > 0))
                );
                CREATE INDEX IF NOT EXISTS idx_chatgpt_session_create_recovery
                    ON chatgpt_session_create_receipts(state, created_at);
                CREATE TRIGGER IF NOT EXISTS trg_session_create_receipt_no_delete
                BEFORE DELETE ON chatgpt_session_create_receipts
                BEGIN SELECT RAISE(ABORT, 'session.create receipt cannot be deleted'); END;
                CREATE TRIGGER IF NOT EXISTS trg_session_create_receipt_immutable
                BEFORE UPDATE ON chatgpt_session_create_receipts
                WHEN OLD.tenant_id IS NOT NEW.tenant_id
                  OR OLD.principal_id IS NOT NEW.principal_id
                  OR OLD.requested_account IS NOT NEW.requested_account
                  OR OLD.created_at IS NOT NEW.created_at
                  OR (OLD.account IS NOT NULL AND OLD.account IS NOT NEW.account)
                  OR (OLD.user_message_id IS NOT NULL AND OLD.user_message_id IS NOT NEW.user_message_id)
                  OR (OLD.submitted_at IS NOT NULL AND OLD.submitted_at IS NOT NEW.submitted_at)
                  OR (OLD.http_status IS NOT NULL AND OLD.http_status IS NOT NEW.http_status)
                  OR (OLD.conversation_id IS NOT NULL AND OLD.conversation_id IS NOT NEW.conversation_id)
                  OR (OLD.archive_path IS NOT NULL AND OLD.archive_path IS NOT NEW.archive_path)
                  OR (OLD.archive_sha256 IS NOT NULL AND OLD.archive_sha256 IS NOT NEW.archive_sha256)
                  OR (OLD.archive_size IS NOT NULL AND OLD.archive_size IS NOT NEW.archive_size)
                BEGIN SELECT RAISE(ABORT, 'session.create receipt identity/checkpoint is immutable'); END;
                CREATE TRIGGER IF NOT EXISTS trg_session_create_receipt_state_transition
                BEFORE UPDATE OF state ON chatgpt_session_create_receipts
                WHEN NOT (
                    OLD.state=NEW.state
                    OR (OLD.state='PREPARED' AND NEW.state IN ('POST_STARTED','NOT_SUBMITTED'))
                    OR (OLD.state='POST_STARTED' AND NEW.state IN ('SUBMITTED','OUTCOME_UNKNOWN'))
                    OR (OLD.state='SUBMITTED' AND NEW.state IN ('FINALIZED','OUTCOME_UNKNOWN'))
                    OR (OLD.state='OUTCOME_UNKNOWN' AND NEW.state='FINALIZED')
                )
                BEGIN SELECT RAISE(ABORT, 'invalid session.create receipt state transition'); END;
                CREATE INDEX IF NOT EXISTS idx_chatgpt_jobs_owner
                    ON chatgpt_jobs(tenant_id, principal_id, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_chatgpt_jobs_owner_created
                    ON chatgpt_jobs(
                        tenant_id, principal_id, created_at DESC, job_id DESC
                    );
                CREATE TABLE IF NOT EXISTS chatgpt_work_item_attempts (
                    attempt_id TEXT PRIMARY KEY NOT NULL
                        CHECK(length(attempt_id)=40 AND substr(attempt_id,1,4)='att_'),
                    job_id TEXT NOT NULL UNIQUE REFERENCES chatgpt_jobs(job_id) ON DELETE RESTRICT,
                    work_item_id TEXT NOT NULL REFERENCES work_items(work_item_id) ON DELETE RESTRICT,
                    tenant_id TEXT NOT NULL,
                    principal_id TEXT NOT NULL,
                    account TEXT NOT NULL,
                    work_item_created_at TEXT NOT NULL,
                    operation TEXT NOT NULL CHECK(operation = 'work_item.submit.v1'),
                    request_digest TEXT NOT NULL CHECK(length(request_digest) = 64),
                    conversation_id TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL CHECK(length(idempotency_key)=36),
                    created_at TEXT NOT NULL,
                    UNIQUE(tenant_id, principal_id, operation, idempotency_key),
                    FOREIGN KEY(work_item_id) REFERENCES work_item_owners(work_item_id) ON DELETE RESTRICT
                );
                CREATE TRIGGER IF NOT EXISTS trg_work_item_attempt_immutable
                BEFORE UPDATE ON chatgpt_work_item_attempts
                BEGIN SELECT RAISE(ABORT, 'WorkItem Attempt intent is immutable'); END;
                CREATE TRIGGER IF NOT EXISTS trg_work_item_attempt_no_delete
                BEFORE DELETE ON chatgpt_work_item_attempts
                BEGIN SELECT RAISE(ABORT, 'WorkItem Attempt intent cannot be deleted'); END;
                CREATE TABLE IF NOT EXISTS chatgpt_work_item_submit_receipts (
                    attempt_id TEXT PRIMARY KEY NOT NULL
                        REFERENCES chatgpt_work_item_attempts(attempt_id) ON DELETE RESTRICT,
                    job_id TEXT NOT NULL UNIQUE
                        REFERENCES chatgpt_jobs(job_id) ON DELETE RESTRICT,
                    work_item_id TEXT NOT NULL,
                    tenant_id TEXT NOT NULL,
                    principal_id TEXT NOT NULL,
                    account TEXT NOT NULL,
                    conversation_id TEXT NOT NULL,
                    session_link_id TEXT NOT NULL REFERENCES session_links(link_id) ON DELETE RESTRICT,
                    user_message_id TEXT,
                    submitted_at TEXT,
                    http_status INTEGER,
                    state TEXT NOT NULL CHECK(state IN (
                        'PREPARED','POST_STARTED','EVIDENCE_DURABLE',
                        'FINALIZED','OUTCOME_UNKNOWN','NOT_SUBMITTED','REJECTED'
                    )),
                    evidence_json TEXT,
                    evidence_sha256 TEXT,
                    archive_path TEXT,
                    archive_sha256 TEXT,
                    archive_size INTEGER,
                    created_at TEXT NOT NULL,
                    post_started_at TEXT,
                    evidence_durable_at TEXT,
                    finalized_at TEXT,
                    CHECK (
                        state NOT IN ('EVIDENCE_DURABLE','FINALIZED') OR
                        (evidence_json IS NOT NULL AND evidence_sha256 IS NOT NULL
                         AND archive_path IS NOT NULL AND archive_sha256 IS NOT NULL
                         AND archive_size IS NOT NULL AND archive_size > 0)
                    ),
                    CHECK (state NOT IN ('POST_STARTED','EVIDENCE_DURABLE','FINALIZED','OUTCOME_UNKNOWN')
                           OR post_started_at IS NOT NULL)
                );
                CREATE INDEX IF NOT EXISTS idx_work_item_submit_receipts_recovery
                    ON chatgpt_work_item_submit_receipts(state, created_at);
                CREATE TRIGGER IF NOT EXISTS trg_work_item_submit_receipt_identity_immutable
                BEFORE UPDATE ON chatgpt_work_item_submit_receipts
                WHEN OLD.attempt_id != NEW.attempt_id
                  OR OLD.job_id != NEW.job_id
                  OR OLD.work_item_id != NEW.work_item_id
                  OR OLD.tenant_id != NEW.tenant_id
                  OR OLD.principal_id != NEW.principal_id
                  OR OLD.account != NEW.account
                  OR OLD.conversation_id != NEW.conversation_id
                  OR OLD.created_at != NEW.created_at
                BEGIN SELECT RAISE(ABORT, 'WorkItem submit receipt identity is immutable'); END;
                CREATE TRIGGER IF NOT EXISTS trg_work_item_submit_receipt_state_transition
                BEFORE UPDATE OF state ON chatgpt_work_item_submit_receipts
                WHEN NOT (
                    OLD.state = NEW.state OR
                    (OLD.state='PREPARED' AND NEW.state IN ('POST_STARTED','NOT_SUBMITTED')) OR
                    (OLD.state='POST_STARTED' AND NEW.state IN ('EVIDENCE_DURABLE','OUTCOME_UNKNOWN')) OR
                    (OLD.state='EVIDENCE_DURABLE' AND NEW.state IN ('FINALIZED','REJECTED'))
                )
                BEGIN SELECT RAISE(ABORT, 'invalid WorkItem submit receipt state transition'); END;
                CREATE TRIGGER IF NOT EXISTS trg_work_item_submit_receipt_evidence_immutable
                BEFORE UPDATE ON chatgpt_work_item_submit_receipts
                WHEN OLD.state IN ('EVIDENCE_DURABLE','FINALIZED','REJECTED')
                  AND (OLD.evidence_json IS NOT NEW.evidence_json
                    OR OLD.evidence_sha256 IS NOT NEW.evidence_sha256
                    OR OLD.archive_path IS NOT NEW.archive_path
                    OR OLD.archive_sha256 IS NOT NEW.archive_sha256
                    OR OLD.archive_size IS NOT NEW.archive_size)
                BEGIN SELECT RAISE(ABORT, 'WorkItem submit evidence is immutable'); END;
                CREATE TRIGGER IF NOT EXISTS trg_work_item_submit_receipt_no_delete
                BEFORE DELETE ON chatgpt_work_item_submit_receipts
                BEGIN SELECT RAISE(ABORT, 'WorkItem submit receipt cannot be deleted'); END;
                CREATE TABLE IF NOT EXISTS chatgpt_migrations (
                    name TEXT PRIMARY KEY,
                    source_path TEXT NOT NULL,
                    completed_at TEXT NOT NULL,
                    owners_migrated INTEGER NOT NULL,
                    health_migrated INTEGER NOT NULL
                );
            """)
            # Schema setup is required in every role. Gateway must not run
            # versioned migrations or mutate existing job/receipt state.
            ensure_reconciliation_schema(conn)
            if getattr(self, "execution_mode", "all") == "gateway":
                return

            # Versioned append-only session.create Attempt migration.
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1):
                raise RuntimeError(f"unsupported database schema version: {version}")
            if version == 0:
                conn.execute("BEGIN IMMEDIATE")
                version = conn.execute("PRAGMA user_version").fetchone()[0]
                if version == 0:
                    conn.execute("CREATE TABLE chatgpt_session_create_attempts (attempt_id TEXT PRIMARY KEY NOT NULL, job_id TEXT NOT NULL REFERENCES chatgpt_jobs(job_id) ON DELETE RESTRICT, created_at TEXT NOT NULL, UNIQUE(job_id,attempt_id))")
                    conn.execute("ALTER TABLE chatgpt_jobs ADD COLUMN active_attempt_id TEXT REFERENCES chatgpt_session_create_attempts(attempt_id)")
                    conn.execute("CREATE UNIQUE INDEX uq_chatgpt_jobs_active_attempt ON chatgpt_jobs(active_attempt_id) WHERE active_attempt_id IS NOT NULL")
                    conn.execute("CREATE TRIGGER trg_session_create_active_attempt_same_job BEFORE UPDATE OF active_attempt_id ON chatgpt_jobs WHEN NEW.active_attempt_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM chatgpt_session_create_attempts a WHERE a.attempt_id=NEW.active_attempt_id AND a.job_id=NEW.job_id) BEGIN SELECT RAISE(ABORT,'active Attempt belongs to another Job'); END")
                    conn.execute("DROP TRIGGER IF EXISTS trg_session_create_receipt_no_delete")
                    conn.execute("DROP TRIGGER IF EXISTS trg_session_create_receipt_immutable")
                    conn.execute("DROP TRIGGER IF EXISTS trg_session_create_receipt_state_transition")
                    conn.execute("DROP INDEX IF EXISTS idx_chatgpt_session_create_recovery")
                    conn.execute("ALTER TABLE chatgpt_session_create_receipts RENAME TO chatgpt_session_create_receipts_v0")
                    conn.execute("CREATE TABLE chatgpt_session_create_receipts (attempt_id TEXT PRIMARY KEY NOT NULL, job_id TEXT NOT NULL, tenant_id TEXT NOT NULL, principal_id TEXT NOT NULL, requested_account TEXT NOT NULL, account TEXT, state TEXT NOT NULL CHECK(state IN ('PREPARED','POST_STARTED','SUBMITTED','FINALIZED','OUTCOME_UNKNOWN','NOT_SUBMITTED')), user_message_id TEXT, submitted_at TEXT, http_status INTEGER, conversation_id TEXT, archive_path TEXT, archive_sha256 TEXT, archive_size INTEGER, created_at TEXT NOT NULL, CHECK(state!='FINALIZED' OR (conversation_id IS NOT NULL AND archive_path IS NOT NULL AND archive_sha256 IS NOT NULL AND archive_size IS NOT NULL AND archive_size>0)), FOREIGN KEY(job_id,attempt_id) REFERENCES chatgpt_session_create_attempts(job_id,attempt_id) ON DELETE RESTRICT)")
                    conn.execute("CREATE TRIGGER trg_session_create_attempt_immutable BEFORE UPDATE ON chatgpt_session_create_attempts BEGIN SELECT RAISE(ABORT,'session.create Attempt is immutable'); END")
                    conn.execute("CREATE TRIGGER trg_session_create_attempt_no_delete BEFORE DELETE ON chatgpt_session_create_attempts BEGIN SELECT RAISE(ABORT,'session.create Attempt cannot be deleted'); END")
                    conn.execute("CREATE TRIGGER trg_session_create_attempt_same_job BEFORE INSERT ON chatgpt_session_create_receipts WHEN NOT EXISTS (SELECT 1 FROM chatgpt_session_create_attempts a WHERE a.job_id=NEW.job_id AND a.attempt_id=NEW.attempt_id) BEGIN SELECT RAISE(ABORT,'receipt Attempt belongs to another Job'); END")
                    conn.execute("CREATE TRIGGER trg_session_create_receipt_no_delete BEFORE DELETE ON chatgpt_session_create_receipts BEGIN SELECT RAISE(ABORT,'session.create receipt cannot be deleted'); END")
                    conn.execute("CREATE TRIGGER trg_session_create_receipt_immutable BEFORE UPDATE ON chatgpt_session_create_receipts WHEN OLD.attempt_id IS NOT NEW.attempt_id OR OLD.job_id IS NOT NEW.job_id OR OLD.tenant_id IS NOT NEW.tenant_id OR OLD.principal_id IS NOT NEW.principal_id OR OLD.requested_account IS NOT NEW.requested_account OR OLD.created_at IS NOT NEW.created_at OR (OLD.account IS NOT NULL AND OLD.account IS NOT NEW.account) OR (OLD.user_message_id IS NOT NULL AND OLD.user_message_id IS NOT NEW.user_message_id) OR (OLD.submitted_at IS NOT NULL AND OLD.submitted_at IS NOT NEW.submitted_at) OR (OLD.http_status IS NOT NULL AND OLD.http_status IS NOT NEW.http_status) OR (OLD.conversation_id IS NOT NULL AND OLD.conversation_id IS NOT NEW.conversation_id) OR (OLD.archive_path IS NOT NULL AND OLD.archive_path IS NOT NEW.archive_path) OR (OLD.archive_sha256 IS NOT NULL AND OLD.archive_sha256 IS NOT NEW.archive_sha256) OR (OLD.archive_size IS NOT NULL AND OLD.archive_size IS NOT NEW.archive_size) BEGIN SELECT RAISE(ABORT,'session.create receipt identity/checkpoint is immutable'); END")
                    conn.execute("CREATE TRIGGER trg_session_create_receipt_state_transition BEFORE UPDATE OF state ON chatgpt_session_create_receipts WHEN NOT (OLD.state=NEW.state OR (OLD.state='PREPARED' AND NEW.state IN ('POST_STARTED','NOT_SUBMITTED')) OR (OLD.state='POST_STARTED' AND NEW.state IN ('SUBMITTED','OUTCOME_UNKNOWN')) OR (OLD.state='SUBMITTED' AND NEW.state IN ('FINALIZED','OUTCOME_UNKNOWN')) OR (OLD.state='OUTCOME_UNKNOWN' AND NEW.state='FINALIZED')) BEGIN SELECT RAISE(ABORT,'invalid session.create receipt state transition'); END")
                    old_rows = conn.execute("SELECT * FROM chatgpt_session_create_receipts_v0 ORDER BY created_at,job_id").fetchall()
                    for old in old_rows:
                        aid = "sca_" + uuid.uuid4().hex
                        conn.execute("INSERT INTO chatgpt_session_create_attempts VALUES(?,?,?)", (aid, old["job_id"], old["created_at"]))
                        conn.execute("INSERT INTO chatgpt_session_create_receipts VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (aid, old["job_id"], old["tenant_id"], old["principal_id"], old["requested_account"], old["account"], old["state"], old["user_message_id"], old["submitted_at"], old["http_status"], old["conversation_id"], old["archive_path"], old["archive_sha256"], old["archive_size"], old["created_at"]))
                        conn.execute("UPDATE chatgpt_jobs SET active_attempt_id=? WHERE job_id=?", (aid, old["job_id"]))
                    conn.execute("DROP TABLE chatgpt_session_create_receipts_v0")
                    conn.execute("CREATE INDEX idx_chatgpt_session_create_recovery ON chatgpt_session_create_receipts(state,created_at)")
                    conn.execute("PRAGMA user_version=1")
                    violations = conn.execute("PRAGMA foreign_key_check").fetchall()
                    if violations:
                        raise RuntimeError(f"session.create migration foreign-key violations: {violations!r}")
                conn.execute("COMMIT")
            # CREATE TRIGGER IF NOT EXISTS leaves an older definition in place.
            # Reinstall the legacy-column-safe transition guard here; the
            # accepted-checkpoint extension is installed after its additive
            # columns have been migrated below.
            conn.execute("DROP TRIGGER IF EXISTS trg_work_item_submit_receipt_state_transition")
            conn.execute(
                "CREATE TRIGGER trg_work_item_submit_receipt_state_transition "
                "BEFORE UPDATE OF state ON chatgpt_work_item_submit_receipts "
                "WHEN NOT ("
                "OLD.state = NEW.state OR "
                "(OLD.state='PREPARED' AND NEW.state IN ('POST_STARTED','NOT_SUBMITTED')) OR "
                "(OLD.state='POST_STARTED' AND NEW.state IN ('EVIDENCE_DURABLE','OUTCOME_UNKNOWN')) OR "
                "(OLD.state='EVIDENCE_DURABLE' AND NEW.state IN ('FINALIZED','REJECTED'))"
                ") "
                "BEGIN SELECT RAISE(ABORT, 'invalid WorkItem submit receipt state transition'); END"
            )
            conn.executemany(
                "INSERT OR IGNORE INTO chatgpt_account_health(account,state,reason,updated_at) VALUES(?,?,?,?)",
                [(account, state, reason, _now()) for account, state, reason in _DEFAULT_ACCOUNT_HEALTH],
            )
            # Additive Job terminal-event migration. SAVEPOINT is used because
            # this initializer may already own an outer migration transaction;
            # it still gives this schema change an explicit rollback boundary.
            conn.execute("SAVEPOINT job_terminal_event_schema")
            try:
                job_columns = {row["name"] for row in conn.execute("PRAGMA table_info(chatgpt_jobs)")}
                if "terminal_version" not in job_columns:
                    conn.execute(
                        "ALTER TABLE chatgpt_jobs ADD COLUMN terminal_version INTEGER NOT NULL DEFAULT 0 "
                        "CHECK(terminal_version >= 0)"
                    )
                events_store = getattr(self, "events_store", None)
                if events_store is not None:
                    events_store.install_job_terminal_event_triggers_in_transaction(conn)
                conn.execute("RELEASE SAVEPOINT job_terminal_event_schema")
            except BaseException:
                conn.execute("ROLLBACK TO SAVEPOINT job_terminal_event_schema")
                conn.execute("RELEASE SAVEPOINT job_terminal_event_schema")
                raise
            job_columns = {row["name"] for row in conn.execute("PRAGMA table_info(chatgpt_jobs)")}
            if "payload_hash" not in job_columns:
                conn.execute("ALTER TABLE chatgpt_jobs ADD COLUMN payload_hash TEXT")
            if "phase" not in job_columns:
                conn.execute("ALTER TABLE chatgpt_jobs ADD COLUMN phase TEXT")
            if "harvest_after" not in job_columns:
                conn.execute("ALTER TABLE chatgpt_jobs ADD COLUMN harvest_after TEXT")
            if "harvest_attempts" not in job_columns:
                conn.execute("ALTER TABLE chatgpt_jobs ADD COLUMN harvest_attempts INTEGER NOT NULL DEFAULT 0")
            if "rate_limit_deferrals" not in job_columns:
                conn.execute("ALTER TABLE chatgpt_jobs ADD COLUMN rate_limit_deferrals INTEGER NOT NULL DEFAULT 0")
            if "submitted_at" not in job_columns:
                conn.execute("ALTER TABLE chatgpt_jobs ADD COLUMN submitted_at TEXT")
            if "base_asst_count" not in job_columns:
                conn.execute("ALTER TABLE chatgpt_jobs ADD COLUMN base_asst_count INTEGER")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_chatgpt_jobs_harvest_due "
                "ON chatgpt_jobs(status, phase, harvest_after, created_at) "
                "WHERE status='running' AND phase='harvesting'"
            )
            if "arguments_json" not in job_columns:
                conn.execute(
                    "ALTER TABLE chatgpt_jobs "
                    "ADD COLUMN arguments_json TEXT NOT NULL DEFAULT '{}'"
                )
            refresh_columns = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(chatgpt_snapshot_refresh_requests)")
            }
            if "completed_gen" not in refresh_columns:
                conn.execute(
                    "ALTER TABLE chatgpt_snapshot_refresh_requests ADD COLUMN completed_gen INTEGER NOT NULL DEFAULT 0"
                )
            if "failed_gen" not in refresh_columns:
                conn.execute(
                    "ALTER TABLE chatgpt_snapshot_refresh_requests ADD COLUMN failed_gen INTEGER NOT NULL DEFAULT 0"
                )
            conn.execute("""CREATE TABLE IF NOT EXISTS chatgpt_memory_harvests (
                job_id TEXT PRIMARY KEY REFERENCES chatgpt_jobs(job_id) ON DELETE RESTRICT,
                work_item_id TEXT NOT NULL, session_id TEXT NOT NULL,
                idempotency_key TEXT NOT NULL UNIQUE, payload_digest TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('PERSISTED','FAILED','OUTCOME_UNKNOWN')),
                memory_id TEXT, request_id TEXT NOT NULL, updated_at TEXT NOT NULL
            )""")
            attempt_columns = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(chatgpt_work_item_attempts)")
            }
            if "account" not in attempt_columns:
                # Old intents cannot prove the originally resolved account.
                # Leave them invalid rather than inferring from mutable rows.
                conn.execute(
                    "ALTER TABLE chatgpt_work_item_attempts "
                    "ADD COLUMN account TEXT NOT NULL DEFAULT ''"
                )
            receipt_columns = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(chatgpt_work_item_submit_receipts)")
            }
            if "session_link_id" not in receipt_columns:
                conn.execute(
                    "ALTER TABLE chatgpt_work_item_submit_receipts "
                    "ADD COLUMN session_link_id TEXT REFERENCES session_links(link_id) ON DELETE RESTRICT"
                )
                # Backfill only when exactly one historical link identifies
                # the original admission target. Ambiguous history stays NULL
                # and fails closed instead of guessing.
                conn.execute(
                    "UPDATE chatgpt_work_item_submit_receipts AS r SET session_link_id=("
                    "SELECT s.link_id FROM session_links s WHERE s.session_id=r.conversation_id "
                    "AND s.work_item_id=r.work_item_id ORDER BY s.linked_at DESC LIMIT 1) "
                    "WHERE (SELECT COUNT(*) FROM session_links s WHERE s.session_id=r.conversation_id "
                    "AND s.work_item_id=r.work_item_id)=1"
                )
            receipt_columns = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(chatgpt_work_item_submit_receipts)")
            }
            for column, declaration in (
                ("user_message_id", "TEXT"),
                ("submitted_at", "TEXT"),
                ("http_status", "INTEGER"),
            ):
                if column not in receipt_columns:
                    conn.execute(
                        "ALTER TABLE chatgpt_work_item_submit_receipts ADD COLUMN %s %s"
                        % (column, declaration)
                    )
            # The accepted-checkpoint transition can only be installed
            # after legacy databases have the three additive columns.
            conn.execute("DROP TRIGGER IF EXISTS trg_work_item_submit_receipt_state_transition")
            conn.execute(
                "CREATE TRIGGER trg_work_item_submit_receipt_state_transition "
                "BEFORE UPDATE OF state ON chatgpt_work_item_submit_receipts "
                "WHEN NOT ("
                "OLD.state = NEW.state OR "
                "(OLD.state='PREPARED' AND NEW.state IN ('POST_STARTED','NOT_SUBMITTED')) OR "
                "(OLD.state='POST_STARTED' AND NEW.state IN ('EVIDENCE_DURABLE','OUTCOME_UNKNOWN')) OR "
                "(OLD.state='OUTCOME_UNKNOWN' AND NEW.state='EVIDENCE_DURABLE' "
                "AND OLD.submitted_at IS NOT NULL AND OLD.http_status=200 AND OLD.user_message_id IS NOT NULL) OR "
                "(OLD.state='EVIDENCE_DURABLE' AND NEW.state IN ('FINALIZED','REJECTED'))"
                ") "
                "BEGIN SELECT RAISE(ABORT, 'invalid WorkItem submit receipt state transition'); END"
            )
            # Recreate after the additive migration so the trigger always
            # protects the session-link identity on old and new databases.
            conn.execute("DROP TRIGGER IF EXISTS trg_work_item_submit_receipt_identity_immutable")
            conn.execute(
                "CREATE TRIGGER trg_work_item_submit_receipt_identity_immutable "
                "BEFORE UPDATE ON chatgpt_work_item_submit_receipts "
                "WHEN OLD.attempt_id != NEW.attempt_id OR OLD.job_id != NEW.job_id "
                "OR OLD.work_item_id != NEW.work_item_id OR OLD.tenant_id != NEW.tenant_id "
                "OR OLD.principal_id != NEW.principal_id OR OLD.account != NEW.account "
                "OR OLD.conversation_id != NEW.conversation_id "
                "OR OLD.session_link_id IS NOT NEW.session_link_id OR OLD.created_at != NEW.created_at "
                "BEGIN SELECT RAISE(ABORT, 'WorkItem submit receipt identity is immutable'); END"
            )
            conn.execute("DROP TRIGGER IF EXISTS trg_work_item_submit_receipt_submission_immutable")
            conn.execute(
                "CREATE TRIGGER trg_work_item_submit_receipt_submission_immutable "
                "BEFORE UPDATE ON chatgpt_work_item_submit_receipts "
                "WHEN (OLD.user_message_id IS NOT NULL AND OLD.user_message_id IS NOT NEW.user_message_id) "
                "OR (OLD.submitted_at IS NOT NULL AND OLD.submitted_at IS NOT NEW.submitted_at) "
                "OR (OLD.http_status IS NOT NULL AND OLD.http_status IS NOT NEW.http_status) "
                "BEGIN SELECT RAISE(ABORT, 'WorkItem submit acceptance checkpoint is immutable'); END"
            )
            # The durable POST marker divides safe pre-send recovery from an
            # ambiguous remote side effect. PREPARED has not crossed the POST
            # boundary and may be re-queued; POST_STARTED must never replay.
            # Legacy queued creates have not been claimed; seed their PREPARED
            # receipt. Running legacy creates are intentionally not upgraded to
            # PREPARED because their remote POST certainty cannot be reconstructed.
            missing_create_jobs = conn.execute(
                "SELECT job_id,tenant_id,principal_id,requested_account,created_at FROM chatgpt_jobs "
                "WHERE operation='session.create' AND status='queued' AND active_attempt_id IS NULL AND requested_account IS NOT NULL"
            ).fetchall()
            for missing in missing_create_jobs:
                aid = "sca_" + uuid.uuid4().hex
                conn.execute("INSERT INTO chatgpt_session_create_attempts(attempt_id,job_id,created_at) VALUES(?,?,?)",
                             (aid, missing["job_id"], missing["created_at"]))
                conn.execute("INSERT INTO chatgpt_session_create_receipts(attempt_id,job_id,tenant_id,principal_id,requested_account,state,created_at) VALUES(?,?,?,?,?,'PREPARED',?)",
                             (aid, missing["job_id"], missing["tenant_id"], missing["principal_id"], missing["requested_account"], missing["created_at"]))
                conn.execute("UPDATE chatgpt_jobs SET active_attempt_id=? WHERE job_id=?", (aid, missing["job_id"]))
            # A create that has not crossed the durable POST marker is safe to
            # replay. Once POST_STARTED exists, restart recovery must never POST.
            conn.execute(
                "UPDATE chatgpt_jobs SET status='queued',started_at=NULL,completed_at=NULL,"
                "outcome_unknown=0,error_json=NULL WHERE status='running' AND (phase IS NULL OR phase!='harvesting') AND operation='session.create' "
                "AND EXISTS (SELECT 1 FROM chatgpt_session_create_receipts r "
                "WHERE r.job_id=chatgpt_jobs.job_id AND r.attempt_id=chatgpt_jobs.active_attempt_id AND r.state='PREPARED')"
            )
            conn.execute(
                "UPDATE chatgpt_session_create_receipts SET state='OUTCOME_UNKNOWN' "
                "WHERE state='POST_STARTED' AND EXISTS (SELECT 1 FROM chatgpt_jobs j "
                "WHERE j.job_id=chatgpt_session_create_receipts.job_id AND j.active_attempt_id=chatgpt_session_create_receipts.attempt_id AND j.status='running')"
            )
            now = _now()
            conn.execute(
                "UPDATE chatgpt_jobs SET status='queued',started_at=NULL,completed_at=NULL,"
                "outcome_unknown=0,error_json=NULL WHERE status='running' AND (phase IS NULL OR phase!='harvesting') "
                "AND operation='work_item.submit.v1' AND EXISTS ("
                "SELECT 1 FROM chatgpt_work_item_submit_receipts r "
                "WHERE r.job_id=chatgpt_jobs.job_id AND r.state='PREPARED')"
            )
            conn.execute(
                "UPDATE chatgpt_jobs SET status='queued',started_at=NULL,completed_at=NULL,"
                "outcome_unknown=0,error_json=NULL WHERE status IN ('running','failed') "
                "AND operation='work_item.submit.v1' AND EXISTS ("
                "SELECT 1 FROM chatgpt_work_item_submit_receipts r "
                "WHERE r.job_id=chatgpt_jobs.job_id "
                "AND ((chatgpt_jobs.status='running' AND r.state='POST_STARTED') OR "
                "(chatgpt_jobs.status='failed' AND chatgpt_jobs.outcome_unknown=1 AND r.state='OUTCOME_UNKNOWN')) "
                "AND r.submitted_at IS NOT NULL AND r.http_status=200 AND r.user_message_id IS NOT NULL)"
            )
            conn.execute(
                "UPDATE chatgpt_jobs SET status='failed',completed_at=?,outcome_unknown=0,error_json=? "
                "WHERE status='running' AND (phase IS NULL OR phase!='harvesting') AND operation='work_item.submit.v1' AND EXISTS ("
                "SELECT 1 FROM chatgpt_work_item_submit_receipts r "
                "WHERE r.job_id=chatgpt_jobs.job_id AND r.state='EVIDENCE_DURABLE')",
                (now, json.dumps({"code": "FINALIZATION_PENDING", "retryable": True})),
            )
            conn.execute(
                "UPDATE chatgpt_jobs SET status='failed',completed_at=?,outcome_unknown=0,error_json=? "
                "WHERE status='running' AND (phase IS NULL OR phase!='harvesting') AND operation='work_item.submit.v1' AND EXISTS ("
                "SELECT 1 FROM chatgpt_work_item_submit_receipts r "
                "WHERE r.job_id=chatgpt_jobs.job_id AND r.state='NOT_SUBMITTED')",
                (now, json.dumps({"code": "NOT_SUBMITTED", "retryable": False})),
            )
            conn.execute(
                "UPDATE chatgpt_jobs SET status='failed',completed_at=?,outcome_unknown=1,error_json=? "
                "WHERE status='running' AND (phase IS NULL OR phase!='harvesting') AND (operation!='work_item.submit.v1' OR NOT EXISTS ("
                "SELECT 1 FROM chatgpt_work_item_submit_receipts r "
                "WHERE r.job_id=chatgpt_jobs.job_id AND r.state IN "
                "('PREPARED','EVIDENCE_DURABLE','NOT_SUBMITTED'))) ",
                (now, json.dumps({"code": "OUTCOME_UNKNOWN", "retryable": False})),
            )
            finalized_creates = conn.execute(
                "SELECT j.job_id,j.prompt_path,c.conversation_id,c.account FROM chatgpt_jobs j "
                "JOIN chatgpt_session_create_receipts c ON c.job_id=j.job_id AND c.attempt_id=j.active_attempt_id "
                "WHERE j.operation='session.create' AND j.status IN ('running','failed') "
                "AND c.state='FINALIZED' AND c.conversation_id IS NOT NULL"
            ).fetchall()
            for finalized in finalized_creates:
                conn.execute(
                    "UPDATE chatgpt_jobs SET status='succeeded',conversation_id=?,resolved_account=?,"
                    "result_json=?,completed_at=?,outcome_unknown=0,error_json=NULL "
                    "WHERE job_id=? AND status IN ('running','failed')",
                    (finalized["conversation_id"], finalized["account"], json.dumps({
                        "conversation_id": finalized["conversation_id"],
                        "account": finalized["account"], "reply_state": "captured",
                        "receipt_durable": True,
                    }), now, finalized["job_id"]),
                )
                if finalized["prompt_path"] and self._cleanup_prompt_file(finalized["prompt_path"]):
                    conn.execute(
                        "UPDATE chatgpt_jobs SET prompt_path=NULL WHERE job_id=? AND prompt_path=?",
                        (finalized["job_id"], finalized["prompt_path"]),
                    )
            conn.execute(
                "UPDATE chatgpt_job_reconciliations "
                "SET state='completed',lease_holder=NULL,lease_fencing_token=NULL,updated_at=? "
                "WHERE state='outcome_unknown' AND EXISTS ("
                "SELECT 1 FROM chatgpt_jobs j "
                "WHERE j.job_id=chatgpt_job_reconciliations.job_id "
                "AND j.status='succeeded')",
                (now,),
            )
            conn.execute(
                "UPDATE chatgpt_jobs SET status='queued',started_at=NULL,completed_at=NULL,"
                "outcome_unknown=0,error_json=NULL WHERE status='failed' AND operation='session.create' "
                "AND outcome_unknown=1 AND EXISTS ("
                "SELECT 1 FROM chatgpt_session_create_receipts r WHERE r.job_id=chatgpt_jobs.job_id AND r.attempt_id=chatgpt_jobs.active_attempt_id "
                "AND r.state IN ('SUBMITTED','OUTCOME_UNKNOWN') AND r.submitted_at IS NOT NULL "
                "AND r.http_status=200 AND r.user_message_id IS NOT NULL) "
                "AND NOT EXISTS (SELECT 1 FROM chatgpt_job_reconciliations r "
                "WHERE r.job_id = chatgpt_jobs.job_id AND r.state = 'outcome_unknown')"
            )
            conn.execute(
                "UPDATE chatgpt_work_item_submit_receipts SET state='OUTCOME_UNKNOWN' "
                "WHERE state='POST_STARTED' AND EXISTS ("
                "SELECT 1 FROM chatgpt_jobs j WHERE j.job_id=chatgpt_work_item_submit_receipts.job_id "
                "AND j.status='failed' AND j.outcome_unknown=1)"
            )
            conn.execute(
                "UPDATE chatgpt_jobs SET harvest_after=? WHERE status='running' AND phase='harvesting'",
                (_now(),),
            )
            stale_rows = conn.execute(
                "SELECT job_id, prompt_path FROM chatgpt_jobs WHERE status IN ('succeeded','failed') AND prompt_path IS NOT NULL AND operation NOT IN ('work_item.submit.v1','session.create')"
            ).fetchall()
            if stale_rows:
                for stale in stale_rows:
                    sp = stale["prompt_path"]
                    if sp:
                        try:
                            Path(sp).unlink(missing_ok=True)
                        except OSError as exc:
                            logger.warning("prompt_cleanup_failed job_id=%s stage=startup_recovery exc=%s", stale["job_id"], type(exc).__name__)
                conn.execute("UPDATE chatgpt_jobs SET prompt_path=NULL WHERE status IN ('succeeded','failed') AND prompt_path IS NOT NULL AND operation NOT IN ('work_item.submit.v1','session.create')")

        if legacy_database_path:
            legacy = Path(legacy_database_path)
            if legacy.is_file():
                try:
                    src = sqlite3.connect(f"file:{legacy}?mode=ro", uri=True, timeout=3)
                    src.row_factory = sqlite3.Row
                    with self._db_lock, self._connect() as dst:
                        marker = dst.execute(
                            "SELECT 1 FROM chatgpt_migrations WHERE name='legacy_sender_gateway_v1'"
                        ).fetchone()
                        if not marker:
                            owner_rows = []
                            health_rows = []
                            if src.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_owners'").fetchone():
                                owner_rows = src.execute("SELECT conversation_id,tenant_id,principal_id,account,created_at FROM session_owners").fetchall()
                                dst.executemany("INSERT OR IGNORE INTO chatgpt_session_owners VALUES(?,?,?,?,?)", [tuple(row) for row in owner_rows])
                            if src.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='account_health'").fetchone():
                                health_rows = src.execute("SELECT account,state,reason,updated_at FROM account_health").fetchall()
                                dst.executemany("INSERT OR REPLACE INTO chatgpt_account_health VALUES(?,?,?,?)", [tuple(row) for row in health_rows])
                            dst.execute(
                                "INSERT INTO chatgpt_migrations VALUES(?,?,?,?,?)",
                                ("legacy_sender_gateway_v1", str(legacy), _now(), len(owner_rows), len(health_rows)),
                            )
                    src.close()
                except sqlite3.Error as exc:
                    raise SessionOpsError("DEPENDENCY_UNAVAILABLE", "legacy session metadata migration failed") from exc

    def _load_cli(self):
        sys.path.insert(0, str(self.repository_root))
        cli = importlib.import_module("scripts.chatgpt_send")
        cli.BASE = str(self.runtime_dir)
        # Credential discovery rejects symlinked credential files with
        # O_NOFOLLOW. Runtime account entries point into the canonical vault,
        # so AUTH_BASE must resolve the vault itself, not the runtime links.
        cli.AUTH_BASE = str(self.accounts_dir.parent)
        cli.ROTATION_FILE = str(self.runtime_dir / "account-rotation.json")
        cli.CONV_MAP_FILE = str(self.runtime_dir / "conv-accounts.json")
        cli.ANON_SESSIONS_FILE = str(self.runtime_dir / "anon-sessions.json")
        cli.PROXY_FILE = str(self.runtime_dir / "proxy.json")
        # Do not replace cli.ChatGPTAPI: scripts.chatgpt_send is imported by
        # other callers and tests in this process. Its native account-aware
        # constructor already resolves runtime_dir/accounts/acctN correctly.
        return cli

    def _read_emergency_quarantine(self):
        """Read and validate the private marker; return only unexpired deadlines."""
        path = self._emergency_quarantine_path
        try:
            info = path.lstat()
        except FileNotFoundError as exc:
            if os.path.lexists(path):
                raise SessionOpsError(
                    "DEPENDENCY_UNAVAILABLE",
                    "emergency account quarantine is a dangling link; refusing startup",
                ) from exc
            return {}
        except OSError as exc:
            raise SessionOpsError(
                "DEPENDENCY_UNAVAILABLE",
                "emergency account quarantine cannot be inspected; refusing startup",
            ) from exc
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o077
        ):
            raise SessionOpsError(
                "DEPENDENCY_UNAVAILABLE",
                "emergency account quarantine has unsafe type/owner/mode; refusing startup",
            )
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise SessionOpsError(
                "DEPENDENCY_UNAVAILABLE",
                "emergency account quarantine is unreadable; refusing startup",
            ) from exc
        if (
            not isinstance(raw, dict)
            or type(raw.get("version")) is not int
            or raw.get("version") != 1
            or not isinstance(raw.get("accounts"), dict)
        ):
            raise SessionOpsError(
                "DEPENDENCY_UNAVAILABLE",
                "emergency account quarantine has an invalid schema; refusing startup",
            )
        now = time.time()
        max_deadline = now + float(self._cli.COOLDOWN_429) + 5.0
        deadlines = {}
        for account, item in raw["accounts"].items():
            if not isinstance(account, str) or not re.fullmatch(r"acct[1-9][0-9]*", account) or not isinstance(item, dict):
                raise SessionOpsError(
                    "DEPENDENCY_UNAVAILABLE",
                    "emergency account quarantine has an invalid entry; refusing startup",
                )
            value = item.get("until")
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise SessionOpsError(
                    "DEPENDENCY_UNAVAILABLE",
                    "emergency account quarantine has a non-numeric deadline; refusing startup",
                )
            try:
                deadline = float(value)
            except OverflowError as exc:
                raise SessionOpsError(
                    "DEPENDENCY_UNAVAILABLE",
                    "emergency account quarantine has an out-of-range deadline; refusing startup",
                ) from exc
            if not math.isfinite(deadline) or deadline < 0 or deadline > max_deadline:
                raise SessionOpsError(
                    "DEPENDENCY_UNAVAILABLE",
                    "emergency account quarantine has an invalid deadline; refusing startup",
                )
            if "reason" in item and not isinstance(item["reason"], str):
                raise SessionOpsError(
                    "DEPENDENCY_UNAVAILABLE",
                    "emergency account quarantine has an invalid reason; refusing startup",
                )
            if deadline > now:
                deadlines[account] = deadline
        return deadlines

    def _refresh_emergency_quarantine(self):
        marker = str(self._emergency_quarantine_path)
        with self._cli._file_lock(marker):
            deadlines = self._read_emergency_quarantine()
        self._emergency_quarantine_deadlines = deadlines
        self._emergency_unavailable_accounts = set(deadlines)

    def _load_emergency_quarantine(self):
        """Load emergency state and refuse startup after an unpersistable quarantine."""
        if os.path.lexists(self._quarantine_fatal_path):
            raise SessionOpsError(
                "DEPENDENCY_UNAVAILABLE",
                "a prior account quarantine could not be persisted; operator recovery is required",
            )
        self._refresh_emergency_quarantine()

    def _persist_emergency_quarantine(self):
        marker = str(self._emergency_quarantine_path)
        with self._cli._file_lock(marker):
            merged = self._read_emergency_quarantine()
            now = time.time()
            for account, deadline in self._emergency_quarantine_deadlines.items():
                if deadline > now:
                    merged[account] = deadline
            self._emergency_quarantine_deadlines = merged
            self._emergency_unavailable_accounts = set(merged)
            payload = {
                "version": 1,
                "accounts": {
                    account: {
                        "until": deadline,
                        "reason": "cooldown persistence failed",
                    }
                    for account, deadline in merged.items()
                },
            }
            self._cli._atomic_write(
                marker,
                json.dumps(payload, ensure_ascii=False, sort_keys=True),
            )

    def _persist_quarantine_fatal_marker(self, account: str, reason: str):
        """Best-effort independent startup interlock when both normal stores fail."""
        payload = json.dumps({
            "account": account,
            "reason": reason,
            "created_at": _now(),
        }, ensure_ascii=False).encode("utf-8")
        fd = os.open(
            self._quarantine_fatal_path,
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        try:
            os.write(fd, payload)
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            directory_fd = os.open(self.runtime_dir, os.O_RDONLY)
        except OSError:
            directory_fd = None
        if directory_fd is not None:
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)

    def _credential_fingerprint_with_mtime(self, account: str) -> tuple[str, float] | None:
        import hashlib
        import re
        import stat

        if not re.fullmatch(r"acct[1-9][0-9]*", str(account)):
            return None

        if self.accounts_dir.is_symlink():
            return None

        source = self.accounts_dir / account

        if account == "acct1" and not source.is_dir():
            source = self.accounts_dir.parent
            if source.is_symlink():
                return None

        if source.is_symlink() or not source.is_dir():
            return None

        digest = hashlib.sha256()
        max_mtime = 0.0

        for filename in ("access_token.txt", "cookies.json"):
            path = source / filename
            fd = None

            try:
                fd = os.open(
                    path,
                    os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
                )
                st = os.fstat(fd)

                if not stat.S_ISREG(st.st_mode):
                    return None

                digest.update(filename.encode("utf-8") + b"\0")
                digest.update(str(st.st_size).encode("ascii") + b"\0")

                with os.fdopen(fd, "rb") as handle:
                    fd = None
                    while True:
                        chunk = handle.read(65536)
                        if not chunk:
                            break
                        digest.update(chunk)

                max_mtime = max(max_mtime, st.st_mtime)

            except OSError:
                return None
            finally:
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass

        return digest.hexdigest(), max_mtime

    _QUARANTINE_LOCK_RETRY_DELAYS = (0.05, 0.1, 0.2, 0.4, 0.8)

    @staticmethod
    def _is_sqlite_lock_error(exc: BaseException) -> bool:
        if not isinstance(exc, sqlite3.OperationalError):
            return False
        message = str(exc).lower()
        return "locked" in message or "busy" in message

    def _is_account_durably_quarantined(self, account: str) -> bool:
        try:
            with self._db_lock, self._connect() as conn:
                row = conn.execute(
                    "SELECT state FROM chatgpt_account_health WHERE account = ?",
                    (account,),
                ).fetchone()
            return bool(
                row is not None
                and row["state"] in ("auth_unavailable", "operator_disabled")
            )
        except Exception:
            return False

    def _mark_account_auth_unavailable(self, account: str, reason: str) -> bool:
        """Durably exclude an account after an authoritative upstream 401."""
        if not account or not re.fullmatch(r"acct[1-9][0-9]*", str(account)):
            return False
        updated_at = _now()
        try:
            persisted = False
            max_attempts = len(self._QUARANTINE_LOCK_RETRY_DELAYS) + 1
            for attempt in range(max_attempts):
                try:
                    with self._db_lock, self._connect() as conn:
                        conn.execute(
                            """INSERT INTO chatgpt_account_health(account,state,reason,updated_at)
                               VALUES(?, 'auth_unavailable', ?, ?)
                               ON CONFLICT(account) DO UPDATE SET
                                   state=CASE WHEN chatgpt_account_health.state='operator_disabled'
                                              THEN chatgpt_account_health.state ELSE 'auth_unavailable' END,
                                   reason=CASE WHEN chatgpt_account_health.state='operator_disabled'
                                               THEN chatgpt_account_health.reason ELSE excluded.reason END,
                                   updated_at=excluded.updated_at""",
                            (account, reason, updated_at),
                        )
                    persisted = True
                    break
                except Exception as exc:
                    if not self._is_sqlite_lock_error(exc):
                        raise
                    if attempt < len(self._QUARANTINE_LOCK_RETRY_DELAYS):
                        delay = self._QUARANTINE_LOCK_RETRY_DELAYS[attempt]
                        logger.warning(
                            "chatgpt_account_auth_unavailable_write_locked_retrying "
                            "account=%s attempt=%d/%d delay_s=%.2f error=%s",
                            account,
                            attempt + 1,
                            max_attempts,
                            delay,
                            exc,
                        )
                        time.sleep(delay)
                        continue
                    if self._is_account_durably_quarantined(account):
                        logger.warning(
                            "chatgpt_account_auth_unavailable_write_locked_but_already_persisted "
                            "account=%s reason=%s",
                            account,
                            reason,
                        )
                        break
                    raise
            if persisted:
                logger.warning(
                    "chatgpt_account_marked_auth_unavailable account=%s reason=%s",
                    account,
                    reason,
                )
            try:
                rotation_reason = f"HTTP 401 auth_unavailable: {reason}"
                rotation = self._cli.mutate_rotation(
                    lambda state: self._cli.mark_unavailable(
                        state, account, rotation_reason
                    )
                )
                if (
                    not isinstance(rotation, dict)
                    or account not in rotation.get("unavailable", {})
                ):
                    logger.warning(
                        "chatgpt_account_rotation_unavailable_sync_failed account=%s",
                        account,
                    )
            except Exception:
                logger.warning(
                    "chatgpt_account_rotation_unavailable_sync_failed account=%s",
                    account,
                    exc_info=True,
                )

            try:
                fp_info = self._credential_fingerprint_with_mtime(account)
            except Exception:
                fp_info = None

            if fp_info is not None:
                with self._auth_recovery_lock:
                    self._auth_recovery_seen_fingerprints[account] = fp_info[0]

            return True
        except Exception:
            # A 401 is authoritative. If the durable health transition cannot
            # be recorded, fail closed for all future account admissions.
            self._emergency_unavailable_accounts.add(account)
            self._quarantine_storage_failed = True
            try:
                self._persist_quarantine_fatal_marker(account, reason)
            except Exception:
                pass
            print(
                "CRITICAL: account auth failure could not be persisted; "
                "all subsequent ChatGPT account admissions are disabled",
                file=sys.stderr,
                flush=True,
            )
            return False
