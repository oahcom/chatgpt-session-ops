import unittest
from unittest.mock import patch

from src.session_ops import mcp_events


class _RequestCaptured(Exception):
    pass


class TestMCPEventsUserAgent(unittest.TestCase):
    def _capture_request_headers(self, headers):
        captured = {}

        def capture_request(*args, **kwargs):
            captured.update(kwargs)
            raise _RequestCaptured

        with (
            patch.object(
                mcp_events, "_resolve_validated_address", return_value=None
            ),
            patch.object(mcp_events.time, "monotonic", return_value=100.0),
            patch.object(
                mcp_events.urllib.request,
                "Request",
                side_effect=capture_request,
            ),
        ):
            with self.assertRaises(_RequestCaptured):
                mcp_events._post_public_https(
                    "https://example.com/events",
                    b"{}",
                    headers,
                )

        return captured["headers"]

    def test_adds_default_user_agent_when_missing(self):
        request_headers = self._capture_request_headers(
            {"Content-Type": "application/json"}
        )

        self.assertEqual(
            request_headers["User-Agent"],
            "chatgpt-session-ops-events/0.1",
        )

    def test_preserves_explicit_user_agent_case_insensitively(self):
        for header_name in ("user-agent", "User-Agent"):
            with self.subTest(header_name=header_name):
                expected = f"custom-agent-for-{header_name}"
                request_headers = self._capture_request_headers(
                    {header_name: expected}
                )

                self.assertEqual(request_headers[header_name], expected)
                self.assertEqual(
                    sum(
                        key.lower() == "user-agent"
                        for key in request_headers
                    ),
                    1,
                )


if __name__ == "__main__":
    unittest.main()
