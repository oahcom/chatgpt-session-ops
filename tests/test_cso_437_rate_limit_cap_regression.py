"""Regression test for #437 (Hunk #39) harvest 429 rate-limit progression and retry_after cap."""

from __future__ import annotations

import unittest

from tests.test_so_mcp_p2_speed import ClientTestCase


class TestHarvest429RateLimitCapRegression(ClientTestCase):
    def setUp(self):
        super().setUp()
        self.client = self.make_client(enable_async_harvest=False)
        for name in ("ChatGPTAPI", "_scan_mapping"):
            original = getattr(self.client._cli, name)
            self.addCleanup(setattr, self.client._cli, name, original)
        self.client._jitter_fn = lambda _low, _high: 2.5

    def test_rate_limit_progresses_to_120_cap_and_caps_retry_after(self):
        first = self.client._record_harvest_rate_limit("acct1")
        second = self.client._record_harvest_rate_limit("acct1")
        third = self.client._record_harvest_rate_limit("acct1")
        fourth = self.client._record_harvest_rate_limit("acct1")
        retry_after = self.client._record_harvest_rate_limit(
            "acct2", retry_after=5000.0
        )

        self.assertEqual(first[1], 62.5)
        self.assertEqual(second[1], 92.5)
        self.assertEqual(third[1], 122.5)
        self.assertEqual(fourth[1], 122.5)
        self.assertEqual(retry_after[1], 182.5)
        self.assertEqual(self.client._harvest_account_429_strikes["acct1"], 4)


if __name__ == "__main__":
    unittest.main()
