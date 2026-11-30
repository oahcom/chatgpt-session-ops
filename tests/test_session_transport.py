import json
import subprocess
import unittest
from pathlib import Path
from types import SimpleNamespace

from src.session_ops import wakeup


def make_state():
    return wakeup.build_wakeup_state(
        wakeup_id="wake-1",
        event_id="event-1",
        causation_id="cause-1",
        event_type="job.terminal",
        source_event_type="execution.completed",
        created_at="2026-11-30T10:00:00Z",
        work_item={"work_item_id": "WI-1"},
        execution={},
        github={},
        memory={},
        routing={"chain_depth": 0},
        decision={},
    )


def make_receipt():
    return {
        "wakeup_id": "wake-1",
        "event_id": "event-1",
        "work_item_id": "WI-1",
        "decision": "CONTINUE",
        "reason": "continue work",
        "next_role": "implementer",
        "result_ref": None,
        "expected_state": None,
    }


class FakeRunner:
    def __init__(self, stdout="", returncode=0, verdict="SENT", reply=None):
        self.stdout = stdout
        self.returncode = returncode
        self.verdict = verdict
        self.reply = reply
        self.calls = []

    def __call__(self, command, **kwargs):
        self.calls.append((command, kwargs))
        if "--check-send-log" in command:
            output = json.dumps({"verdict": self.verdict})
            return SimpleNamespace(stdout=output, stderr="", returncode=0)
        if self.reply is not None:
            saved = Path("scripts/replies/reply-test.md")
            # The reply reader is injected by the test; no filesystem write.
            self.stdout += (
                "\nsaved reply -> replies/reply-test.md (100 chars)\n"
                "NEW_CONV 6b0da60a-f54c-83ec-9220-a4b51925953c account=acct1\n"
            )
        return SimpleNamespace(
            stdout=self.stdout, stderr="", returncode=self.returncode
        )


class SessionTransportTests(unittest.TestCase):
    def run_transport(self, runner, reply_reader=None):
        return wakeup.send_session_wakeup(
            make_state(),
            work_item_id="WI-1",
            account="acct1",
            target_role="implementer",
            runner=runner,
            reply_reader=reply_reader,
        )

    def test_200_with_matching_receipt(self):
        runner = FakeRunner(
            "SEND wakeup.txt -> 200 respLen=100 in 2s",
            reply=make_receipt(),
        )
        result = self.run_transport(
            runner, lambda _path: json.dumps(make_receipt()).encode()
        )
        self.assertEqual(result["decision"], "CONTINUE")
        self.assertEqual(len(runner.calls), 2)
        command, kwargs = runner.calls[0]
        self.assertIn("--new", command)
        self.assertEqual(command[command.index("--account") + 1], "acct1")
        self.assertTrue(kwargs["cwd"].endswith("chatgpt-session-ops"))

    def test_200_without_saved_reply(self):
        runner = FakeRunner("SEND wakeup.txt -> 200 respLen=100 in 2s")
        with self.assertRaises(wakeup.TransportFailure) as caught:
            self.run_transport(runner)
        self.assertEqual(caught.exception.code, wakeup.FAIL_ARCHIVE_MISSING)
        self.assertTrue(caught.exception.retryable)

    def test_429_is_retryable(self):
        failure = wakeup.classify_send_failure(
            "SEND wakeup.txt -> 429 respLen=83 in 4s", 1, "NOT_SENT"
        )
        self.assertEqual(failure.code, wakeup.FAIL_RATE_LIMIT)
        self.assertTrue(failure.retryable)

    def test_413_is_permanent(self):
        failure = wakeup.classify_send_failure(
            "SEND wakeup.txt -> 413 respLen=83 in 1s", 1, "NOT_SENT"
        )
        self.assertEqual(failure.code, wakeup.FAIL_CONTENT_TOO_LARGE)
        self.assertFalse(failure.retryable)

    def test_subprocess_timeout_is_retryable(self):
        def timeout_runner(command, **kwargs):
            raise subprocess.TimeoutExpired(command, kwargs.get("timeout"))
        with self.assertRaises(wakeup.TransportFailure) as caught:
            self.run_transport(FakeRunner())  # replace below with direct timeout
        # Explicitly exercise the CLI runner timeout.
        with self.assertRaises(wakeup.TransportFailure) as caught:
            wakeup._run_session_transport(
                wakeup.build_transport_input(
                    make_state(), work_item_id="WI-1",
                    account="acct1", target_role="implementer",
                ),
                runner=timeout_runner,
            )
        self.assertEqual(caught.exception.code, wakeup.FAIL_TIMEOUT)
        self.assertTrue(caught.exception.retryable)

    def test_receipt_identity_mismatch_is_permanent(self):
        receipt = make_receipt()
        receipt["event_id"] = "another-event"
        runner = FakeRunner(
            "SEND wakeup.txt -> 200 respLen=100 in 2s",
            reply=receipt,
        )
        with self.assertRaises(wakeup.TransportFailure) as caught:
            self.run_transport(runner, lambda _path: json.dumps(receipt))
        self.assertEqual(caught.exception.code, wakeup.FAIL_RECEIPT_INVALID)
        self.assertFalse(caught.exception.retryable)

    def test_truncated_verdict(self):
        failure = wakeup.classify_send_failure(
            "SEND_TRUNCATED pfile=wakeup.txt st=200 bytes=100",
            3, "TRUNCATED",
        )
        self.assertEqual(failure.code, wakeup.FAIL_TRUNCATED)
        self.assertTrue(failure.retryable)

    def test_in_flight_verdict(self):
        failure = wakeup.classify_send_failure("", 1, "IN_FLIGHT")
        self.assertEqual(failure.code, wakeup.FAIL_IN_FLIGHT)
        self.assertTrue(failure.retryable)

    def test_not_sent_verdict(self):
        failure = wakeup.classify_send_failure("", 1, "NOT_SENT")
        self.assertEqual(failure.code, wakeup.FAIL_NOT_SENT)
        self.assertTrue(failure.retryable)

    def test_401_authentication_is_permanent(self):
        failure = wakeup.classify_send_failure(
            "SEND wakeup.txt -> 401 respLen=10 in 1s", 1
        )
        self.assertEqual(failure.code, wakeup.FAIL_AUTH_INVALID)
        self.assertFalse(failure.retryable)

    def test_403_pow_risk_is_retryable(self):
        failure = wakeup.classify_send_failure(
            "SEND wakeup.txt -> 403 respLen=10 in 1s", 1
        )
        self.assertEqual(failure.code, wakeup.FAIL_POW_RISK)
        self.assertTrue(failure.retryable)


if __name__ == "__main__":
    unittest.main()
