import os
import io
import tempfile
import threading
import unittest
from contextlib import redirect_stderr
from unittest import mock

from scripts import chatgpt_send as send

# unittest discover imports all test modules before running test methods, so
# retain the real class even if another test later patches send.ChatGPTAPI.
_CHATGPT_API_CLASS = send.ChatGPTAPI


PRIMARY = "http://127.0.0.1:7897"
FALLBACK = "http://127.0.0.1:17891"
FALLBACK_2 = "socks5h://127.0.0.1:1080"


class ProxyFailoverTests(unittest.TestCase):
    def setUp(self):
        rotation_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(rotation_tmp.cleanup)
        rotation_patcher = mock.patch.object(
            send,
            "ROTATION_FILE",
            os.path.join(rotation_tmp.name, "account-rotation.json"),
        )
        rotation_patcher.start()
        self.addCleanup(rotation_patcher.stop)

        send._proxy_cooldown_reset()
        self.env = mock.patch.dict(os.environ, {}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.signature = mock.patch.object(
            send, "_proxy_file_signature", return_value=(1, 2, 3)
        )
        self.signature.start()
        self.addCleanup(self.signature.stop)

    def tearDown(self):
        send._proxy_cooldown_reset()

    def configure(self, cfg):
        patcher = mock.patch.object(send, "load_proxy_config", return_value=cfg)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_single_url_preserves_fast_path_without_probe(self):
        self.configure({"url": PRIMARY})
        with mock.patch.object(send, "_proxy_alive") as alive:
            info = send.resolve_proxy_info(refresh=True)
        self.assertEqual(info["url"], PRIMARY)
        self.assertEqual(info["source"], "proxy.json")
        alive.assert_not_called()

    def test_single_url_cached_resolution_does_not_probe(self):
        self.configure({"url": PRIMARY})
        with mock.patch.object(send, "_proxy_alive") as alive:
            self.assertEqual(send.resolve_proxy_info(refresh=True)["url"], PRIMARY)
            self.assertEqual(send.resolve_proxy_info()["url"], PRIMARY)
        alive.assert_not_called()

    def test_fallback_urls_are_validated(self):
        self.configure({"url": PRIMARY, "fallback_urls": ["ftp://bad:21"]})
        with self.assertRaises(ValueError):
            send.resolve_proxy_info(refresh=True)

    def test_fallback_urls_reject_malformed_container_types(self):
        for malformed in ("http://127.0.0.1:1", None, {}, 123, True):
            with self.subTest(value=malformed):
                self.configure({
                    "url": PRIMARY,
                    "fallback_urls": malformed,
                })
                with self.assertRaises(ValueError):
                    send.resolve_proxy_info(refresh=True)
                send._proxy_cooldown_reset()

    def test_fallback_urls_reject_empty_and_non_string_items(self):
        for malformed in ([""], ["  "], [None], [123], [False]):
            with self.subTest(value=malformed):
                self.configure({
                    "url": PRIMARY,
                    "fallback_urls": malformed,
                })
                with self.assertRaises(ValueError):
                    send.resolve_proxy_info(refresh=True)
                send._proxy_cooldown_reset()

    def test_multi_proxy_skips_failed_primary_probe(self):
        self.configure({
            "url": PRIMARY,
            "fallback_urls": [FALLBACK],
        })
        def probe(url, timeout=5):
            return (url == FALLBACK, "connection refused")

        with mock.patch.object(send, "_proxy_alive", side_effect=probe) as alive:
            info = send.resolve_proxy_info(refresh=True)
        self.assertEqual(info["url"], FALLBACK)
        self.assertEqual([call.args[0] for call in alive.call_args_list],
                         [PRIMARY, FALLBACK])
        self.assertGreater(send._proxy_cooldown_remaining(PRIMARY), 0)

    def test_transport_failure_rotates_to_next_candidate(self):
        self.configure({
            "url": PRIMARY,
            "fallback_urls": [FALLBACK, FALLBACK_2],
        })
        with mock.patch.object(send, "_proxy_alive", return_value=(True, "")):
            with mock.patch.object(send, "build_opener_for"):
                api = object.__new__(_CHATGPT_API_CLASS)
                api.proxy = PRIMARY
                api._opener = None
                selected = api.repair_proxy()
        self.assertEqual(selected, FALLBACK)
        self.assertEqual(api.proxy, FALLBACK)
        self.assertGreater(send._proxy_cooldown_remaining(PRIMARY), 0)

    def test_requirements_403_cools_current_egress(self):
        self.configure({
            "url": PRIMARY,
            "fallback_urls": [FALLBACK],
        })
        with mock.patch.object(send, "_proxy_alive", return_value=(True, "")):
            first = send.resolve_proxy_info(refresh=True)
            self.assertEqual(first["url"], PRIMARY)
            send._proxy_mark_cooldown(
                first["url"], "REQUIREMENTS_PREFLIGHT_403"
            )
            second = send.resolve_proxy_info()
        self.assertEqual(second["url"], FALLBACK)

    def test_cooldown_suppresses_primary_until_expiry(self):
        self.configure({
            "url": PRIMARY,
            "fallback_urls": [FALLBACK],
        })
        clock = [100.0]
        with mock.patch.object(send._proxy_time, "monotonic",
                               side_effect=lambda: clock[0]):
            send._proxy_mark_cooldown(PRIMARY, "test", duration=10)
            with mock.patch.object(
                send, "_proxy_alive", return_value=(True, "")
            ) as alive:
                selected = send.resolve_proxy_info(refresh=True)
                self.assertEqual(selected["url"], FALLBACK)
                self.assertEqual(
                    [call.args[0] for call in alive.call_args_list],
                    [FALLBACK],
                )

                clock[0] = 111.0
                selected = send.resolve_proxy_info()
                self.assertEqual(selected["url"], PRIMARY)

    def test_all_candidates_in_cooldown_return_no_proxy(self):
        self.configure({
            "url": PRIMARY,
            "fallback_urls": [FALLBACK],
        })
        send._proxy_mark_cooldown(PRIMARY, "test")
        send._proxy_mark_cooldown(FALLBACK, "test")
        with mock.patch.object(send, "_proxy_alive") as alive, \
             mock.patch.object(send, "_tcp_alive") as tcp_alive:
            info = send.resolve_proxy_info(refresh=True)
        self.assertEqual(info["url"], "")
        alive.assert_not_called()
        tcp_alive.assert_not_called()

    def test_all_candidates_in_cooldown_do_not_fall_through_to_env(self):
        self.configure({
            "url": PRIMARY,
            "fallback_urls": [FALLBACK],
        })
        os.environ["https_proxy"] = FALLBACK_2
        send._proxy_mark_cooldown(PRIMARY, "test")
        send._proxy_mark_cooldown(FALLBACK, "test")
        with mock.patch.object(send, "_proxy_alive") as alive, \
             mock.patch.object(send, "_tcp_alive") as tcp_alive:
            info = send.resolve_proxy_info(refresh=True)
        self.assertEqual(info["url"], "")
        alive.assert_not_called()
        tcp_alive.assert_not_called()

    def test_credentials_never_leak_to_stderr_or_errors(self):
        secret_url = "http://alice:super-secret@127.0.0.1:7897"
        secret_fallback = "ftp://bob:another-secret@proxy.example:21"
        self.configure({
            "url": secret_url,
            "fallback_urls": [FALLBACK],
        })
        captured = io.StringIO()
        with redirect_stderr(captured):
            send._proxy_mark_cooldown(secret_url, "test")
            send._invalidate_proxy_cache()
            send._proxy_mark_cooldown(FALLBACK, "test")
            send._invalidate_proxy_cache()
            with mock.patch.object(send, "_proxy_alive",
                                   return_value=(True, "")):
                send.resolve_proxy_info(refresh=True)

            with mock.patch.object(send, "build_opener_for"):
                api = object.__new__(_CHATGPT_API_CLASS)
                api.proxy = secret_url
                api._opener = None
                api.repair_proxy()

        output = captured.getvalue()
        self.assertNotIn("alice", output)
        self.assertNotIn("super-secret", output)

        self.configure({
            "url": PRIMARY,
            "fallback_urls": [secret_fallback],
        })
        with self.assertRaises(ValueError) as raised:
            send.resolve_proxy_info(refresh=True)
        self.assertNotIn("bob", str(raised.exception))
        self.assertNotIn("another-secret", str(raised.exception))

    def test_single_url_respects_cooldown_and_recovers_after_expiry(self):
        self.configure({"url": PRIMARY})
        clock = [100.0]
        with mock.patch.object(
            send._proxy_time, "monotonic", side_effect=lambda: clock[0]
        ):
            send._proxy_mark_cooldown(PRIMARY, "test", duration=10)
            with mock.patch.object(send, "_proxy_alive") as alive:
                info = send.resolve_proxy_info(refresh=True)
                self.assertEqual(info["url"], "")
                alive.assert_not_called()

                clock[0] = 111.0
                info = send.resolve_proxy_info()
                self.assertEqual(info["url"], PRIMARY)
                alive.assert_not_called()

    def test_cooldown_duration_handles_non_finite_and_clamps_max(self):
        for duration in (float("inf"), float("nan"), True, 999999):
            with self.subTest(duration=duration):
                send._proxy_cooldown_reset()
                before = send._proxy_time.monotonic()
                send._proxy_mark_cooldown(
                    PRIMARY, "duration test", duration=duration
                )
                remaining = send._proxy_cooldown_remaining(PRIMARY)
                self.assertGreater(remaining, 0)
                self.assertLessEqual(
                    remaining, send._PROXY_COOLDOWN_MAX_SECONDS
                )
                self.assertTrue(
                    send._proxy_math.isfinite(remaining)
                )

    def test_duplicate_primary_in_fallback_urls_uses_single_proxy_cache(self):
        self.configure({
            "url": PRIMARY,
            "fallback_urls": [PRIMARY],
        })
        with mock.patch.object(send, "_proxy_alive") as alive:
            info = send.resolve_proxy_info(refresh=True)
        self.assertEqual(info["url"], PRIMARY)
        self.assertFalse(info["_multi_proxy"])
        alive.assert_not_called()

    def test_concurrent_cooldown_during_probe_skips_cooled_candidate(self):
        self.configure({
            "url": PRIMARY,
            "fallback_urls": [FALLBACK],
        })
        probe_entered = threading.Event()
        cooldown_applied = threading.Event()
        result = {}
        errors = []

        def probe(url, timeout=5):
            if url == PRIMARY:
                probe_entered.set()
                if not cooldown_applied.wait(timeout=5):
                    raise AssertionError("cooldown thread did not run")
            return True, ""

        def resolver():
            try:
                result["info"] = send.resolve_proxy_info(refresh=True)
            except BaseException as exc:
                errors.append(exc)

        def cooldown():
            if not probe_entered.wait(timeout=5):
                errors.append(AssertionError("primary probe did not start"))
                return
            send._proxy_mark_cooldown(PRIMARY, "concurrent test")
            cooldown_applied.set()

        with mock.patch.object(send, "_proxy_alive", side_effect=probe):
            thread_a = threading.Thread(target=resolver)
            thread_b = threading.Thread(target=cooldown)
            thread_a.start()
            thread_b.start()
            thread_a.join(timeout=10)
            thread_b.join(timeout=10)

        self.assertFalse(thread_a.is_alive())
        self.assertFalse(thread_b.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(result["info"]["url"], FALLBACK)

    def test_requirements_403_prefers_api_proxy_and_rotates_next_resolution(self):
        self.configure({
            "url": PRIMARY,
            "fallback_urls": [FALLBACK],
        })
        api = mock.MagicMock()
        api.proxy = PRIMARY
        api.last_failure_stage = "requirements"
        api.last_failure_submitted = False
        api.last_send_certainty = "NOT_SUBMITTED"

        state = {}
        attempts = []
        with mock.patch.object(send, "ChatGPTAPI", return_value=api), \
             mock.patch.object(
                 send, "send_prompt", return_value=(403, None, None)
             ), \
             mock.patch.object(
                 send, "resolve_proxy_info",
                 return_value={"url": FALLBACK, "source": "test"},
             ), \
             mock.patch.object(
                 send, "_proxy_mark_cooldown",
                 wraps=send._proxy_mark_cooldown,
             ) as mark:
            result = send._attempt_create(
                state, "acct1", "prompt.md", attempts
            )

        self.assertEqual(result, (403, None))
        mark.assert_called_once()
        self.assertEqual(mark.call_args.args[0], PRIMARY)
        self.assertGreater(send._proxy_cooldown_remaining(PRIMARY), 0)

        with mock.patch.object(
            send, "_proxy_alive", return_value=(True, "")
        ):
            next_info = send.resolve_proxy_info()
        self.assertEqual(next_info["url"], FALLBACK)

    def test_explicit_proxy_config_does_not_autodetect_when_probe_fails(self):
        self.configure({
            "url": PRIMARY,
            "fallback_urls": [FALLBACK],
            "autodetect": True,
            "autodetect_ports": [7897],
        })

        def probe(url, timeout=5):
            return (False, "connection refused")

        with mock.patch.object(send, "_proxy_alive", side_effect=probe) as alive, \
             mock.patch.object(send, "_tcp_alive", return_value=True) as tcp_alive:
            info = send.resolve_proxy_info(refresh=True)

        self.assertEqual(info["url"], "")
        self.assertEqual(
            [call.args[0] for call in alive.call_args_list],
            [PRIMARY, FALLBACK],
        )
        tcp_alive.assert_not_called()

    def test_duplicate_candidates_are_probed_only_once(self):
        self.configure({
            "url": PRIMARY,
            "fallback_urls": [PRIMARY, FALLBACK],
        })
        with mock.patch.object(
            send, "_proxy_alive", return_value=(True, "")
        ) as alive:
            info = send.resolve_proxy_info(refresh=True)
        self.assertEqual(info["url"], PRIMARY)
        self.assertEqual(alive.call_count, 1)

    def test_environment_proxy_keeps_precedence_over_file_fallbacks(self):
        self.configure({
            "url": PRIMARY,
            "fallback_urls": [FALLBACK],
        })
        os.environ["CHATGPT_PROXY"] = FALLBACK_2
        with mock.patch.object(send, "_proxy_alive") as alive:
            info = send.resolve_proxy_info(refresh=True)
        self.assertEqual(info["url"], FALLBACK_2)
        self.assertEqual(info["source"], "env:CHATGPT_PROXY")
        alive.assert_not_called()

    def test_malformed_primary_url_invalid_port_does_not_leak_credentials(self):
        with self.assertRaises(ValueError) as ctx:
            send._proxy_config_candidates({
                "url": "http://alice:super-secret@proxy.example:notaport",
            })
        self.assertNotIn("alice", str(ctx.exception))
        self.assertNotIn("super-secret", str(ctx.exception))

    def test_malformed_primary_url_missing_hostname_does_not_leak_credentials(self):
        with self.assertRaises(ValueError) as ctx:
            send._proxy_config_candidates({
                "url": "http://alice:super-secret@:8080",
            })
        self.assertNotIn("alice", str(ctx.exception))
        self.assertNotIn("super-secret", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
