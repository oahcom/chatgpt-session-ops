import json
import os
import subprocess
import tempfile
import unittest
from unittest.mock import patch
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
        routing={"target_role": "Implementer", "chain_depth": 0},
        decision={},
    )


def make_receipt():
    return {
        "wakeup_id": "wake-1",
        "event_id": "event-1",
        "work_item_id": "WI-1",
        "decision": "CONTINUE",
        "reason": "continue work",
        "next_role": "Reviewer",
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
        prompt_path = Path(command[-1])
        self.prompt_path = prompt_path
        self.prompt_content = prompt_path.read_text(encoding="utf-8")
        self.prompt_mode = prompt_path.stat().st_mode & 0o777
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
    @staticmethod
    def runner_stdin(kwargs):
        return kwargs.get("input")

    def run_transport(self, runner, reply_reader=None):
        return wakeup.send_session_wakeup(
            make_state(),
            work_item_id="WI-1",
            account="acct1",
            target_role="Implementer",
            runner=runner,
            reply_reader=reply_reader,
            research_gate={"classification": "SKIP_RESEARCH", "decision_status": "READY"},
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
        self.assertEqual(Path(kwargs["cwd"]).resolve(), Path(wakeup.__file__).resolve().parents[2])
        self.assertEqual(command[-2], "--new")
        self.assertTrue(command[-1].endswith(".txt"))
        self.assertEqual(self.runner_stdin(kwargs), None)
        self.assertIn("DECISION_RECEIPT_V1", runner.prompt_content)
        self.assertIn('"wakeup_id":"wake-1"', runner.prompt_content)
        self.assertEqual(runner.prompt_mode, 0o600)
        self.assertFalse(runner.prompt_path.exists())

    def test_symlinked_artifact_directory_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            real_dir = Path(temp) / "real"
            real_dir.mkdir()
            linked_dir = Path(temp) / "linked"
            linked_dir.symlink_to(real_dir, target_is_directory=True)
            runner = FakeRunner()
            transport = wakeup.build_transport_input(
                make_state(), work_item_id="WI-1", account="acct1", target_role="Implementer",
            )
            with self.assertRaises(OSError):
                wakeup._run_session_transport(transport, runner=runner, artifact_dir=linked_dir)
            self.assertEqual(runner.calls, [])

    def test_symlinked_log_target_is_rejected_without_unlinking_target(self):
        with tempfile.TemporaryDirectory() as temp:
            artifact_dir = Path(temp) / "artifacts"
            artifact_dir.mkdir(mode=0o700)
            target = Path(temp) / "outside.log"
            target.write_text("do not modify", encoding="utf-8")
            transport = wakeup.build_transport_input(
                make_state(), work_item_id="WI-1", account="acct1", target_role="Implementer",
            )
            calls = []

            def replace_log_then_return(command, **kwargs):
                calls.append(list(command))
                if "--check-send-log" in command:
                    return SimpleNamespace(stdout=json.dumps({"verdict": "SENT"}), stderr="", returncode=0)
                log_files = list(artifact_dir.glob("send-*.log"))
                self.assertEqual(len(log_files), 1)
                log_files[0].unlink()
                log_files[0].symlink_to(target)
                return SimpleNamespace(
                    stdout=("SEND wakeup.txt -> 200 respLen=100 in 2s\n"
                            "NEW_CONV 6b0da60a-f54c-83ec-9220-a4b51925953c account=acct1"),
                    stderr="", returncode=0,
                )

            with self.assertRaises(OSError):
                wakeup._run_session_transport(
                    transport, runner=replace_log_then_return, artifact_dir=artifact_dir,
                )
            self.assertEqual(target.read_text(encoding="utf-8"), "do not modify")
            self.assertEqual(len(calls), 1)  # classifier was never invoked on a replaced log

    def test_artifact_file_helper_rejects_unexpected_file_type(self):
        with tempfile.TemporaryDirectory() as temp:
            fifo = Path(temp) / "artifact.fifo"
            os.mkfifo(fifo, 0o600)
            dir_fd = os.open(temp, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
            try:
                with self.assertRaisesRegex(PermissionError, "regular file"):
                    wakeup._open_artifact_file(
                        dir_fd, fifo.name, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0), 0o600,
                    )
            finally:
                os.close(dir_fd)

    def test_200_without_saved_reply(self):
        runner = FakeRunner("SEND wakeup.txt -> 200 respLen=100 in 2s")
        with self.assertRaises(wakeup.TransportFailure) as caught:
            self.run_transport(runner)
        self.assertEqual(caught.exception.code, wakeup.FAIL_SENT_LINK_ERROR)
        self.assertFalse(caught.exception.retryable)
        self.assertEqual(caught.exception.delivery_status, "SENT_WITH_LINK_ERROR")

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

    def test_subprocess_timeout_is_outcome_unknown_and_not_retryable(self):
        def timeout_runner(command, **kwargs):
            raise subprocess.TimeoutExpired(command, kwargs.get("timeout"))
        with self.assertRaises(wakeup.TransportFailure) as caught:
            self.run_transport(FakeRunner())  # replace below with direct timeout
        # Explicitly exercise the CLI runner timeout.
        with self.assertRaises(wakeup.TransportFailure) as caught:
            wakeup._run_session_transport(
                wakeup.build_transport_input(
                    make_state(), work_item_id="WI-1",
                    account="acct1", target_role="Implementer",
                ),
                runner=timeout_runner,
            )
        self.assertEqual(caught.exception.code, wakeup.FAIL_OUTCOME_UNKNOWN)
        self.assertFalse(caught.exception.retryable)
        self.assertEqual(caught.exception.delivery_status, "OUTCOME_UNKNOWN")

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
        self.assertEqual(failure.code, wakeup.FAIL_OUTCOME_UNKNOWN)
        self.assertFalse(failure.retryable)
        self.assertEqual(failure.delivery_status, "OUTCOME_UNKNOWN")

    def test_in_flight_verdict(self):
        failure = wakeup.classify_send_failure("", 1, "IN_FLIGHT")
        self.assertEqual(failure.code, wakeup.FAIL_OUTCOME_UNKNOWN)
        self.assertFalse(failure.retryable)
        self.assertEqual(failure.delivery_status, "OUTCOME_UNKNOWN")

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


    def test_real_cli_argv_prompt_file_timeout_and_cleanup_on_exception(self):
        observed = {}

        def timeout_runner(command, **kwargs):
            observed["command"] = list(command)
            observed["kwargs"] = dict(kwargs)
            prompt = Path(command[-1])
            observed["prompt_exists"] = prompt.is_file()
            observed["prompt_mode"] = prompt.stat().st_mode & 0o777
            observed["prompt"] = prompt.read_text(encoding="utf-8")
            raise subprocess.TimeoutExpired(command, kwargs["timeout"], output=b"NEW_CONV 123e4567-e89b-12d3-a456-426614174000 account=acct-explicit\npartial", stderr=b"diagnostic")

        request = wakeup.build_transport_input(
            make_state(), work_item_id="WI-1", account="acct-explicit",
            target_role="Implementer",
        )
        with self.assertRaises(wakeup.TransportFailure) as caught:
            wakeup._run_session_transport(request, runner=timeout_runner)
        self.assertEqual(observed["command"][0], wakeup.sys.executable)
        self.assertEqual(observed["command"][1], str(Path(wakeup.__file__).resolve().parents[2] / "scripts" / "chatgpt_send.py"))
        self.assertEqual(observed["command"][2:5], ["--account", "acct-explicit", "--new"])
        self.assertTrue(observed["command"][5].endswith(".txt"))
        self.assertTrue(observed["prompt_exists"])
        self.assertEqual(observed["prompt_mode"], 0o600)
        self.assertIn("event_id", observed["prompt"])
        self.assertEqual(observed["kwargs"]["timeout"], wakeup.DELIVERY_TIMEOUT_SECONDS)
        self.assertNotIn("input", observed["kwargs"])
        self.assertFalse(Path(observed["command"][5]).exists())
        self.assertIn("partial", caught.exception.stdout)
        self.assertEqual(caught.exception.session_id, "123e4567-e89b-12d3-a456-426614174000")
        self.assertEqual(caught.exception.stderr, "diagnostic")
        self.assertEqual(caught.exception.delivery_status, "OUTCOME_UNKNOWN")

    def test_exit_three_and_malformed_evidence_are_unknown(self):
        cases = (
            ("SEND_TRUNCATED pfile=x st=200 bytes=12", 3, "TRUNCATED", "OUTCOME_UNKNOWN"),
            ("not structured transport output", 7, None, "OUTCOME_UNKNOWN"),
            ("SEND wakeup.txt -> 200 respLen=10", 7, "IN_FLIGHT", "SENT_WITH_LINK_ERROR"),
        )
        for stdout, code, verdict, expected in cases:
            with self.subTest(code=code, verdict=verdict):
                failure = wakeup.classify_send_failure(stdout, code, verdict)
                self.assertEqual(failure.delivery_status, expected)
                self.assertFalse(failure.retryable)


if __name__ == "__main__":
    unittest.main()
