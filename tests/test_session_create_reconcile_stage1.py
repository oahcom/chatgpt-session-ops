"""Regression tests for Track D Stage 1 session_create_reconciliation refactor."""
from __future__ import annotations

import contextlib
import hashlib
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.session_ops.chatgpt_direct_client import SessionOpsError
from src.session_ops.direct_client_pkg.session_create_reconciliation import SessionCreateReconciliationMixin


def test_verify_finalized_create_archive_validates_digest_and_rejects_symlink(tmp_path):
    archive = tmp_path / "reply.txt"
    payload = b"verified assistant reply"
    archive.write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()
    receipt = {
        "conversation_id": "11111111-1111-4111-8111-111111111111",
        "archive_path": str(archive),
        "archive_sha256": digest,
        "archive_size": len(payload),
    }

    out = SessionCreateReconciliationMixin._verify_finalized_create_archive(receipt, "acct1")
    assert out["reply_state"] == "archive_verified_recovery"
    assert out["conversation_id"] == receipt["conversation_id"]

    tampered = dict(receipt, archive_sha256="0" * 64)
    with pytest.raises(SessionOpsError, match="digest mismatch"):
        SessionCreateReconciliationMixin._verify_finalized_create_archive(tampered, "acct1")

    link = tmp_path / "reply_link.txt"
    link.symlink_to(archive)
    symlink_receipt = dict(receipt, archive_path=str(link))
    with pytest.raises(SessionOpsError, match="unavailable"):
        SessionCreateReconciliationMixin._verify_finalized_create_archive(symlink_receipt, "acct1")


def test_reconcile_session_create_rejects_boolean_false_status_as_transient_retry(tmp_path):
    class _BoolStatusError(RuntimeError):
        status = False

    class _DummyReconciler(SessionCreateReconciliationMixin):
        def __init__(self, conn, cli):
            self._conn = conn
            self._cli = cli
            self.enable_async_harvest = True

        @contextlib.contextmanager
        def _connect(self):
            yield self._conn

        def _get_harvest_cooldown_until(self, account):
            return 0.0

        def _get_harvest_rate_limit_generation(self, account):
            return 1

        def _get_harvest_account_min_interval_seconds(self):
            return 1.0

    prompt_file = tmp_path / "prompt.md"
    prompt_file.write_text("hello", encoding="utf-8")

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE chatgpt_jobs (job_id TEXT, status TEXT, prompt_path TEXT, active_attempt_id TEXT, harvest_attempts INTEGER)"
    )
    conn.execute(
        "CREATE TABLE chatgpt_session_create_receipts "
        "(job_id TEXT, attempt_id TEXT, account TEXT, state TEXT, user_message_id TEXT, submitted_at TEXT, http_status INTEGER, conversation_id TEXT, archive_path TEXT, archive_sha256 TEXT, archive_size INTEGER)"
    )
    conn.execute(
        "INSERT INTO chatgpt_jobs VALUES ('cgj_bool', 'running', ?, 'att_1', 0)",
        (str(prompt_file),),
    )
    conn.execute(
        "INSERT INTO chatgpt_session_create_receipts VALUES ('cgj_bool', 'att_1', 'acct1', 'SUBMITTED', '22222222-2222-4222-8222-222222222222', '2026-12-09T00:00:00Z', 200, NULL, NULL, NULL, NULL)"
    )
    row = conn.execute("SELECT * FROM chatgpt_jobs WHERE job_id='cgj_bool'").fetchone()

    fake_cli = SimpleNamespace(
        ChatGPTAPI=lambda account: SimpleNamespace(account=account, session=None),
        load_prompt_text=lambda path: Path(path).read_text(encoding="utf-8"),
        reconcile_session_create=lambda *a, **kw: (_ for _ in ()).throw(_BoolStatusError("bool status")),
    )
    reconciler = _DummyReconciler(conn, fake_cli)
    try:
        with pytest.raises(SessionOpsError) as exc_info:
            reconciler._reconcile_session_create(row, skip_submit_lock=True)
        assert exc_info.value.code == "OUTCOME_UNKNOWN"
        assert exc_info.value.status is False
    finally:
        conn.close()
