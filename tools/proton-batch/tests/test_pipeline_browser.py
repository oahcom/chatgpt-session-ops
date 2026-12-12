# -*- coding: utf-8 -*-
"""离线单测：覆盖 Pipeline._run_proton_browser 编排与异常分支。"""
from __future__ import annotations

import logging
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:
    import cv2  # noqa: F401
except ImportError:
    sys.modules.setdefault("cv2", types.ModuleType("cv2"))

from proton_batch.config import DEFAULTS, deep_merge
from proton_batch.pipeline import Pipeline
from proton_batch.proton_browser import (
    ChallengeUnavailable,
    HvRequired,
    NetworkRejected,
    SubmissionStalled,
    TransportError,
)


def _noop_logger():
    logger = logging.getLogger("test_pipeline_browser")
    logger.handlers.clear()
    logger.addHandler(logging.NullHandler())
    logger.propagate = False
    return logger


def _make_pipeline(tmp: str, *, attempts: int = 2, clash_enabled: bool = False) -> Pipeline:
    cfg = deep_merge(DEFAULTS, {
        "proton": {"mode": "browser", "username_attempts": attempts},
        "storage": {
            "data_dir": tmp,
            "db_path": str(Path(tmp) / "t.db"),
            "log_dir": str(Path(tmp) / "logs"),
        },
        "network": {
            "proxies": [],
            "delay_between_accounts_sec": [0, 0],
            "clash": {"enabled": clash_enabled},
        },
    })
    cfg["_root"] = tmp
    pipe = Pipeline(cfg, _noop_logger())
    pipe._driver_obj = mock.Mock()
    return pipe


class TestPipelineBrowserFlow(unittest.TestCase):
    """Verify browser signup success, node rotation, failure status, and batch abort."""

    def test_browser_signup_success_and_challenge_node_rotation(self):
        with tempfile.TemporaryDirectory() as tmp:
            pipe = _make_pipeline(tmp, attempts=1, clash_enabled=True)
            rotator = mock.Mock()
            rotator.current.return_value = "node-1"
            rotator.egress_ip.return_value = "1.2.3.4"
            rotator.next_node.return_value = "node-2"

            signup_mock = mock.Mock()
            signup_mock.signup.side_effect = [
                ChallengeUnavailable("sms only"),
                {"recovery": "phrase-123"},
            ]
            with (
                mock.patch("proton_batch.pipeline.Clash", return_value=rotator),
                mock.patch("proton_batch.pipeline.ProtonBrowserSignup", return_value=signup_mock),
            ):
                done = pipe.run_proton(1)

            self.assertEqual(len(done), 1)
            row = pipe.store.get(done[0])
            self.assertEqual(row["proton_status"], "verified")
            self.assertEqual(row["recovery_status"], "present")
            self.assertEqual(row["credential_status"], "complete")
            rotator.next_node.assert_called_once()

    def test_browser_signup_success_without_recovery_marks_incomplete(self):
        with tempfile.TemporaryDirectory() as tmp:
            pipe = _make_pipeline(tmp, attempts=1, clash_enabled=False)
            signup_mock = mock.Mock()
            signup_mock.signup.return_value = {}
            with mock.patch("proton_batch.pipeline.ProtonBrowserSignup", return_value=signup_mock):
                done = pipe.run_proton(1)
            self.assertEqual(len(done), 1)
            row = pipe.store.get(done[0])
            self.assertEqual(row["proton_status"], "verified")
            self.assertEqual(row["recovery_status"], "missing")
            self.assertEqual(row["credential_status"], "incomplete")

    def test_browser_signup_hv_and_stalled_pause_without_retry(self):
        cases = [
            (HvRequired("hv", ui_ready=True), "hv_presented"),
            (HvRequired("hv", ui_ready=False), "hv_ui_not_visible"),
            (SubmissionStalled("stalled"), "stalled"),
        ]
        for exc, expected_status in cases:
            with self.subTest(expected_status=expected_status):
                with tempfile.TemporaryDirectory() as tmp:
                    pipe = _make_pipeline(tmp, attempts=3, clash_enabled=False)
                    signup_mock = mock.Mock()
                    signup_mock.signup.side_effect = exc
                    with mock.patch("proton_batch.pipeline.ProtonBrowserSignup", return_value=signup_mock):
                        done = pipe.run_proton(2)
                    self.assertEqual(done, [])
                    self.assertEqual(signup_mock.signup.call_count, 1)
                    rows = pipe.store.list(limit=10)
                    self.assertEqual(len(rows), 1)
                    self.assertEqual(rows[0]["proton_status"], expected_status)

    def test_browser_signup_non_fatal_errors_record_status_without_verifying(self):
        cases = [
            (TransportError("x" * 500), "failed", 400),
            (RuntimeError("y" * 500), "failed", 400),
            (ChallengeUnavailable("z" * 300), "skipped", 200),
        ]
        for exc, expected_status, max_len in cases:
            with self.subTest(expected_status=expected_status):
                with tempfile.TemporaryDirectory() as tmp:
                    pipe = _make_pipeline(tmp, attempts=1, clash_enabled=False)
                    signup_mock = mock.Mock()
                    signup_mock.signup.side_effect = exc
                    with mock.patch("proton_batch.pipeline.ProtonBrowserSignup", return_value=signup_mock):
                        done = pipe.run_proton(1)
                    self.assertEqual(done, [])
                    rows = pipe.store.list(limit=10)
                    self.assertEqual(len(rows), 1)
                    self.assertEqual(rows[0]["proton_status"], expected_status)
                    self.assertLessEqual(len(rows[0]["proton_error"]), max_len)

    def test_browser_signup_challenge_rotation_caps_at_six(self):
        with tempfile.TemporaryDirectory() as tmp:
            pipe = _make_pipeline(tmp, attempts=1, clash_enabled=True)
            rotator = mock.Mock()
            rotator.current.return_value = "node-0"
            rotator.egress_ip.return_value = "1.2.3.4"
            rotator.next_node.side_effect = [f"node-{i}" for i in range(1, 10)]
            signup_mock = mock.Mock()
            signup_mock.signup.side_effect = ChallengeUnavailable("sms only")
            with (
                mock.patch("proton_batch.pipeline.Clash", return_value=rotator),
                mock.patch("proton_batch.pipeline.ProtonBrowserSignup", return_value=signup_mock),
            ):
                done = pipe.run_proton(1)
            self.assertEqual(done, [])
            self.assertEqual(rotator.next_node.call_count, 6)
            self.assertEqual(signup_mock.signup.call_count, 7)
            self.assertEqual(pipe.store.list(limit=10)[0]["proton_status"], "skipped")

    def test_browser_signup_network_rejected_aborts_batch(self):
        with tempfile.TemporaryDirectory() as tmp:
            pipe = _make_pipeline(tmp, attempts=2, clash_enabled=False)
            signup_mock = mock.Mock()
            signup_mock.signup.side_effect = NetworkRejected("anti-abuse")
            with mock.patch("proton_batch.pipeline.ProtonBrowserSignup", return_value=signup_mock):
                with self.assertRaises(NetworkRejected):
                    pipe.run_proton(2)
            rows = pipe.store.list(limit=10)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["proton_status"], "network_rejected")


if __name__ == "__main__":
    unittest.main()
