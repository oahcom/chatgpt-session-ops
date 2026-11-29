# -*- coding: utf-8 -*-
"""PoW proof is mandatory before the conversation POST."""

import io
import unittest
from contextlib import redirect_stdout
from unittest import mock

from scripts import chatgpt_send as sender


class _RequirementsWithoutProof:
    account = "acct1"
    is_anon = False
    last_status = 200
    last_body = "{}"
    last_send_certainty = None

    def __init__(self):
        self.requirements_calls = 0
        self.send_calls = 0

    def requirements(self):
        self.requirements_calls += 1
        self.last_status = 200
        self.last_body = '{"token":"valid-requirements-token","proofofwork":{}}'
        return "valid-requirements-token", ""

    def classify_failure(self, _status, _body):
        return "requirements"

    def _retry_after(self, _default, _body):
        return 0

    def send(self, *_args, **_kwargs):
        self.send_calls += 1
        return 200, "must never be reached"


class RequirementsProofGateTests(unittest.TestCase):
    def test_nonempty_requirements_token_with_empty_pow_proof_never_posts(self):
        api = _RequirementsWithoutProof()
        output = io.StringIO()

        with mock.patch.object(sender.time, "sleep"), redirect_stdout(output):
            status, path, conversation = sender._send_prompt_impl(
                api,
                conv_id=None,
                prompt_file="prompt.md",
                new_chat=True,
                thinking=False,
                text="hello",
            )

        self.assertEqual((status, path, conversation), (502, None, None))
        self.assertEqual(api.requirements_calls, 1)
        self.assertEqual(api.send_calls, 0, "conversation POST must be blocked without PoW proof")
        self.assertEqual(api.last_send_certainty, "NOT_SUBMITTED")
        self.assertEqual(api.last_failure_stage, "requirements")
        self.assertFalse(api.last_failure_submitted)
        self.assertEqual(api.last_failure_status, 502)
        self.assertIn("FAIL: no requirements token/proof", output.getvalue())


if __name__ == "__main__":
    unittest.main()
