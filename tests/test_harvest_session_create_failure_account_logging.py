from __future__ import annotations

import logging
import unittest

from src.session_ops.direct_client_pkg import harvest_memory
from src.session_ops.direct_client_pkg.common import SessionOpsError
from src.session_ops.direct_client_pkg.harvest_memory import HarvestMemoryMixin


class _FakeHarvestClient(HarvestMemoryMixin):
    def __init__(self, exc: SessionOpsError) -> None:
        self._exc = exc
        self.failed_calls: list[tuple[tuple[object, ...], dict[str, object]]] = []
        self.notified = 0
        self.waiters_notified = 0

    def _reconcile_session_create(self, row, *, conversation_id):
        raise self._exc

    def _record_job_failure_with_busy_retry(self, *args, **kwargs):
        self.failed_calls.append((args, kwargs))

    def _notify_events_dispatcher(self) -> None:
        self.notified += 1

    def _notify_job_waiters(self) -> None:
        self.waiters_notified += 1


class TestHarvestSessionCreateFailureAccountLogging(unittest.TestCase):
    def test_logs_resolved_account_on_session_create_failure(self) -> None:
        exc = SessionOpsError(
            "RESOURCE_EXHAUSTED",
            "rate limited",
            retryable=True,
        )
        client = _FakeHarvestClient(exc)
        row = {
            "job_id": "cgj_test_acct",
            "conversation_id": "conv_test_acct",
            "resolved_account": "acct7",
            "active_attempt_id": "att_1",
        }
        with self.assertLogs(harvest_memory.logger, level=logging.WARNING) as logs:
            client._harvest_session_create_one(row, attempts=1, elapsed_seconds=0.5)

        self.assertEqual(len(client.failed_calls), 1)
        self.assertEqual(client.notified, 1)
        self.assertEqual(client.waiters_notified, 1)
        self.assertTrue(
            any(
                "chatgpt_job_failed job_id=cgj_test_acct op=session.create account=acct7 "
                "code=RESOURCE_EXHAUSTED retryable=True" in msg
                for msg in logs.output
            ),
            msg=f"Unexpected warning logs: {logs.output}",
        )

    def test_logs_dash_when_resolved_account_missing(self) -> None:
        exc = SessionOpsError("INTERNAL", "boom", retryable=False)
        client = _FakeHarvestClient(exc)
        row = {
            "job_id": "cgj_test_none",
            "conversation_id": "conv_test_none",
            "resolved_account": None,
            "active_attempt_id": "att_2",
        }
        with self.assertLogs(harvest_memory.logger, level=logging.WARNING) as logs:
            client._harvest_session_create_one(row, attempts=1, elapsed_seconds=0.5)

        self.assertEqual(len(client.failed_calls), 1)
        self.assertEqual(client.notified, 1)
        self.assertEqual(client.waiters_notified, 1)
        self.assertTrue(
            any(
                "chatgpt_job_failed job_id=cgj_test_none op=session.create account=- "
                "code=INTERNAL retryable=False" in msg
                for msg in logs.output
            ),
            msg=f"Unexpected warning logs: {logs.output}",
        )


if __name__ == "__main__":
    unittest.main()
