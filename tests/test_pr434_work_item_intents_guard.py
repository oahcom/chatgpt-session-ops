from __future__ import annotations

import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

from tests.test_work_item_attempt_intents import db_connection, make_runtime


class TestWorkItemSubmitIntentPostCommitGuard(unittest.TestCase):
    def test_post_commit_dispatch_failure_preserves_committed_prompt_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            client, principal, work_item, conversation_id = make_runtime(tmp_path)
            try:
                def boom(_job_id):
                    raise ValueError("unexpected post-commit dispatch failure")

                with mock.patch.object(client, "_dispatch_queued_work_item_job", boom):
                    idem_key = str(uuid.uuid4())
                    with self.assertRaisesRegex(
                        ValueError, "unexpected post-commit dispatch failure"
                    ):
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
                self.assertIsNotNone(job)
                self.assertEqual(job["status"], "queued")
                self.assertTrue(job["prompt_path"])
                self.assertTrue(Path(job["prompt_path"]).is_file())
                ctx = client.work_item_attempt_context(job["job_id"])
                self.assertEqual(ctx["_prompt_text"], "durable prompt after commit")
            finally:
                client.stop()
