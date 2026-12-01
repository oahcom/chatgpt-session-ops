import unittest
import tempfile
from pathlib import Path
from unittest import mock

import scripts.chatgpt_send as sender


class ProxyEgressFailoverTests(unittest.TestCase):
    def setUp(self):
        self.cache = dict(sender._PROXY_CACHE)
        self.signature = sender._PROXY_CACHE_FILE_SIGNATURE
        sender._PROXY_CACHE.clear()

    def tearDown(self):
        sender._PROXY_CACHE.clear()
        sender._PROXY_CACHE.update(self.cache)
        sender._PROXY_CACHE_FILE_SIGNATURE = self.signature

    def test_config_normalizes_fallbacks_and_blocked_regions(self):
        with mock.patch.object(
            sender, "_load_json",
            return_value={
                "url": "http://127.0.0.1:7897",
                "fallback_urls": [
                    "127.0.0.1:17891",
                    "http://127.0.0.1:17891",
                    "invalid://proxy",
                    None,
                    "socks5h://127.0.0.1:1080",
                ],
                "blocked_regions": ["hk", "cn", "JP", "invalid"],
            },
        ):
            cfg = sender.load_proxy_config()

        self.assertEqual(
            sender._proxy_fallback_urls(cfg),
            [
                "http://127.0.0.1:17891",
                "socks5h://127.0.0.1:1080",
            ],
        )
        self.assertEqual(sender._proxy_blocked_regions(cfg), {"HK", "CN", "JP"})

    def test_config_defaults_blocked_regions(self):
        with mock.patch.object(sender, "_load_json", return_value={"url": "http://localhost:7890"}):
            cfg = sender.load_proxy_config()
        self.assertEqual(
            sender._proxy_blocked_regions(cfg),
            set(sender.PROXY_BLOCKED_REGIONS),
        )
        self.assertEqual(sender._proxy_fallback_urls(cfg), [])
        self.assertNotIn("fallback_urls", cfg)
        self.assertNotIn("blocked_regions", cfg)

    def test_save_proxy_config_round_trip_compatibility(self):
        import json
        import os
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "proxy.json")
            original = {
                "url": "http://127.0.0.1:7897",
                "autodetect": False,
                "custom_setting": "preserved",
                "fallback_urls": ["http://127.0.0.1:17891"],
                "blocked_regions": ["HK", "CN"],
            }
            with open(path, "w", encoding="utf-8") as stream:
                json.dump(original, stream)

            with mock.patch.object(sender, "PROXY_FILE", path):
                sender.save_proxy_config("http://127.0.0.1:7890")
                updated = sender.load_proxy_config()
                self.assertEqual(
                    updated["fallback_urls"],
                    original["fallback_urls"],
                )
                self.assertEqual(
                    updated["blocked_regions"],
                    original["blocked_regions"],
                )
                self.assertEqual(updated["custom_setting"], "preserved")

                sender.save_proxy_config("")
                cleared = sender.load_proxy_config()
                self.assertNotIn("url", cleared)
                self.assertEqual(
                    cleared["fallback_urls"],
                    original["fallback_urls"],
                )

    def test_repair_proxy_fails_over_and_cache_survives(self):
        info = {
            "url": "http://127.0.0.1:7897",
            "source": "proxy.json",
            "config": {
                "fallback_urls": ["http://127.0.0.1:17891"],
                "blocked_regions": ["HK", "CN"],
                "autodetect": False,
            },
        }
        api = sender.ChatGPTAPI.__new__(sender.ChatGPTAPI)
        api.proxy = info["url"]
        api._opener = None

        with mock.patch.object(
            sender, "resolve_proxy_info", return_value=info
        ), mock.patch.object(
            sender, "_proxy_alive", return_value=(True, "")
        ), mock.patch.object(
            sender, "_proxy_geo_blocked",
            side_effect=lambda url, **kw: url.endswith(":7897"),
        ), mock.patch.object(
            sender, "_proxy_file_signature", return_value=("stable",)
        ):
            selected = api.repair_proxy()
            self.assertEqual(selected, "http://127.0.0.1:17891")
            self.assertEqual(api.proxy, selected)
            self.assertIsNotNone(api._opener)

        with mock.patch.object(
            sender, "_proxy_file_signature", return_value=("stable",)
        ):
            cached = sender.resolve_proxy_info()
            self.assertEqual(cached["url"], selected)
            self.assertEqual(cached["source"], "proxy.json")

    def test_requirements_preflight_403_triggers_failover_without_cooldown(self):
        info = {
            "url": "http://127.0.0.1:7897",
            "source": "proxy.json",
            "config": {
                "fallback_urls": ["http://127.0.0.1:17891"],
                "blocked_regions": ["HK"],
                "autodetect": False,
            },
        }
        api = mock.Mock()
        api.last_failure_stage = "requirements"
        api.last_failure_submitted = False
        api.proxy = info["url"]
        api._opener = None
        attempts = []
        state = {
            "failures": {},
            "unavailable": {},
            "operator_disabled": [],
        }

        def fake_send_prompt(*args, **kwargs):
            return 403, None, None

        with mock.patch.object(sender, "ChatGPTAPI", return_value=api), \
             mock.patch.object(sender, "send_prompt", side_effect=fake_send_prompt), \
             mock.patch.object(sender, "resolve_proxy_info", return_value=info), \
             mock.patch.object(sender, "_proxy_alive", return_value=(True, "")), \
             mock.patch.object(sender, "_proxy_geo_blocked", return_value=False), \
             mock.patch.object(sender, "_proxy_file_signature", return_value=None), \
             mock.patch.object(sender, "ROTATION_FILE", str(Path(tempfile.mkdtemp()) / "rotation.json")), \
             mock.patch.object(sender, "mark_unavailable") as unavailable:
            result = sender._attempt_create(
                state, "acct1", "prompt.txt", attempts
            )

        self.assertEqual(result, (403, None))
        self.assertEqual(
            attempts[-1]["failure_kind"],
            "REQUIREMENTS_PREFLIGHT_403",
        )
        self.assertEqual(api.proxy, "http://127.0.0.1:17891")
        self.assertEqual(state["failures"], {})
        unavailable.assert_not_called()

    def test_all_geo_blocked_or_unreachable_candidates_return_none(self):
        info = {
            "url": "http://127.0.0.1:7897",
            "source": "proxy.json",
            "config": {
                "fallback_urls": [
                    "http://127.0.0.1:17891",
                    "http://127.0.0.1:10809",
                ],
                "blocked_regions": ["HK"],
                "autodetect": False,
            },
        }
        with mock.patch.object(
            sender, "resolve_proxy_info", return_value=info
        ), mock.patch.object(
            sender, "_proxy_alive",
            side_effect=[
                (True, ""),
                (True, ""),
                (False, "connection refused"),
            ],
        ), mock.patch.object(
            sender, "_proxy_geo_blocked", return_value=True
        ), mock.patch.object(
            sender, "_proxy_file_signature", return_value=None
        ):
            result = sender._failover_proxy("http://127.0.0.1:7897")

        self.assertIsNone(result)

    def test_geo_check_blocks_only_explicitly_blocked_location(self):
        with mock.patch.object(sender, "_proxy_egress_loc", return_value="HK"):
            self.assertTrue(sender._proxy_geo_blocked("http://proxy"))
        with mock.patch.object(sender, "_proxy_egress_loc", return_value="JP"):
            self.assertFalse(sender._proxy_geo_blocked("http://proxy"))
        with mock.patch.object(sender, "_proxy_egress_loc", return_value=None):
            self.assertFalse(sender._proxy_geo_blocked("http://proxy"))

    def test_trace_parser_and_fail_open(self):
        class Response:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, size):
                return b"fl=abc\nloc=HK\nts=123\n"

        opener = mock.Mock()
        opener.open.return_value = Response()
        with mock.patch.object(sender, "build_opener_for", return_value=opener):
            self.assertEqual(sender._proxy_egress_loc("http://proxy"), "HK")

        with mock.patch.object(
            sender, "build_opener_for", side_effect=TimeoutError("timeout")
        ):
            self.assertIsNone(sender._proxy_egress_loc("http://proxy"))

    def test_failover_skips_geo_blocked_and_updates_cache(self):
        info = {
            "url": "http://127.0.0.1:7897",
            "source": "proxy.json",
            "config": {
                "fallback_urls": ["http://127.0.0.1:17891"],
                "blocked_regions": {"HK", "CN"},
                "autodetect": False,
            },
        }
        with mock.patch.object(sender, "resolve_proxy_info", return_value=info), \
             mock.patch.object(sender, "_proxy_alive", return_value=(True, "")), \
             mock.patch.object(
                 sender, "_proxy_geo_blocked",
                 side_effect=lambda url, **kw: url.endswith(":7897"),
             ), \
             mock.patch.object(sender, "_proxy_file_signature", return_value=("sig",)):
            result = sender._failover_proxy("http://127.0.0.1:7897")

        self.assertEqual(result["url"], "http://127.0.0.1:17891")
        self.assertEqual(sender._PROXY_CACHE["url"], result["url"])
        self.assertEqual(sender._PROXY_CACHE_FILE_SIGNATURE, ("sig",))

    def test_failover_does_not_probe_without_configured_fallback(self):
        info = {
            "url": "http://127.0.0.1:7897",
            "source": "proxy.json",
            "config": {"fallback_urls": [], "autodetect": False},
        }
        with mock.patch.object(sender, "resolve_proxy_info", return_value=info), \
             mock.patch.object(sender, "_proxy_alive") as alive:
            result = sender._failover_proxy(
                "http://127.0.0.1:7897", require_fallback=True
            )
        self.assertIsNone(result)
        alive.assert_not_called()

    def test_failover_preserves_candidate_order(self):
        info = {
            "url": "http://127.0.0.1:7897",
            "source": "proxy.json",
            "config": {
                "fallback_urls": [
                    "http://127.0.0.1:17891",
                    "http://127.0.0.1:10809",
                ],
                "autodetect": False,
            },
        }
        calls = []

        def alive(url, **kwargs):
            calls.append(url)
            return True, ""

        with mock.patch.object(sender, "resolve_proxy_info", return_value=info), \
             mock.patch.object(sender, "_proxy_alive", side_effect=alive), \
             mock.patch.object(sender, "_proxy_geo_blocked", return_value=False), \
             mock.patch.object(sender, "_proxy_file_signature", return_value=None):
            result = sender._failover_proxy("http://127.0.0.1:7897")

        self.assertEqual(result["url"], "http://127.0.0.1:17891")
        self.assertEqual(calls, ["http://127.0.0.1:17891"])

    def test_proxy_egress_loc_fails_open_for_http_errors_and_empty_body(self):
        for status, body in ((403, b"loc=HK\n"), (500, b"loc=HK\n"), (200, b"")):
            with self.subTest(status=status, body=body):
                response = mock.MagicMock()
                response.status = status
                response.read.return_value = body
                opener = mock.MagicMock()
                opener.open.return_value.__enter__.return_value = response
                with mock.patch.object(
                    sender, "build_opener_for", return_value=opener
                ):
                    self.assertIsNone(
                        sender._proxy_egress_loc("http://127.0.0.1:7897")
                    )
                    self.assertFalse(
                        sender._proxy_geo_blocked(
                            "http://127.0.0.1:7897",
                            blocked_regions={"HK"},
                        )
                    )

    def test_proxy_egress_loc_fails_open_for_malformed_and_multiline_loc(self):
        for body in (
            b"loc=H\n",
            b"loc=HKG\n",
            b"loc=HK trailing\n",
            b"loc=\nHK\n",
            b"loc=12\nloc=HK trailing\n",
        ):
            with self.subTest(body=body):
                response = mock.MagicMock()
                response.status = 200
                response.read.return_value = body
                opener = mock.MagicMock()
                opener.open.return_value.__enter__.return_value = response
                with mock.patch.object(
                    sender, "build_opener_for", return_value=opener
                ):
                    self.assertIsNone(
                        sender._proxy_egress_loc("http://127.0.0.1:7897")
                    )
                    self.assertFalse(
                        sender._proxy_geo_blocked(
                            "http://127.0.0.1:7897",
                            blocked_regions={"HK"},
                        )
                    )

    def test_proxy_egress_loc_timeout_fails_open(self):
        opener = mock.MagicMock()
        opener.open.side_effect = TimeoutError("probe timed out")
        with mock.patch.object(sender, "build_opener_for", return_value=opener):
            self.assertIsNone(
                sender._proxy_egress_loc("http://127.0.0.1:7897")
            )
            self.assertFalse(
                sender._proxy_geo_blocked(
                    "http://127.0.0.1:7897",
                    blocked_regions={"HK"},
                )
            )

    def test_empty_blocked_regions_intentionally_allows_hk(self):
        with mock.patch.object(sender, "_proxy_egress_loc", return_value="HK"):
            self.assertFalse(
                sender._proxy_geo_blocked(
                    "http://127.0.0.1:7897",
                    blocked_regions=[],
                )
            )

    def test_malformed_autodetect_ports_and_timeout_use_defaults(self):
        info = {
            "url": "",
            "config": {
                "autodetect": True,
                "autodetect_ports": 7890,
                "autodetect_timeout": "bad",
            },
        }
        candidates = sender._proxy_candidates(info)
        expected_ports = [
            "http://127.0.0.1:%d" % port
            for port in sender.PROXY_AUTODETECT_PORTS
        ]
        self.assertEqual(
            [url for url, _source in candidates],
            expected_ports,
        )
        self.assertEqual(
            sender._proxy_autodetect_timeout(info["config"]),
            5,
        )

    def test_repair_proxy_does_not_retain_geo_blocked_failed_url(self):
        failed_url = "http://127.0.0.1:7897"
        api = sender.ChatGPTAPI.__new__(sender.ChatGPTAPI)
        api.proxy = failed_url
        api._opener = None
        with mock.patch.object(sender, "_failover_proxy", return_value=None), \
             mock.patch.object(
                 sender,
                 "resolve_proxy_info",
                 return_value={
                     "url": failed_url,
                     "source": "proxy.json",
                     "config": {},
                 },
             ):
            selected = api.repair_proxy()
        self.assertEqual(selected, "")
        self.assertEqual(api.proxy, "")
        self.assertIsNone(api._opener)

    def test_chatgpt_proxy_environment_variable_takes_precedence(self):
        with mock.patch.dict(
            sender.os.environ,
            {
                "CHATGPT_PROXY": "http://127.0.0.1:7897",
                "CHATGPT_PROXY_URL": "http://127.0.0.1:7898",
            },
            clear=False,
        ), mock.patch.object(
            sender,
            "load_proxy_config",
            return_value={"url": "http://127.0.0.1:7899"},
        ), mock.patch.object(
            sender, "_proxy_file_signature", return_value=("env-test",)
        ):
            info = sender.resolve_proxy_info(refresh=True)
        self.assertEqual(info["url"], "http://127.0.0.1:7897")
        self.assertEqual(info["source"], "env:CHATGPT_PROXY")

    def test_requirements_preflight_403_does_not_sleep_or_retry(self):
        api = mock.Mock()
        api.requirements.return_value = (None, None)
        api.last_status = 403
        api.last_body = "requirements preflight forbidden"
        api.classify_failure.return_value = "other"
        api.is_anon = False
        api.account = "acct1"
        api.last_requirements_failure = {
            "status": 403,
            "kind": "http_status",
        }

        with mock.patch.object(sender.time, "sleep") as sleep:
            sender._send_prompt_impl(
                api,
                None,
                "unused-prompt.txt",
                new_chat=True,
                thinking=False,
                text="test prompt",
            )

        self.assertEqual(api.requirements.call_count, 1)
        sleep.assert_not_called()


if __name__ == "__main__":
    unittest.main()
