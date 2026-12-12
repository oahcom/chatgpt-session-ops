"""Focused unit tests for `_validate_arguments` in `redaction_validation.py`."""

import math
import unittest
from pathlib import Path
import sys

SRC_DIR = str(Path(__file__).resolve().parents[1] / "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from session_ops.mcp_server_pkg.redaction_validation import (
    _validate_arguments,
    _validate_number_arg,
)

UUID_V4 = "11111111-1111-4111-8111-111111111111"
UUID_V4_B = "22222222-2222-4222-8222-222222222222"
JOB_ID_1 = f"cgj_{UUID_V4}"
JOB_ID_2 = f"cgj_{UUID_V4_B}"
WI_ID = f"wi_{UUID_V4}"
SHA256_HEX = "a" * 64


class TestValidateArguments(unittest.TestCase):
    def test_unique_items_array_rejects_unhashable_item_as_value_error(self):
        for bad_item in ({"a": 1}, ["nested"]):
            with self.subTest(bad_item=bad_item):
                with self.assertRaisesRegex(ValueError, "array item must be a string"):
                    _validate_arguments("chatgpt.job.wait", {"job_ids": [bad_item]})

    def test_unique_items_array_rejects_duplicate_strings_and_bad_format(self):
        with self.assertRaisesRegex(ValueError, "array argument contains duplicate items"):
            _validate_arguments("chatgpt.job.wait", {"job_ids": [JOB_ID_1, JOB_ID_1]})
        with self.assertRaisesRegex(ValueError, "array item has invalid format"):
            _validate_arguments("chatgpt.job.wait", {"job_ids": ["bad job id"]})

    def test_boolean_rejected_for_integer_and_number_and_non_finite_rejected(self):
        with self.assertRaisesRegex(ValueError, "integer argument required"):
            _validate_arguments("session.list", {"work_item_id": WI_ID, "page_size": True})
        with self.assertRaisesRegex(ValueError, "number argument required"):
            _validate_number_arg(False, {"minimum": 0, "maximum": 10})
        for bad_num in (math.nan, math.inf, -math.inf):
            with self.subTest(bad_num=bad_num):
                with self.assertRaisesRegex(ValueError, "number argument must be finite"):
                    _validate_number_arg(bad_num, {"minimum": 0, "maximum": 10})

    def test_chatgpt_job_wait_xor_and_defaults(self):
        with self.assertRaisesRegex(ValueError, "exactly one of job_id or job_ids must be provided"):
            _validate_arguments("chatgpt.job.wait", {})
        with self.assertRaisesRegex(ValueError, "exactly one of job_id or job_ids must be provided"):
            _validate_arguments("chatgpt.job.wait", {"job_id": JOB_ID_1, "job_ids": [JOB_ID_2]})
        parsed = _validate_arguments("chatgpt.job.wait", {"job_id": JOB_ID_1})
        self.assertEqual(parsed["timeout_seconds"], 180)
        self.assertEqual(parsed["wait_mode"], "all")
        self.assertIs(parsed["include_reply"], True)

    def test_chatgpt_session_read_defaults_and_offset_rules(self):
        parsed = _validate_arguments("chatgpt.session.read", {"conversation_id": UUID_V4})
        self.assertEqual(parsed["limit"], 20)
        self.assertEqual(parsed["content_offset"], 0)
        with self.assertRaisesRegex(ValueError, "content_offset > 0 requires limit=1"):
            _validate_arguments("chatgpt.session.read", {"conversation_id": UUID_V4, "content_offset": 10})
        with self.assertRaisesRegex(ValueError, "content_offset > 0 requires message_id"):
            _validate_arguments(
                "chatgpt.session.read",
                {"conversation_id": UUID_V4, "limit": 1, "content_offset": 10},
            )

    def test_session_context_and_work_item_post_validators(self):
        with self.assertRaisesRegex(ValueError, "query must not be blank"):
            _validate_arguments("session.context", {"session_id": UUID_V4, "query": "   "})
        with self.assertRaisesRegex(ValueError, "issue reference fields must be supplied together"):
            _validate_arguments(
                "work_item.create",
                {"idempotency_key": UUID_V4, "title": "T", "summary": "S", "issue_number": 1},
            )
        with self.assertRaisesRegex(ValueError, "development WorkItems require a complete GitHub issue reference"):
            _validate_arguments("work_item.create", {"idempotency_key": UUID_V4, "title": "T", "summary": "S"})
        with self.assertRaisesRegex(ValueError, "at least one of status, title, or summary is required"):
            _validate_arguments("work_item.update", {"work_item_id": WI_ID, "idempotency_key": UUID_V4})
        spec = _validate_arguments(
            "work_item.spec.create",
            {
                "work_item_id": WI_ID,
                "objective": "Obj",
                "scope": "s",
                "non_goals": ["ng"],
                "acceptance_criteria": ["ac"],
                "priority": "p1",
                "knowledge_commit": "abc1234",
                "knowledge_digest": SHA256_HEX,
                "idempotency_key": UUID_V4,
            },
        )
        self.assertEqual(spec["dependency_work_item_ids"], [])
        self.assertEqual(spec["schema_version"], 1)
        act = _validate_arguments("work_item.activity.list", {})
        self.assertEqual(act["recent_window_days"], 7)
        self.assertIs(act["include_terminal_work_items"], False)


if __name__ == "__main__":
    unittest.main()
