"""Slim unit tests for JWKSProvider stale-while-revalidate and bounded refresh wait."""

from __future__ import annotations

import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor

from src.session_ops.mcp_auth import (
    AuthConfigurationError,
    JWKSFetchError,
    JWKSProvider,
)

ISSUER = "https://issuer.example.test/realm"
KID_1 = "key-1"
KID_2 = "key-2"
JWK_1 = {"kid": KID_1, "kty": "RSA", "n": "AQAB", "e": "AQAB"}
JWK_2 = {"kid": KID_2, "kty": "RSA", "n": "AQAC", "e": "AQAB"}


def _make_provider(fetch_json, **kwargs) -> JWKSProvider:
    provider = JWKSProvider(ISSUER, fetch_json=fetch_json, **kwargs)
    provider._jwks_uri = ISSUER + "/protocol/openid-connect/certs"
    return provider


class TestJWKSConcurrentRefreshSlim(unittest.TestCase):
    def test_negative_stale_grace_or_refresh_wait_rejected(self):
        with self.assertRaises(AuthConfigurationError):
            JWKSProvider(ISSUER, fetch_json=lambda *a: {}, stale_grace_seconds=-1.0)
        with self.assertRaises(AuthConfigurationError):
            JWKSProvider(ISSUER, fetch_json=lambda *a: {}, refresh_wait_seconds=-0.1)

    def test_stale_grace_serves_known_kid_immediately_during_inflight_refresh(self):
        refresh_started = threading.Event()
        release_refresh = threading.Event()
        calls = 0

        def fetch_json(_url, _timeout, _max_bytes):
            nonlocal calls
            calls += 1
            if calls == 1:
                return {"keys": [JWK_1]}
            refresh_started.set()
            release_refresh.wait(timeout=2.0)
            return {"keys": [JWK_1, JWK_2]}

        provider = _make_provider(fetch_json, cache_seconds=60.0, stale_grace_seconds=30.0, refresh_wait_seconds=1.0)
        self.assertEqual(provider.get_jwk(KID_1)["kid"], KID_1)
        # Expire cache within stale grace window
        provider._expires_at = time.monotonic() - 1.0

        with ThreadPoolExecutor(max_workers=4) as pool:
            refresher = pool.submit(provider.get_jwk, KID_1)
            self.assertTrue(refresh_started.wait(2.0))
            # Concurrent caller for known kid returns stale key immediately without 503
            fast_jwk = provider.get_jwk(KID_1)
            self.assertEqual(fast_jwk["kid"], KID_1)
            # Concurrent caller for newly rotated kid waits for in-flight refresh and succeeds
            rotated_fut = pool.submit(provider.get_jwk, KID_2)
            time.sleep(0.03)
            release_refresh.set()
            self.assertEqual(refresher.result(timeout=2.0)["kid"], KID_1)
            self.assertEqual(rotated_fut.result(timeout=2.0)["kid"], KID_2)

        self.assertEqual(calls, 2)

    def test_cold_cache_waiters_coalesce_on_single_refresh(self):
        started = threading.Event()
        release = threading.Event()
        calls = 0

        def fetch_json(_url, _timeout, _max_bytes):
            nonlocal calls
            calls += 1
            started.set()
            release.wait(timeout=2.0)
            return {"keys": [JWK_1]}

        provider = _make_provider(fetch_json, cache_seconds=60.0, refresh_wait_seconds=2.0)
        with ThreadPoolExecutor(max_workers=4) as pool:
            f1 = pool.submit(provider.get_jwk, KID_1)
            self.assertTrue(started.wait(2.0))
            waiters = [pool.submit(provider.get_jwk, KID_1) for _ in range(3)]
            time.sleep(0.03)
            release.set()
            results = [f.result(timeout=2.0)["kid"] for f in (f1, *waiters)]

        self.assertEqual(results, [KID_1] * 4)
        self.assertEqual(calls, 1)

    def test_wait_timeout_fails_closed_when_refresh_exceeds_budget(self):
        started = threading.Event()
        release = threading.Event()

        def slow_fetch(_url, _timeout, _max_bytes):
            started.set()
            release.wait(timeout=2.0)
            return {"keys": [JWK_1]}

        provider = _make_provider(slow_fetch, cache_seconds=60.0, stale_grace_seconds=0.0, refresh_wait_seconds=0.05)
        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(provider.get_jwk, KID_1)
            self.assertTrue(started.wait(2.0))
            try:
                with self.assertRaisesRegex(JWKSFetchError, "already in progress"):
                    provider.get_jwk(KID_1)
            finally:
                release.set()
                f1.result(timeout=2.0)

    def test_refresh_failure_wakes_waiters_into_backoff_and_base_exception_clears_flag(self):
        started = threading.Event()
        release = threading.Event()

        def failing_fetch(_url, _timeout, _max_bytes):
            started.set()
            release.wait(timeout=2.0)
            raise JWKSFetchError("upstream 502")

        provider = _make_provider(failing_fetch, cache_seconds=60.0, refresh_wait_seconds=2.0)
        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(provider.get_jwk, KID_1)
            self.assertTrue(started.wait(2.0))
            f2 = pool.submit(provider.get_jwk, KID_1)
            time.sleep(0.03)
            release.set()
            with self.assertRaises(JWKSFetchError):
                f1.result(timeout=2.0)
            with self.assertRaisesRegex(JWKSFetchError, "backoff"):
                f2.result(timeout=2.0)

        # BaseException must clear _refresh_in_progress so provider never deadlocks
        class _Abort(BaseException):
            pass

        def abort_fetch(_url, _timeout, _max_bytes):
            raise _Abort("cancelled")

        p2 = _make_provider(abort_fetch, cache_seconds=60.0, refresh_wait_seconds=0.1)
        with self.assertRaises(_Abort):
            p2.get_jwk(KID_1)
        self.assertFalse(p2._refresh_in_progress)


if __name__ == "__main__":
    unittest.main()
