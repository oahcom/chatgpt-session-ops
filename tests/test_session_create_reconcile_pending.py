import json
from pathlib import Path
from unittest.mock import Mock, patch

from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient


def test_session_create_reconcile_pending_releases_worker(tmp_path):
    accounts = tmp_path / "accounts"
    account = accounts / "acct1"
    account.mkdir(parents=True)
    (account / "cookies.json").write_text(
        json.dumps([{"name": "session", "value": "test-cookie", "domain": ".chatgpt.com"}]),
        encoding="utf-8",
    )
    (account / "access_token.txt").write_text("test-token", encoding="utf-8")
    client = ChatGPTDirectClient(
        tmp_path / "mcp.sqlite3",
        repository_root=Path(__file__).resolve().parents[1],
        accounts_dir=accounts,
        runtime_dir=tmp_path / "runtime",
    )
    try:
        with patch.object(client._executor, "submit"):
            job = client.enqueue(
                principal_id="p1",
                tenant_id="t1",
                operation="session.create",
                arguments={"account": "acct1", "prompt": "reconcile me"},
                idempotency_key="session-create-reconcile-pending",
            )

        wakeup = Mock()
        client._harvest_wakeup = wakeup

        def run_operation(_row):
            # Model the durable response-header checkpoint.
            with client._connect() as conn:
                conn.execute(
                    "UPDATE chatgpt_jobs SET phase='RECONCILE_PENDING' WHERE job_id=?",
                    (job["job_id"],),
                )
            return {
                "_reconcile_pending": True,
                "user_message_id": None,
                "http_status": 200,
            }

        client._run_operation = run_operation
        client._execute_job(job["job_id"])

        with client._connect() as conn:
            state = conn.execute(
                "SELECT status,phase,conversation_id FROM chatgpt_jobs WHERE job_id=?",
                (job["job_id"],),
            ).fetchone()

        assert tuple(state) == ("running", "RECONCILE_PENDING", None)
        wakeup.set.assert_called_once_with()
    finally:
        client.stop()
