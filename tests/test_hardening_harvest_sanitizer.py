"""Tests for dual-view HarvestSanitizer."""

from __future__ import annotations

import hashlib
import time
import unittest

from src.session_ops.hardening import (
    DualViewReply,
    HarvestSanitizer,
    compute_reply_sha256,
    is_raw_tool_json_payload,
    is_truncated_regression,
    strip_display_jsx_tags,
)


class TestHarvestSanitizer(unittest.TestCase):
    """Verify provenance, JSX/JSON cleaning, and truncation guards."""

    def setUp(self) -> None:
        self.sanitizer = HarvestSanitizer()

    def test_dual_view_preserves_verbatim_raw_text_and_sha256(self) -> None:
        raw_reply = (
            "  <title>Release Gate</title>\r\n"
            '<box><badge variant="ok">PASS</badge>  All checks green.</box>\r\n  '
        )
        expected_sha = hashlib.sha256(raw_reply.encode("utf-8")).hexdigest()
        decision = self.sanitizer.sanitize_assistant_reply(raw_reply)
        self.assertTrue(decision.accepted)
        self.assertIsNone(decision.warning_code)
        self.assertEqual(decision.raw_text, raw_reply)
        self.assertEqual(decision.raw_sha256, expected_sha)
        self.assertEqual(compute_reply_sha256(raw_reply), expected_sha)
        self.assertEqual(decision.display_text, "<title>Release Gate</title>\nPASS All checks green.")
        self.assertNotEqual(
            hashlib.sha256((decision.display_text or "").encode("utf-8")).hexdigest(),
            decision.raw_sha256,
        )
        dual_view = decision.to_dual_view()
        self.assertIsInstance(dual_view, DualViewReply)
        self.assertEqual(dual_view.raw_sha256, expected_sha)
        self.assertEqual(dual_view.display_text, decision.display_text)

    def test_raw_tool_json_single_concat_ndjson_and_jsx_wrapped_rejected(self) -> None:
        raw_payloads = [
            '{"path":"/GitHub/oahcom/chatgpt-session-ops/src/app.py"}',
            '{"tool_name": "read_file", "arguments": {"path": "README.md"}}',
            '[{"command": "python3 -m unittest", "branch": "main"}]',
            '{"path": "/a.py"}{"command": "ls"}',
            '{"path": "/a.py"}\n{"tool_name": "read_file", "arguments": {}}',
        ]
        for payload in raw_payloads:
            self.assertTrue(is_raw_tool_json_payload(payload))
            decision = self.sanitizer.sanitize_assistant_reply(payload, "Existing full reply")
            self.assertFalse(decision.accepted)
            self.assertEqual(decision.warning_code, "RAW_TOOL_JSON_REJECTED")
            self.assertEqual(decision.display_text, "Existing full reply")
            self.assertEqual(decision.raw_text, payload)
            self.assertEqual(decision.raw_sha256, compute_reply_sha256(payload))

        jsx_wrapped = '<box>{"path": "/a.py"}</box>'
        wrapped_dec = self.sanitizer.sanitize_assistant_reply(jsx_wrapped, "Keep prev")
        self.assertFalse(wrapped_dec.accepted)
        self.assertEqual(wrapped_dec.warning_code, "RAW_TOOL_JSON_REJECTED")
        self.assertEqual(wrapped_dec.display_text, "Keep prev")
        self.assertGreaterEqual(wrapped_dec.stripped_jsx_tags, 2)

        for valid_text in (
            'Here is the expected payload:\n\n```json\n{"path": "/a.py"}\n```\n',
            '{"path": "/a.py"}\nExplanation follows after JSON.',
            '{"status": "ok"}\n{"count": 2}',
        ):
            self.assertFalse(is_raw_tool_json_payload(valid_text))
            self.assertTrue(self.sanitizer.sanitize_assistant_reply(valid_text).accepted)

    def test_truncated_head_tail_middle_rejected_and_short_replies_allowed(self) -> None:
        full_reply = (
            "1. Context & Root Cause\nConcurrency race on single session.\n\n"
            "2. Proposed Fix\nAdd atomic SQLite write guard.\n\n"
            "3. Verification Plan\nRun unittest concurrency suite.\n\n"
            "4. Rollout Strategy\nDeploy behind canary flag.\n\n"
            "5. Risk & Rollback\nRollback in under 60 seconds."
        )
        fragments = (
            "3. Verification Plan\nRun unittest concurrency suite.\n\n"
            "4. Rollout Strategy\nDeploy behind canary flag.\n\n"
            "5. Risk & Rollback\nRollback in under 60 seconds.",
            "Verification Plan\nRun unittest concurrency suite.\n\n"
            "4. Rollout Strategy\nDeploy behind canary flag.\n\n"
            "5. Risk & Rollback\nRollback in under 60 seconds.",
            "1. Context & Root Cause\nConcurrency race on single session.\n\n"
            "2. Proposed Fix\nAdd atomic SQLite write guard.",
            "1. Context & Root Cause\nConcurrency race on single session.\n\n"
            "2. Proposed Fix\nAdd atomic SQLite",
            "2. Proposed Fix\nAdd atomic SQLite write guard.",
        )
        for fragment in fragments:
            self.assertTrue(is_truncated_regression(fragment, full_reply))
            dec = self.sanitizer.sanitize_assistant_reply(fragment, full_reply)
            self.assertFalse(dec.accepted)
            self.assertEqual(dec.warning_code, "TRUNCATED_OVERWRITE_REJECTED")
            self.assertEqual(dec.display_text, full_reply)

        # Short valid substrings must not be falsely rejected
        for short_reply in ("done", "Fix", "on", "Rollout Strategy", "Add atomic SQLite write"):
            self.assertFalse(is_truncated_regression(short_reply, full_reply))
            dec = self.sanitizer.sanitize_assistant_reply(short_reply, full_reply)
            self.assertTrue(dec.accepted)
            self.assertEqual(dec.display_text, short_reply)

        # Ratio threshold: >= 24 chars and >= 25% caught
        medium_prev = "Header line of medium reply.\nSecond line of medium reply.\nThird line of medium reply."
        self.assertTrue(is_truncated_regression("Header line of medium reply.", medium_prev))
        self.assertFalse(is_truncated_regression("Header line of medium re", medium_prev + " " + "x" * 60))

        expanded = full_reply + "\n\n6. Post-Deployment Audit\nVerify zero timeouts."
        accepted = self.sanitizer.sanitize_assistant_reply(expanded, full_reply)
        self.assertTrue(accepted.accepted)
        self.assertEqual(accepted.display_text, expanded)

    def test_jsx_stripping_commonmark_fences_unclosed_and_indentation(self) -> None:
        raw = (
            "<title>Release Gate</title>\n"
            '<box padding="md"><row><badge variant="ok">PASS</badge> '
            '<button type="primary">Merge</button></row><divider /></box>\n'
            "- Top item\n"
            "    - Nested   item with  <badge>OK</badge>  spaces\n"
            "        - Deeply   indented\n\n"
            "Inline example: `<badge>keep-inline</badge>`\n\n"
            "~~~tsx\n<box><badge>keep-tilde</badge></box>\n~~~\n\n"
            "````markdown\n```tsx\n<box><badge>keep-nested-4bt</badge></box>\n```\n````\n\n"
            "```tsx\n<box><badge>keep-unclosed</badge></box>"
        )
        cleaned, count = strip_display_jsx_tags(raw)
        self.assertGreaterEqual(count, 8)
        self.assertIn("<title>Release Gate</title>", cleaned)
        self.assertNotIn("<divider", cleaned)
        self.assertIn("    - Nested item with OK spaces", cleaned)
        self.assertIn("        - Deeply indented", cleaned)
        self.assertIn("`<badge>keep-inline</badge>`", cleaned)
        self.assertIn("<box><badge>keep-tilde</badge></box>", cleaned)
        self.assertIn("<box><badge>keep-nested-4bt</badge></box>", cleaned)
        self.assertIn("<box><badge>keep-unclosed</badge></box>", cleaned)

    def test_technical_html_xml_tags_and_markdown_hard_breaks_are_preserved(self) -> None:
        structured_xml = "<box><row><title>Invoice</title></row></box>"
        preserved_xml, xml_count = strip_display_jsx_tags(structured_xml)
        self.assertEqual(preserved_xml, structured_xml)
        self.assertEqual(xml_count, 0)

        technical = (
            "XML element: <title>Invoice</title>\n"
            "HTML control: <button type=\"submit\">Save</button>\n"
            "Display control: <button type=\"primary\">Continue</button>"
        )
        cleaned, count = strip_display_jsx_tags(technical)
        self.assertIn("<title>Invoice</title>", cleaned)
        self.assertIn('<button type="submit">Save</button>', cleaned)
        self.assertNotIn('<button type="primary">', cleaned)
        self.assertIn("Continue", cleaned)
        self.assertEqual(count, 2)

        for src, exp in (
            ('<box><button type="primary">Continue</button></box>', ("Continue", 4)),
            ('<button type="primary">Continue</button>', ("Continue", 2)),
            ('<button variant="ghost">Go</button>', ("Go", 2)),
            ('<button type="submit">Send</button>', ('<button type="submit">Send</button>', 0)),
        ):
            self.assertEqual(strip_display_jsx_tags(src), exp)

        hard_break = "First line  \nSecond   line with    redundant spaces"
        normalized, _ = strip_display_jsx_tags(hard_break)
        self.assertEqual(normalized, "First line  \nSecond line with redundant spaces")

    def test_empty_after_jsx_strip_and_lone_surrogate_fail_closed(self) -> None:
        raw_only_jsx = "<box><divider /></box>"
        decision = self.sanitizer.sanitize_assistant_reply(raw_only_jsx, "Keep previous")
        self.assertFalse(decision.accepted)
        self.assertEqual(decision.warning_code, "EMPTY_AFTER_SANITIZE")
        self.assertEqual(decision.display_text, "Keep previous")
        self.assertGreaterEqual(decision.stripped_jsx_tags, 3)

        bad_surrogate = "corrupted \ud800 reply"
        with self.assertRaises(ValueError):
            compute_reply_sha256(bad_surrogate)
        surr_dec = self.sanitizer.sanitize_assistant_reply(bad_surrogate, "Safe prev")
        self.assertFalse(surr_dec.accepted)
        self.assertEqual(surr_dec.warning_code, "INVALID_UTF8_SURROGATE")
        self.assertEqual(surr_dec.raw_sha256, "")
        self.assertEqual(surr_dec.display_text, "Safe prev")

        filtered = self.sanitizer.filter_harvested_messages([
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": bad_surrogate},
        ])
        self.assertEqual(len(filtered), 1)

    def test_filter_harvested_messages_drops_tool_json_and_emits_dual_view(self) -> None:
        raw_assistant = "<badge>OK</badge> Repository is clean.\r\n"
        raw_messages = [
            {"role": "USER", "content": "Inspect repository status"},
            {"role": "assistant", "content": '{"path":"/GitHub/oahcom/so/status.json"}'},
            {"role": "assistant", "content": "<box><divider /></box>"},
            {"role": "assistant", "content": raw_assistant},
        ]
        dual_messages = self.sanitizer.filter_harvested_messages(raw_messages)
        self.assertEqual(len(dual_messages), 2)
        self.assertEqual(dual_messages[0], {"role": "user", "content": "Inspect repository status"})
        self.assertEqual(dual_messages[1]["role"], "assistant")
        self.assertEqual(dual_messages[1]["raw_text"], raw_assistant)
        self.assertEqual(dual_messages[1]["raw_sha256"], compute_reply_sha256(raw_assistant))
        self.assertEqual(dual_messages[1]["display_text"], "OK Repository is clean.")

    def test_adversarial_redos_recursion_and_large_truncation_perf(self) -> None:
        for payload, expected_count in (
            ("<box" + " " * 10000, 0),
            ('<button type="primary">' * 2000, 0),
            ("<button" + " " * 2000 + 'type="primary"', 0),
            ('<button type="primary">' * 2000 + "</button", 0),
            ('<button type="primary">ok</button>' + '<button type="primary">' * 2000, 2),
            (" ".join("`" * i + "x" for i in range(1, 200)), 0),
        ):
            t0 = time.perf_counter()
            cleaned, count = strip_display_jsx_tags(payload)
            self.assertLess(time.perf_counter() - t0, 0.5)
            self.assertEqual(count, expected_count)
            self.assertTrue(cleaned)

        deep_json = "[" * 1000 + "]" * 1000
        self.assertFalse(is_raw_tool_json_payload(deep_json))
        self.assertTrue(self.sanitizer.sanitize_assistant_reply(deep_json).accepted)
        self.assertFalse(is_raw_tool_json_payload('{"tool_name":"x","n":' + "9" * 5000 + "}"))
        self.assertEqual(strip_display_jsx_tags("hello \ud800 world"), ("hello \ud800 world", 0))

        prev_lines = [f"line-{i:04d} payload content" for i in range(2000)]
        large_prev = "\n".join(prev_lines)
        middle_cand = "\n".join(prev_lines[600:1400])
        t0 = time.perf_counter()
        self.assertTrue(is_truncated_regression(middle_cand, large_prev))
        self.assertFalse(is_truncated_regression(middle_cand + "\nextra-line", large_prev))
        self.assertLess(time.perf_counter() - t0, 0.5)


if __name__ == "__main__":
    unittest.main()
