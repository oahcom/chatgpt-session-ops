import unittest

from scripts import chatgpt_send
from src.session_ops.direct_client_pkg.common import resolve_unique_terminal


class TestCSO517ProdSplit(unittest.TestCase):
    def test_scan_sse_joins_multiblock_and_checks_end_turn(self):
        raw = "\n".join([
            'data: {"message": {"id": "m1", "author": {"role": "assistant"}, "recipient": "all", "end_turn": false, "content": {"parts": ["Part 1"]}}}',
            'data: {"message": {"id": "m2", "author": {"role": "assistant"}, "recipient": "all", "end_turn": true, "content": {"parts": ["Part 2"]}}}',
            "data: [DONE]",
        ])
        text, complete, _ = chatgpt_send._scan_sse(raw)
        self.assertTrue(complete)
        self.assertEqual(text, "Part 1\n\nPart 2")

        incomplete_raw = "\n".join([
            'data: {"message": {"id": "m1", "author": {"role": "assistant"}, "recipient": "all", "end_turn": false, "content": {"parts": ["Part 1"]}}}',
            "data: [DONE]",
        ])
        _t, complete2, detail2 = chatgpt_send._scan_sse(incomplete_raw)
        self.assertFalse(complete2)
        self.assertIn("未 end_turn", detail2)

        empty_raw = "data: [DONE]\n"
        text3, complete3, detail3 = chatgpt_send._scan_sse(empty_raw)
        self.assertEqual(text3, "")
        self.assertFalse(complete3)
        self.assertIn("末段未 end_turn", detail3)

    def test_collect_turn_assistant_reply_lineage_and_disconnect(self):
        mapping = {
            "u": {"parent": None, "message": {"id": "u1", "author": {"role": "user"}, "content": {"parts": ["hi"]}}},
            "a1": {"parent": "u", "message": {"id": "a1", "author": {"role": "assistant"}, "status": "finished_successfully", "end_turn": False, "recipient": "all", "content": {"parts": ["Block A"]}}},
            "a2": {"parent": "a1", "message": {"id": "a2", "author": {"role": "assistant"}, "status": "finished_successfully", "end_turn": True, "recipient": "all", "content": {"parts": ["Block B"]}}},
        }
        self.assertEqual(
            chatgpt_send._collect_turn_assistant_reply(mapping, "u1", "fallback", assistant_message_id="a2"),
            "Block A\n\nBlock B",
        )

        bad_mapping = {
            "u": {"parent": None, "message": {"id": "u1", "author": {"role": "user"}, "content": {"parts": ["hi"]}}},
            "a2": {"parent": None, "message": {"id": "a2", "author": {"role": "assistant"}, "status": "finished_successfully", "end_turn": True, "recipient": "all", "content": {"parts": ["Block B"]}}},
        }
        with self.assertRaises(chatgpt_send.WorkItemSubmitEvidenceError):
            chatgpt_send._collect_turn_assistant_reply(bad_mapping, "u1", "fallback", assistant_message_id="a2")

    def test_resolve_unique_terminal_filters_strict_ancestors(self):
        mapping = {
            "u": {"parent": None},
            "a1": {"parent": "u"},
            "a2": {"parent": "a1"},
        }
        self.assertEqual(resolve_unique_terminal(mapping, "u", ["a1", "a2"], [], {}), "a2")
        mapping_branch = {
            "u": {"parent": None},
            "a1": {"parent": "u"},
            "a2": {"parent": "u"},
        }
        self.assertIsNone(resolve_unique_terminal(mapping_branch, "u", ["a1", "a2"], [], {}))

    def test_resolve_unique_terminal_mixed_active_and_inactive_terminals(self):
        mapping = {
            "u": {"parent": None},
            "a_off": {"parent": "u"},
            "a_shallow": {"parent": "u"},
            "a_deep": {"parent": "a_shallow"},
        }
        self.assertEqual(
            resolve_unique_terminal(
                mapping,
                "u",
                ["a_off", "a_deep", "a_shallow"],
                ["a_deep", "a_shallow"],
                {"a_deep": 5, "a_shallow": 2},
            ),
            "a_shallow",
        )
        self.assertEqual(
            resolve_unique_terminal(
                mapping,
                "u",
                ["a_off", "a_shallow"],
                ["a_shallow"],
                {"a_shallow": 3},
            ),
            "a_shallow",
        )


if __name__ == "__main__":
    unittest.main()
