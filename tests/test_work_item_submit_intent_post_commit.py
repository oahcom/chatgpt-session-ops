"""Regression test for post-commit prompt_path preservation in submit intent preparation."""
from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from tests.test_work_item_attempt_intents import db_connection, make_runtime


def test_post_commit_dispatch_failure_preserves_committed_prompt_file(tmp_path, monkeypatch):
    client, principal, work_item, conversation_id = make_runtime(tmp_path)
    try:
        def boom(_job_id):
            raise ValueError("unexpected post-commit dispatch failure")

        monkeypatch.setattr(client, "_dispatch_queued_work_item_job", boom)
        idem_key = str(uuid.uuid4())
        with pytest.raises(ValueError, match="unexpected post-commit dispatch failure"):
            client.prepare_work_item_submit_intent(
                tenant_id=principal.tenant_id,
                principal_id=principal.principal_id,
                work_item_id=work_item.work_item_id,
                conversation_id=conversation_id,
                prompt="durable prompt after commit",
                idempotency_key=idem_key,
                dispatch=True,
            )
        with db_connection(client._connect()) as conn:
            job = conn.execute(
                "SELECT job_id, status, prompt_path FROM chatgpt_jobs WHERE idempotency_key=?",
                (idem_key,),
            ).fetchone()
        assert job is not None
        assert job["status"] == "queued"
        assert job["prompt_path"]
        assert Path(job["prompt_path"]).is_file()
        ctx = client.work_item_attempt_context(job["job_id"])
        assert ctx["_prompt_text"] == "durable prompt after commit"
    finally:
        client.stop()
