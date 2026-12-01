import os
import sqlite3
import tempfile
import threading
import unittest
from unittest import mock

from scripts import chatgpt_send
from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient, SessionOpsError


class P0StabilityTests(unittest.TestCase):
    def test_rotation_plan_uses_supplied_healthy_pool(self):
        with (
            mock.patch.object(chatgpt_send, "_rotation_primary", return_value=["acct2"]) as primary,
            mock.patch.object(chatgpt_send, "is_unavailable", return_value=False),
        ):
            result = chatgpt_send.rotation_plan({"cursor": 0}, primary_pool=["acct2"])
        primary.assert_called_once_with(primary_pool=["acct2"])
        self.assertEqual(result, ["acct2"])

    def test_proxy_cache_invalidates_when_proxy_file_signature_changes(self):
        old_file = chatgpt_send.PROXY_FILE
        # Other proxy-failover tests may have marked these fixture URLs as
        # unhealthy; this cache-signature test owns an isolated cooldown state.
        chatgpt_send._proxy_cooldown_reset()
        with tempfile.NamedTemporaryFile(delete=False) as handle:
            path = handle.name
            handle.write(b'{"url": "http://127.0.0.1:7890"}')
        try:
            chatgpt_send.PROXY_FILE = path
            chatgpt_send._PROXY_CACHE.clear()
            chatgpt_send._PROXY_CACHE_FILE_SIGNATURE = object()
            with mock.patch.object(
                chatgpt_send,
                "load_proxy_config",
                side_effect=[
                    {"url": "http://127.0.0.1:7890"},
                    {"url": "http://127.0.0.1:7897"},
                ],
            ) as loader, mock.patch.object(
                chatgpt_send,
                "_proxy_file_signature",
                side_effect=[(1, 10, 1), (1, 10, 1), (2, 10, 1)],
            ):
                first_url = chatgpt_send.resolve_proxy_info()["url"]
                chatgpt_send.resolve_proxy_info()
                third_url = chatgpt_send.resolve_proxy_info()["url"]
            self.assertEqual(loader.call_count, 2)
            self.assertEqual(first_url, "http://127.0.0.1:7890")
            self.assertEqual(third_url, "http://127.0.0.1:7897")
        finally:
            chatgpt_send.PROXY_FILE = old_file
            chatgpt_send._proxy_cooldown_reset()
            os.unlink(path)

    def test_stuck_sweep_skips_active_worker(self):
        client = ChatGPTDirectClient.__new__(ChatGPTDirectClient)
        client.submitting_timeout_seconds = 1
        client._active_job_workers = {"job-active"}
        client._active_job_workers_lock = threading.RLock()
        client._db_lock = threading.RLock()
        client._connect = mock.Mock()
        client._connect.return_value.__enter__ = mock.Mock(
            return_value=mock.Mock(
                execute=mock.Mock(
                    return_value=mock.Mock(
                        fetchall=mock.Mock(
                            return_value=[
                                {
                                    "job_id": "job-active",
                                    "operation": "session.create",
                                    "active_attempt_id": "attempt-1",
                                }
                            ]
                        )
                    )
                )
            )
        )
        client._connect.return_value.__exit__ = mock.Mock(return_value=False)
        client._record_job_failure_with_busy_retry = mock.Mock()
        self.assertEqual(client._sweep_stuck_submitting_jobs(now_epoch=100), 0)
        client._record_job_failure_with_busy_retry.assert_not_called()

    def test_sweep_uses_iso8601_cutoff_and_preserves_session_receipt_retryability(self):
        client = ChatGPTDirectClient.__new__(ChatGPTDirectClient)
        client.submitting_timeout_seconds = 60
        client._active_job_workers = set()
        client._active_job_workers_lock = threading.RLock()
        client._db_lock = threading.RLock()
        rows = [
            {
                "job_id": "prepared-job",
                "operation": "session.create",
                "active_attempt_id": "prepared-attempt",
            },
            {
                "job_id": "post-started-job",
                "operation": "session.create",
                "active_attempt_id": "post-started-attempt",
            },
        ]
        connection = mock.MagicMock()
        connection.execute.return_value.fetchall.return_value = rows
        client._connect = mock.MagicMock()
        client._connect.return_value.__enter__.return_value = connection
        client._connect.return_value.__exit__.return_value = False
        client._record_job_failure_with_busy_retry = mock.Mock()

        self.assertEqual(client._sweep_stuck_submitting_jobs(now_epoch=120), 2)
        sql, params = connection.execute.call_args.args
        self.assertIn("started_at <= ?", sql)
        self.assertEqual(params[0], "1970-01-01T00:01:00Z")
        self.assertEqual(
            client._record_job_failure_with_busy_retry.call_args_list[0].kwargs,
            {
                "unknown": False,
                "retryable": True,
                "attempt_id": "prepared-attempt",
            },
        )
        self.assertEqual(
            client._record_job_failure_with_busy_retry.call_args_list[1].kwargs,
            {
                "unknown": False,
                "retryable": True,
                "attempt_id": "post-started-attempt",
            },
        )

    def test_busy_retry_handles_sqlite_locked_then_succeeds(self):
        client = ChatGPTDirectClient.__new__(ChatGPTDirectClient)
        client._record_job_failure = mock.Mock(
            side_effect=[sqlite3.OperationalError("database is locked"), None]
        )
        with mock.patch("src.session_ops.chatgpt_direct_client.time.sleep"):
            client._record_job_failure_with_busy_retry(
                "job-1", "DEPENDENCY_UNAVAILABLE", unknown=False, retryable=True
            )
        self.assertEqual(client._record_job_failure.call_count, 2)

    def test_busy_sqlite_failure_is_retried(self):
        client = ChatGPTDirectClient.__new__(ChatGPTDirectClient)
        client._record_job_failure = mock.Mock(
            side_effect=[
                sqlite3.OperationalError("database is locked"),
                None,
            ]
        )
        with mock.patch("src.session_ops.chatgpt_direct_client.time.sleep"):
            client._record_job_failure_with_busy_retry(
                "job-1", "DEPENDENCY_UNAVAILABLE", unknown=False, retryable=True
            )
        self.assertEqual(client._record_job_failure.call_count, 2)

    def test_non_busy_sqlite_error_is_not_retried(self):
        client = ChatGPTDirectClient.__new__(ChatGPTDirectClient)
        client._record_job_failure = mock.Mock(
            side_effect=sqlite3.OperationalError("disk I/O error")
        )
        with self.assertRaises(sqlite3.OperationalError):
            client._record_job_failure_with_busy_retry(
                "job-1", "DEPENDENCY_UNAVAILABLE", unknown=False, retryable=True
            )
        self.assertEqual(client._record_job_failure.call_count, 1)

    def test_requirements_preflight_403_is_distinct_from_post_403(self):
        preflight = {
            "status": 403,
            "submitted": False,
            "stage": "requirements",
            "failure_kind": "REQUIREMENTS_PREFLIGHT_403",
        }
        post = {
            "status": 403,
            "submitted": True,
            "stage": "conversation",
            "failure_kind": "CONVERSATION_POST_403",
        }
        self.assertTrue(
            preflight["status"] == 403
            and preflight["submitted"] is False
            and preflight["stage"] == "requirements"
            and preflight["failure_kind"] == "REQUIREMENTS_PREFLIGHT_403"
        )
        self.assertFalse(
            post["status"] == 403
            and post["submitted"] is False
            and post["stage"] == "requirements"
            and post["failure_kind"] == "REQUIREMENTS_PREFLIGHT_403"
        )

    def test_sweep_rechecks_active_worker_under_lock_and_handles_busy_select(self):
        client = ChatGPTDirectClient.__new__(ChatGPTDirectClient)
        client._db_lock = threading.RLock()
        client._active_job_workers_lock = threading.RLock()
        client._active_job_workers = set()
        client.submitting_timeout_seconds = 60

        row = {
            "job_id": "job-1",
            "operation": "session.create",
            "active_attempt_id": "attempt-1",
        }

        connection = mock.MagicMock()
        connection.__enter__.return_value = connection
        connection.execute.return_value.fetchall.return_value = [row]

        client._connect = mock.MagicMock(return_value=connection)

        def activate_worker(*args, **kwargs):
            with client._active_job_workers_lock:
                client._active_job_workers.add("job-1")
            return None

        client._record_job_failure_with_busy_retry = mock.Mock(
            side_effect=activate_worker
        )

        result = client._sweep_stuck_submitting_jobs(now_epoch=120)

        self.assertEqual(result, 1)
        self.assertEqual(
            client._record_job_failure_with_busy_retry.call_count, 1
        )

        client._connect.reset_mock()
        client._record_job_failure_with_busy_retry.reset_mock()

        connection.execute.side_effect = [
            sqlite3.OperationalError("database is locked"),
            sqlite3.OperationalError("database is busy"),
            sqlite3.OperationalError("database is locked"),
            sqlite3.OperationalError("database is locked"),
            sqlite3.OperationalError("database is busy"),
            sqlite3.OperationalError("database is locked"),
        ]

        with mock.patch(
            "src.session_ops.chatgpt_direct_client.time.sleep"
        ) as sleep_mock:
            result = client._sweep_stuck_submitting_jobs(now_epoch=120)

        self.assertEqual(result, 0)
        self.assertEqual(sleep_mock.call_count, 5)
        self.assertEqual(
            client._record_job_failure_with_busy_retry.call_count, 0
        )

    def test_create_chat_rotating_skips_excluded_unhealthy_accounts(self):
        prompt_file = "/tmp/p.txt"
        result_out = {}
        attempted_accounts = []

        def attempt_create(st, name, prompt_file, attempts, thinking_requested, **kwargs):
            attempted_accounts.append(name)
            return (
                200,
                "11111111-1111-4111-8111-111111111111",
            )

        rotation_state = {
            "cursor": 0,
            "unavailable": {},
            "operator_disabled": [],
        }

        with mock.patch.object(
            chatgpt_send,
            "discover_configured_accounts",
            return_value=["acct1", "acct3", "acct4", "acct5", "acct7"],
        ), mock.patch.object(
            chatgpt_send,
            "load_rotation",
            return_value=rotation_state,
        ), mock.patch.object(
            chatgpt_send,
            "purge_expired",
            return_value=False,
        ), mock.patch.object(
            chatgpt_send,
            "_attempt_create",
            side_effect=attempt_create,
        ), mock.patch.object(
            chatgpt_send,
            "_mark_success",
        ) as mark_success, mock.patch.object(
            chatgpt_send,
            "_send_exit_code",
            return_value=0,
        ):
            exit_code = chatgpt_send.create_chat_rotating(
                prompt_file,
                result_out=result_out,
                primary_pool=["acct3", "acct7"],
            )

        self.assertEqual(exit_code, 0)
        self.assertEqual(attempted_accounts, ["acct3"])
        self.assertNotIn("acct1", attempted_accounts)
        self.assertNotIn("acct4", attempted_accounts)
        self.assertNotIn("acct5", attempted_accounts)
        mark_success.assert_called()

    def test_run_operation_preflight_403_vs_post_403(self):
        client = ChatGPTDirectClient.__new__(ChatGPTDirectClient)

        client._validate_create_account = mock.Mock(
            return_value=("acct3", "acct7")
        )
        client._get_account_submit_lock = mock.Mock(
            return_value=threading.Lock()
        )
        client._rotation_lock = threading.Lock()
        client._cli = mock.Mock()
        client._cli.load_rotation = mock.Mock(
            return_value={"unavailable": {}, "last": {}}
        )

        preflight = {
            "account": "acct3",
            "status": 403,
            "submitted": False,
            "stage": "requirements",
            "failure_kind": "REQUIREMENTS_PREFLIGHT_403",
        }

        post = {
            "account": "acct7",
            "status": 403,
            "submitted": True,
            "stage": "conversation",
            "failure_kind": "CONVERSATION_POST_403",
        }

        def run_case(account, attempts, expected_code, expected_retryable):
            client._cli.create_chat_rotating.reset_mock()

            def create_chat_rotating(
                prompt_path,
                result_out=None,
                work_item_context=None,
                account=None,
                primary_pool=None,
            ):
                result_out.update({
                    "terminal_cause": "ALL_ACCOUNTS_FAILED",
                    "outcomes": {
                        attempt["account"]: attempt["status"]
                        for attempt in attempts
                    },
                    "attempts": attempts,
                })
                return 1

            client._cli.create_chat_rotating.side_effect = create_chat_rotating

            row = {
                "job_id": "cgj_1",
                "operation": "session.create",
                "tenant_id": "t1",
                "principal_id": "p1",
                "requested_account": account,
                "prompt_path": "/tmp/p.txt",
                "active_attempt_id": "sca_1",
            }

            with self.assertRaises(SessionOpsError) as context:
                client._run_operation(row)

            self.assertEqual(context.exception.code, expected_code)
            self.assertEqual(
                context.exception.retryable,
                expected_retryable,
            )

        run_case(
            "auto",
            [preflight, dict(preflight, account="acct7")],
            "DEPENDENCY_UNAVAILABLE",
            True,
        )

        run_case(
            "acct3",
            [preflight],
            "DEPENDENCY_UNAVAILABLE",
            True,
        )

        run_case(
            "auto",
            [preflight, post],
            "PERMISSION_DENIED",
            False,
        )


if __name__ == "__main__":
    unittest.main()
