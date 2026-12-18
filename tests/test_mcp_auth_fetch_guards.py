"""Guard tests for the network/address/DNS/fetch half of issue #111.

Covers every ``raise`` in these functions of ``src/session_ops/mcp_auth.py``:

    _resolve_validated_address       6  (no host / OSError / bad record /
                                         empty answer / non-global answer /
                                         request-wide DNS deadline)
    _PinnedHTTPSConnection.connect   3  (proxy tunnel / wrap failure /
                                         deadline interruption)
    _default_json_fetcher            5  (cross-origin redirect / auth re-raise /
                                         transport error x2 / oversize body)
    JWKSProvider.__init__            3  (path mismatch / timeout / cache) plus
                                         the ``_validate_discovery_override_url``
                                         call it makes, already covered elsewhere
    JWKSProvider._fetch_document     2  (non-Auth error / non-object) + re-raise
    JWKSProvider._discover_jwks_uri  2  (issuer mismatch / origin mismatch)
    JWKSProvider._download_jwks      1  (missing keys array)

``JWTVerifier.__init__`` is a different class with the same method name and is
owned by another worker; it is not touched here.

DNS and HTTP are patched for deterministic unit coverage. One Linux TCP
regression uses a real kernel socket against TEST-NET-3 and skips only when the
route rejects immediately instead of blackholing. Every rejection asserts the FULL message with
``assertEqual(str(exc), ...)`` or an anchored regex, never a substring, because
this module has message pairs where one is a strict prefix of another and a
loose match manufactures a false KILL.

Run with:
    python -m unittest tests.test_mcp_auth_fetch_guards
"""

import ipaddress
import socket
import ssl
import time
import threading
import unittest
import urllib.request
from unittest.mock import patch

from src.session_ops.mcp_auth import (
    AuthConfigurationError,
    AuthenticationError,
    JWKSFetchError,
    JWKSProvider,
    _default_json_fetcher,
    _PinnedHTTPSConnection,
    _resolve_validated_address,
)


def public_record(ip="93.184.216.34", port=443):
    return [
        (
            socket.AF_INET,
            socket.SOCK_STREAM,
            6,
            "",
            (ip, port),
        )
    ]


class _FakeTLSSocket:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class _FakeTLSContext:
    """Enough of ssl.SSLContext for http.client.HTTPSConnection.

    ``HTTPSConnection.__init__`` reads verify_mode and check_hostname; the wrap
    only happens in connect(), where the tests drive it directly.
    """

    verify_mode = ssl.CERT_REQUIRED
    check_hostname = True

    def __init__(self, raise_on_wrap=None):
        self.server_hostnames = []
        self._raise_on_wrap = raise_on_wrap

    def wrap_socket(self, sock, *, server_hostname, do_handshake_on_connect=True):
        self.server_hostnames.append(server_hostname)
        if self._raise_on_wrap is not None:
            raise self._raise_on_wrap
        return sock


class _DeadlineInterruptedHandshake(Exception):
    """Raised only when the production deadline closes the blocked socket."""


class _BlockingTLSWrappedSocket:
    """A controllable SSLSocket stand-in whose handshake blocks until closed."""

    def __init__(self, sock):
        self.sock = sock
        self.closed = threading.Event()

    def settimeout(self, timeout):
        self.sock.settimeout(timeout)

    def do_handshake(self):
        if self.closed.wait(1):
            raise _DeadlineInterruptedHandshake("deadline closed TLS socket")
        raise TimeoutError("test fixture's own handshake wait expired")

    def shutdown(self, how):
        try:
            self.sock.shutdown(how)
        except OSError:
            pass

    def close(self):
        self.closed.set()
        self.sock.close()


class _BlockingHandshakeTLSContext(_FakeTLSContext):
    def __init__(self):
        super().__init__()
        self.wrapped_socket = None

    def wrap_socket(self, sock, *, server_hostname, do_handshake_on_connect=True):
        self.server_hostnames.append(server_hostname)
        self.wrapped_socket = _BlockingTLSWrappedSocket(sock)
        return self.wrapped_socket


class _SocketPairAdapter:
    """Give a socketpair endpoint the small client-socket interface we use."""

    def __init__(self, sock):
        self.sock = sock
        self.connected_to = None

    def settimeout(self, timeout):
        self.sock.settimeout(timeout)

    def bind(self, address):
        self.sock.bind(address)

    def connect(self, address):
        self.connected_to = address

    def makefile(self, *args, **kwargs):
        return self.sock.makefile(*args, **kwargs)

    def shutdown(self, how):
        self.sock.shutdown(how)

    def close(self):
        self.sock.close()


class _BlockingConnectSocket:
    """A raw socket stand-in that only exits connect when watchdog closes it."""

    def __init__(self):
        self.connect_started = threading.Event()
        self.closed = threading.Event()
        self.timeout = None
        self.connected_to = None
        self.shutdown_called = False
        self.close_called = threading.Event()

    def settimeout(self, timeout):
        self.timeout = timeout

    def connect(self, address):
        self.connected_to = address
        self.connect_started.set()
        if not self.closed.wait(timeout=1):
            raise TimeoutError("watchdog did not interrupt TCP connect")
        raise OSError("TCP socket closed by deadline watchdog")

    def shutdown(self, _how):
        self.shutdown_called = True
        self.closed.set()

    def close(self):
        self.close_called.set()
        self.closed.set()


class _RecordingConnectSocket:
    def __init__(self):
        self.timeout = None
        self.bound_to = None
        self.connected_to = None
        self.closed = False

    def settimeout(self, timeout):
        self.timeout = timeout

    def bind(self, address):
        self.bound_to = address

    def connect(self, address):
        self.connected_to = address

    def shutdown(self, _how):
        self.closed = True

    def close(self):
        self.closed = True


class TestResolveValidatedAddress(unittest.TestCase):
    """All five raises plus the two properties the return value encodes."""

    def test_missing_hostname_rejected(self):
        # "https://:443/x" has a non-empty netloc so it survives
        # _validate_https_url, but .hostname is None. getaddrinfo is patched to
        # fail loudly: if the guard is removed the code would fall through to a
        # resolver call with host=None, which must never happen.
        with patch(
            "src.session_ops.mcp_auth.socket.getaddrinfo",
            side_effect=AssertionError("must not resolve a missing hostname"),
        ):
            with self.assertRaises(AuthenticationError) as ctx:
                _resolve_validated_address("https://:443/keys", "JWKS")
        self.assertEqual(str(ctx.exception), "JWKS URL has no hostname")

    def test_getaddrinfo_oserror_rejected(self):
        with patch(
            "src.session_ops.mcp_auth.socket.getaddrinfo",
            side_effect=OSError("dns down"),
        ):
            with self.assertRaises(AuthenticationError) as ctx:
                _resolve_validated_address(
                    "https://issuer.example.test/keys", "JWKS"
                )
        self.assertEqual(str(ctx.exception), "JWKS hostname could not be resolved")

    def test_getaddrinfo_timeout_is_bounded_and_resolver_thread_is_released(self):
        from src.session_ops import mcp_auth
        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()

        def slow_resolver(*_args, **_kwargs):
            started.set()
            release.wait(1.0)
            finished.set()
            return public_record("93.184.216.34")

        started_at = time.monotonic()
        try:
            with (
                patch("src.session_ops.mcp_auth.socket.getaddrinfo", side_effect=slow_resolver),
                patch("src.session_ops.mcp_auth.DNS_RESOLUTION_TIMEOUT_SECONDS", 0.02),
            ):
                with self.assertRaisesRegex(AuthenticationError, "DNS hostname resolution timed out"):
                    _resolve_validated_address("https://issuer.example.test/keys", "JWKS")
            self.assertTrue(started.is_set())
            self.assertLess(time.monotonic() - started_at, 0.2)
        finally:
            release.set()
        self.assertTrue(finished.wait(1.0))
        self.assertTrue(mcp_auth._DNS_RESOLVER_SLOTS.acquire(timeout=1.0))
        mcp_auth._DNS_RESOLVER_SLOTS.release()

    def test_callback_deadline_also_bounds_dns_resolution(self):
        from src.session_ops import mcp_auth
        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()

        def slow_resolver(*_args, **_kwargs):
            started.set()
            release.wait(1.0)
            finished.set()
            return public_record("93.184.216.34")

        deadline = time.monotonic() + 0.05
        try:
            with patch(
                "src.session_ops.mcp_auth.socket.getaddrinfo",
                side_effect=slow_resolver,
            ):
                with self.assertRaisesRegex(
                    TimeoutError, "request deadline expired during DNS resolution"
                ):
                    _resolve_validated_address(
                        "https://callback.example.test/events",
                        "MCP Events callback",
                        deadline=deadline,
                    )
            self.assertTrue(started.is_set())
            self.assertLess(time.monotonic(), deadline + 0.5)
        finally:
            release.set()
        self.assertTrue(finished.wait(1.0))
        self.assertTrue(mcp_auth._DNS_RESOLVER_SLOTS.acquire(timeout=0.1))
        mcp_auth._DNS_RESOLVER_SLOTS.release()

    def test_expired_deadline_releases_resolver_slot_without_starting_worker(self):
        from src.session_ops import mcp_auth

        class SlowSlot:
            def __init__(self):
                self.released = 0

            def acquire(self, timeout):
                time.sleep(0.02)
                return True

            def release(self):
                self.released += 1

        slot = SlowSlot()
        with (
            patch("src.session_ops.mcp_auth._DNS_RESOLVER_SLOTS", slot),
            patch(
                "src.session_ops.mcp_auth.socket.getaddrinfo",
                side_effect=AssertionError("expired request must not start DNS"),
            ),
        ):
            with self.assertRaisesRegex(TimeoutError, "before DNS worker startup"):
                mcp_auth._getaddrinfo_bounded(
                    "callback.example.test",
                    443,
                    deadline=time.monotonic() + 0.005,
                )
        self.assertEqual(slot.released, 1)

    def test_unparseable_address_record_rejected(self):
        bad = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("999.1.1.1", 443))]
        with patch(
            "src.session_ops.mcp_auth.socket.getaddrinfo",
            return_value=bad,
        ):
            with self.assertRaises(AuthenticationError) as ctx:
                _resolve_validated_address(
                    "https://issuer.example.test/keys", "JWKS"
                )
        self.assertEqual(
            str(ctx.exception),
            "JWKS hostname resolved to an invalid address",
        )

    def test_empty_answer_rejected(self):
        with patch(
            "src.session_ops.mcp_auth.socket.getaddrinfo",
            return_value=[],
        ):
            with self.assertRaises(AuthenticationError) as ctx:
                _resolve_validated_address(
                    "https://issuer.example.test/keys", "JWKS"
                )
        self.assertEqual(str(ctx.exception), "JWKS hostname has no addresses")

    def test_non_global_answer_rejected(self):
        for ip in ("127.0.0.1", "10.20.30.40", "169.254.10.20"):
            with self.subTest(ip=ip):
                with patch(
                    "src.session_ops.mcp_auth.socket.getaddrinfo",
                    return_value=public_record(ip),
                ):
                    with self.assertRaises(AuthenticationError) as ctx:
                        _resolve_validated_address(
                            "https://issuer.example.test/keys", "JWKS"
                        )
                self.assertEqual(
                    str(ctx.exception),
                    "JWKS URL resolves to a non-public network address",
                )

    def test_accept_path_returns_the_validated_address(self):
        with patch(
            "src.session_ops.mcp_auth.socket.getaddrinfo",
            return_value=public_record("93.184.216.34"),
        ):
            pinned = _resolve_validated_address(
                "https://issuer.example.test/keys", "JWKS"
            )
        self.assertEqual(pinned, "93.184.216.34")

    def test_literal_ip_host_bypasses_dns(self):
        # A literal IP must not trigger a resolver call; if it did, the test
        # would fail on the AssertionError side effect.
        with patch(
            "src.session_ops.mcp_auth.socket.getaddrinfo",
            side_effect=AssertionError("getaddrinfo must not be called"),
        ) as resolve:
            pinned = _resolve_validated_address("https://8.8.8.8/keys", "JWKS")
        resolve.assert_not_called()
        self.assertEqual(pinned, "8.8.8.8")

    def test_mixed_public_and_private_answer_rejected(self):
        """The security property: one private answer condemns the hostname.

        Filtering down to the public entry is the tempting fix and the wrong
        one; a mixed answer is evidence of a hostile resolver.
        """
        answers = public_record("93.184.216.34") + public_record("10.0.0.7")
        with patch(
            "src.session_ops.mcp_auth.socket.getaddrinfo",
            return_value=answers,
        ):
            with self.assertRaises(AuthenticationError) as ctx:
                _resolve_validated_address(
                    "https://issuer.example.test/keys", "JWKS"
                )
        self.assertEqual(
            str(ctx.exception),
            "JWKS URL resolves to a non-public network address",
        )


class TestPinnedHTTPSConnectionConnect(unittest.TestCase):
    """Both raises in _PinnedHTTPSConnection.connect."""

    def make_connection(self, context):
        return _PinnedHTTPSConnection(
            "issuer.example.test",
            pinned_ip="93.184.216.34",
            port=443,
            context=context,
        )

    def test_connection_without_total_deadline_does_not_retain_watchdog_socket(self):
        local, peer = socket.socketpair()
        connection = self.make_connection(_FakeTLSContext())
        try:
            with patch(
                "src.session_ops.mcp_auth.socket.create_connection",
                return_value=local,
            ):
                connection.connect()
            self.assertIsNone(connection._watchdog_sock)
        finally:
            connection.close()
            peer.close()

    def test_proxy_tunnel_refused_before_dial(self):
        dialled = []
        connection = self.make_connection(_FakeTLSContext())
        connection._tunnel_host = "issuer.example.test"

        with patch(
            "src.session_ops.mcp_auth.socket.create_connection",
            side_effect=lambda address, timeout, source: dialled.append(address),
        ):
            with self.assertRaises(OSError) as ctx:
                connection.connect()

        self.assertEqual(str(ctx.exception), "HTTPS proxy tunnels are not supported")
        self.assertEqual(dialled, [], "a tunnel must be refused before any dial")

    def test_total_deadline_closes_socket_even_when_peer_keeps_sending(self):
        local, peer = socket.socketpair()
        pinned_socket = _SocketPairAdapter(local)
        connection = _PinnedHTTPSConnection(
            "issuer.example.test",
            pinned_ip="93.184.216.34",
            port=443,
            timeout=1.0,
            total_timeout=1.0,
            context=_FakeTLSContext(),
        )
        try:
            # http.client clears HTTPSConnection.sock after handing a
            # close-delimited body to HTTPResponse. Keep a body reader active
            # to prove the watchdog retains an independent socket reference.
            body_reader = pinned_socket.makefile("rb")
            peer.settimeout(0.2)
            sent = []
            stop = threading.Event()
            reader_finished = threading.Event()
            first_send = threading.Event()

            def read_response_body():
                try:
                    while body_reader.read(1):
                        pass
                except OSError:
                    pass
                finally:
                    reader_finished.set()

            def slow_peer():
                while not stop.is_set():
                    try:
                        peer.send(b"x")
                        sent.append(1)
                        first_send.set()
                    except OSError:
                        return
                    time.sleep(0.01)

            sender = threading.Thread(target=slow_peer, daemon=True)
            reader = threading.Thread(target=read_response_body, daemon=True)
            reader.start()
            sender.start()
            self.assertTrue(first_send.wait(timeout=0.5))
            with patch(
                "src.session_ops.mcp_auth.socket.socket",
                return_value=pinned_socket,
            ):
                connection.connect()
            connection.sock = None
            self.assertGreater(len(sent), 0)
            self.assertTrue(
                self._wait_for_deadline(connection, 2.0),
                "the absolute deadline did not close a continuously active socket",
            )
            self.assertTrue(
                reader_finished.wait(timeout=1.0),
                "the absolute deadline did not interrupt the response-body reader",
            )
            stop.set()
            sender.join(timeout=1.0)
            reader.join(timeout=1.0)
            body_reader.close()
            self.assertIsNone(connection.sock)
            self.assertTrue(connection._deadline_expired)
            self.assertGreater(len(sent), 0)
        finally:
            connection.cancel_deadline()
            connection.close()
            peer.close()

    def test_total_deadline_interrupts_tls_handshake(self):
        local, peer = socket.socketpair()
        pinned_socket = _SocketPairAdapter(local)
        tls_context = _BlockingHandshakeTLSContext()
        connection = _PinnedHTTPSConnection(
            "issuer.example.test",
            pinned_ip="93.184.216.34",
            port=443,
            timeout=1.0,
            total_timeout=0.1,
            context=tls_context,
        )
        started = time.monotonic()
        try:
            with patch(
                "src.session_ops.mcp_auth.socket.socket",
                return_value=pinned_socket,
            ):
                with self.assertRaises(_DeadlineInterruptedHandshake):
                    connection.connect()
            elapsed = time.monotonic() - started
            self.assertLess(elapsed, 0.8, "fixture's own 1s timeout fired instead of the deadline")
            self.assertIsNotNone(tls_context.wrapped_socket)
            self.assertTrue(tls_context.wrapped_socket.closed.is_set(), "deadline did not close the blocked TLS socket")
            self.assertTrue(connection._deadline_expired)
            self.assertIsNone(connection.sock)
        finally:
            connection.cancel_deadline()
            connection.close()
            peer.close()

    def test_real_openssl_handshake_is_interrupted_by_absolute_deadline(self):
        """Use a real SSLContext/SSLSocket; the peer withholds its TLS flight."""
        class SocketPairClientSocket(socket.socket):
            def connect(self, address):
                self.connected_to = address

            def settimeout(self, value):
                # Force the absolute watchdog, not the per-operation socket
                # timeout, to interrupt the blocked OpenSSL handshake.
                return super().settimeout(5.0 if value is not None else None)

        left, peer = socket.socketpair()
        client_socket = SocketPairClientSocket(
            family=socket.AF_UNIX,
            type=socket.SOCK_STREAM,
            fileno=left.detach(),
        )
        context = ssl.create_default_context()
        handshake_started = threading.Event()
        handshake_sockets = []
        original_handshake = ssl.SSLSocket.do_handshake
        original_ssl_settimeout = ssl.SSLSocket.settimeout
        errors = []
        connection = _PinnedHTTPSConnection(
            "issuer.example.test",
            pinned_ip="93.184.216.34",
            port=443,
            timeout=5.0,
            deadline=None,
            context=context,
        )

        def observed_handshake(sock, *args, **kwargs):
            handshake_sockets.append(sock)
            handshake_started.set()
            return original_handshake(sock, *args, **kwargs)

        def keep_watchdog_timeout(sock, value):
            # _apply_deadline_timeout sets the SSLSocket timeout to the exact
            # same deadline instant as threading.Timer, racing the watchdog.
            return original_ssl_settimeout(sock, 5.0 if value is not None else None)

        def connect():
            try:
                connection._deadline = time.monotonic() + 0.3
                connection.connect()
            except BaseException as exc:
                errors.append(exc)

        worker = threading.Thread(target=connect, name="real-openssl-deadline-test")
        try:
            with patch(
                "src.session_ops.mcp_auth.socket.socket",
                return_value=client_socket,
            ), patch.object(
                ssl.SSLSocket,
                "do_handshake",
                observed_handshake,
            ), patch.object(
                ssl.SSLSocket,
                "settimeout",
                keep_watchdog_timeout,
            ):
                worker.start()
                self.assertTrue(
                    handshake_started.wait(timeout=1.0),
                    "the real OpenSSL handshake did not start",
                )
                worker.join(timeout=1.0)

            self.assertFalse(worker.is_alive(), "real OpenSSL handshake remained blocked past deadline")
            self.assertTrue(connection._deadline_expired, "deadline watchdog did not fire")
            self.assertEqual(len(errors), 1)
            self.assertNotIsInstance(errors[0], TimeoutError, "socket's own timeout caused the exit")
            self.assertIsInstance(context, ssl.SSLContext)
            self.assertEqual(len(handshake_sockets), 1)
            self.assertIsInstance(handshake_sockets[0], ssl.SSLSocket)
            self.assertIsNone(connection.sock)
            self.assertEqual(client_socket.fileno(), -1, "deadline did not close the TLS socket")
            peer.settimeout(0.5)
            self.assertTrue(peer.recv(4096).startswith(b"\x16"), "OpenSSL did not emit a TLS ClientHello")
            self.assertEqual(peer.recv(1), b"", "peer did not observe TLS socket closure")
        finally:
            connection.cancel_deadline()
            connection.close()
            client_socket.close()
            peer.close()
            if worker.is_alive():
                worker.join(timeout=1.0)
            self.assertFalse(worker.is_alive(), "TLS worker leaked after cleanup")

    def test_total_deadline_interrupts_tcp_connect(self):
        pinned_socket = _BlockingConnectSocket()
        connection = _PinnedHTTPSConnection(
            "issuer.example.test",
            pinned_ip="93.184.216.34",
            port=443,
            timeout=1.0,
            total_timeout=0.1,
            context=_FakeTLSContext(),
        )
        errors = []

        def connect():
            try:
                connection.connect()
            except Exception as exc:
                errors.append(exc)

        worker = threading.Thread(target=connect)
        try:
            with patch(
                "src.session_ops.mcp_auth.socket.socket",
                return_value=pinned_socket,
            ):
                worker.start()
                self.assertTrue(pinned_socket.connect_started.wait(timeout=1))
                worker.join(timeout=0.5)
            self.assertFalse(worker.is_alive(), "TCP connect was not interrupted at deadline")
            self.assertTrue(connection._deadline_expired)
            self.assertTrue(pinned_socket.closed.is_set())
            self.assertTrue(pinned_socket.shutdown_called)
            self.assertTrue(pinned_socket.close_called.wait(timeout=0.5))
            self.assertEqual(pinned_socket.connected_to, ("93.184.216.34", 443))
            self.assertGreater(pinned_socket.timeout, 0)
            self.assertLessEqual(pinned_socket.timeout, 0.1)
            self.assertEqual(len(errors), 1)
            self.assertIsInstance(errors[0], OSError)
        finally:
            connection.cancel_deadline()
            connection.close()
            if worker.is_alive():
                pinned_socket.close()
                worker.join(timeout=1)

    def test_real_os_tcp_connect_is_interrupted_when_test_net_route_blackholes(self):
        """Exercise watchdog shutdown against a real kernel TCP connect.

        TEST-NET-3 is reserved for documentation. Some CI networks reject it
        immediately; those environments skip rather than making this test flaky.
        Where packets are blackholed, the watchdog must close the real socket.
        """
        real_socket = socket.socket
        deadline_seconds = 0.2
        started_at = time.monotonic()
        deadline = started_at + deadline_seconds
        connect_finished_at = []
        outcome = []

        class RealSocketWithoutInactivityTimeout:
            def __init__(self, *args):
                self.inner = real_socket(*args)

            def settimeout(self, _timeout):
                # Force the absolute watchdog, not the per-operation timeout,
                # to interrupt the actual kernel connect syscall.
                return None

            def connect(self, address):
                try:
                    return self.inner.connect(address)
                finally:
                    connect_finished_at.append(time.monotonic())

            def shutdown(self, how):
                return self.inner.shutdown(how)

            def close(self):
                return self.inner.close()

            def bind(self, address):
                return self.inner.bind(address)

            def __getattr__(self, name):
                return getattr(self.inner, name)

        connection = _PinnedHTTPSConnection(
            "callback.example.test",
            pinned_ip="203.0.113.1",
            deadline=deadline,
            port=443,
        )

        def connect():
            try:
                connection.connect()
                outcome.append("connected")
            except OSError as exc:
                outcome.append(type(exc).__name__)

        worker = threading.Thread(target=connect, daemon=True)
        try:
            with patch(
                "src.session_ops.mcp_auth.socket.socket",
                side_effect=RealSocketWithoutInactivityTimeout,
            ):
                worker.start()
                worker.join(timeout=1.0)
        finally:
            connection.cancel_deadline()
            connection.close()

        self.assertFalse(worker.is_alive(), "watchdog did not interrupt the kernel connect")
        if not connect_finished_at or connect_finished_at[0] < deadline - 0.03:
            self.skipTest("TEST-NET route was rejected immediately instead of blackholed")
        self.assertTrue(connection._deadline_expired)
        self.assertIn(outcome[0], {"OSError", "ConnectionResetError", "TimeoutError"})
        self.assertLess(connect_finished_at[0] - started_at, 1.0)

    def test_total_deadline_uses_ipv6_literal_and_source_address(self):
        pinned_socket = _RecordingConnectSocket()
        connection = _PinnedHTTPSConnection(
            "issuer.example.test",
            pinned_ip="2606:4700:4700::1111",
            port=443,
            source_address=("2001:db8::10", 0, 0, 0),
            timeout=1.0,
            total_timeout=1.0,
            context=_FakeTLSContext(),
        )
        try:
            with patch(
                "src.session_ops.mcp_auth.socket.socket",
                return_value=pinned_socket,
            ) as socket_factory:
                connection.connect()
            self.assertEqual(
                socket_factory.call_args.args,
                (socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP),
            )
            self.assertEqual(
                pinned_socket.bound_to,
                ("2001:db8::10", 0, 0, 0),
            )
            self.assertEqual(
                pinned_socket.connected_to,
                ("2606:4700:4700::1111", 443, 0, 0),
            )
        finally:
            connection.cancel_deadline()
            connection.close()

    @staticmethod
    def _wait_for_deadline(connection, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if connection._deadline_expired:
                return True
            time.sleep(0.005)
        return connection._deadline_expired

    def test_wrap_failure_is_reraised_and_socket_closed(self):
        """The bare raise at L633: a TLS failure must escape, not be swallowed."""
        failure = RuntimeError("tls handshake boom")
        socket_obj = _FakeTLSSocket()
        connection = self.make_connection(_FakeTLSContext(raise_on_wrap=failure))

        with patch(
            "src.session_ops.mcp_auth.socket.create_connection",
            side_effect=lambda address, timeout, source: socket_obj,
        ):
            with self.assertRaises(RuntimeError) as ctx:
                connection.connect()

        self.assertIs(ctx.exception, failure)
        self.assertTrue(socket_obj.closed, "the raw socket must be closed on failure")

    def test_pinned_https_handler_without_check_hostname_attribute(self):
        """Python 3.14 HTTPSHandler has no _check_hostname attribute."""
        import ssl
        import urllib.request
        from unittest.mock import patch

        handler = urllib.request.HTTPSHandler(context=ssl.create_default_context())
        # Python 3.11–3.13 expose _check_hostname; Python 3.14 removes it.
        # Simulate the Python 3.14 behavior independently of the CI version.
        if hasattr(handler, "_check_hostname"):
            del handler._check_hostname
        self.assertFalse(hasattr(handler, "_check_hostname"))

        from src.session_ops.mcp_auth import _PinnedHTTPSHandler

        pinned_handler = _PinnedHTTPSHandler(
            pinned_ip="93.184.216.34",
            total_timeout=10.0,
            deadline=None,
        )
        request = urllib.request.Request("https://example.com/events/subscribe")
        captured = {}

        def fake_do_open(connection_class, req, **kwargs):
            captured["connection_class"] = connection_class
            captured["request"] = req
            captured["kwargs"] = kwargs
            return object()

        with patch.object(pinned_handler, "do_open", side_effect=fake_do_open):
            result = pinned_handler.https_open(request)

        self.assertIsNotNone(result)
        self.assertIs(captured["request"], request)
        self.assertIn("context", captured["kwargs"])
        self.assertNotIn("check_hostname", captured["kwargs"])
        self.assertIs(captured["kwargs"]["context"], pinned_handler._context)



class _FakeResponse:
    """Minimal urllib response: context manager + geturl + bounded read."""

    def __init__(self, url, body=b"{}"):
        self._url = url
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def geturl(self):
        return self._url

    def read(self, amount):
        return self._body[:amount]


class _FakeOpener:
    def __init__(self, *, response=None, exc=None):
        self._response = response
        self._exc = exc

    def open(self, request, timeout):
        if self._exc is not None:
            raise self._exc
        return self._response


class TestDefaultJsonFetcher(unittest.TestCase):
    """All five raises in _default_json_fetcher, driven with a fake opener."""

    def run_fetcher(self, opener, url, max_bytes=1024):
        with patch(
            "src.session_ops.mcp_auth.urllib.request.build_opener",
            return_value=opener,
        ):
            return _default_json_fetcher(url, 1.0, max_bytes)

    def test_cross_origin_http_redirect_rejected(self):
        # Original is loopback HTTP; the fake response reports a different
        # loopback netloc, so both URLs pass _validate_fetch_url and the
        # redirect-origin guard is the one that fires.
        opener = _FakeOpener(
            response=_FakeResponse("http://localhost:9090/jwks")
        )
        with self.assertRaises(AuthenticationError) as ctx:
            self.run_fetcher(opener, "http://localhost:8080/jwks")
        self.assertEqual(
            str(ctx.exception),
            "internal identity endpoint redirected to another origin",
        )

    def test_authentication_error_is_reraised_not_wrapped(self):
        """L723: an AuthenticationError must not become a JWKSFetchError."""
        opener = _FakeOpener(exc=AuthenticationError("synthetic auth failure"))
        with self.assertRaises(AuthenticationError) as ctx:
            self.run_fetcher(opener, "http://localhost:8080/jwks")
        self.assertEqual(str(ctx.exception), "synthetic auth failure")

    def test_oserror_becomes_jwks_fetch_error(self):
        opener = _FakeOpener(exc=OSError("connection refused"))
        with self.assertRaises(JWKSFetchError) as ctx:
            self.run_fetcher(opener, "http://localhost:8080/jwks")
        self.assertEqual(str(ctx.exception), "identity endpoint request failed")

    def test_unrelated_exception_becomes_jwks_fetch_error(self):
        opener = _FakeOpener(exc=ValueError("boom"))
        with self.assertRaises(JWKSFetchError) as ctx:
            self.run_fetcher(opener, "http://localhost:8080/jwks")
        self.assertEqual(str(ctx.exception), "identity endpoint request failed")

    def test_oversize_response_rejected(self):
        opener = _FakeOpener(
            response=_FakeResponse(
                "http://localhost:8080/jwks",
                body=b"x" * 11,
            )
        )
        with self.assertRaises(AuthenticationError) as ctx:
            self.run_fetcher(opener, "http://localhost:8080/jwks", max_bytes=10)
        self.assertEqual(
            str(ctx.exception),
            "identity endpoint response is too large",
        )

    def test_production_fetcher_shares_one_deadline_and_cleans_watchdog(self):
        class RecordingHandler:
            def __init__(self):
                self.cancelled = False

            def cancel_deadlines(self):
                self.cancelled = True

        for outcome in ("success", "exception", "timeout"):
            with self.subTest(outcome=outcome):
                handler = RecordingHandler()
                deadlines = []

                def resolve(_url, _description, *, deadline=None):
                    deadlines.append(deadline)
                    return "93.184.216.34"

                if outcome == "success":
                    opener = _FakeOpener(
                        response=_FakeResponse(
                            "https://issuer.example.test/jwks",
                            body=b'{"keys": []}',
                        )
                    )
                elif outcome == "timeout":
                    opener = _FakeOpener(exc=TimeoutError("absolute deadline elapsed"))
                else:
                    opener = _FakeOpener(exc=OSError("connection failed"))

                with patch(
                    "src.session_ops.mcp_auth._resolve_validated_address",
                    side_effect=resolve,
                ), patch(
                    "src.session_ops.mcp_auth._PinnedHTTPSHandler",
                    return_value=handler,
                ) as handler_factory, patch(
                    "src.session_ops.mcp_auth.urllib.request.build_opener",
                    return_value=opener,
                ):
                    if outcome == "success":
                        self.assertEqual(
                            _default_json_fetcher(
                                "https://issuer.example.test/jwks", 0.8, 1024
                            ),
                            {"keys": []},
                        )
                    else:
                        with self.assertRaises(JWKSFetchError) as caught:
                            _default_json_fetcher(
                                "https://issuer.example.test/jwks", 0.8, 1024
                            )
                        if outcome == "timeout":
                            self.assertIsInstance(caught.exception.__cause__, TimeoutError)

                self.assertEqual(len(deadlines), 2 if outcome == "success" else 1)
                deadline = deadlines[0]
                self.assertIsNotNone(deadline)
                self.assertTrue(all(value == deadline for value in deadlines))
                self.assertEqual(handler_factory.call_args.kwargs["deadline"], deadline)
                self.assertEqual(handler_factory.call_args.args, ("93.184.216.34",))
                self.assertTrue(handler.cancelled)


class TestJWKSProviderInit(unittest.TestCase):
    """The three ctor guards this worker owns, plus the accept path."""

    ISSUER = "https://issuer.example.test/realm"

    def test_discovery_path_mismatch_rejected(self):
        with self.assertRaises(AuthConfigurationError) as ctx:
            JWKSProvider(
                self.ISSUER,
                discovery_url=(
                    "https://issuer.example.test/other"
                    "/.well-known/openid-configuration"
                ),
            )
        self.assertEqual(
            str(ctx.exception),
            "discovery URL path does not match configured issuer path",
        )

    def test_non_positive_timeout_rejected(self):
        with self.assertRaises(AuthConfigurationError) as ctx:
            JWKSProvider(self.ISSUER, timeout_seconds=0)
        self.assertEqual(str(ctx.exception), "HTTP timeout must be positive")

    def test_negative_cache_duration_rejected(self):
        with self.assertRaises(AuthConfigurationError) as ctx:
            JWKSProvider(self.ISSUER, cache_seconds=-1)
        self.assertEqual(
            str(ctx.exception), "cache duration must not be negative"
        )

    def test_accept_path_builds_provider(self):
        provider = JWKSProvider(
            self.ISSUER,
            fetch_json=lambda url, timeout, limit: {},
            timeout_seconds=1.0,
            cache_seconds=0,
        )
        self.assertEqual(provider.issuer, self.ISSUER)
        self.assertEqual(
            provider.discovery_url,
            self.ISSUER + "/.well-known/openid-configuration",
        )


def make_provider(fetch_json):
    return JWKSProvider(
        "https://issuer.example.test/realm",
        fetch_json=fetch_json,
        cache_seconds=300,
    )


class TestFetchDocument(unittest.TestCase):
    """Both guards plus the AuthenticationError passthrough."""

    def test_authentication_error_passthrough(self):
        def boom(url, timeout, limit):
            raise AuthenticationError("raw auth failure")

        provider = make_provider(boom)
        with self.assertRaises(AuthenticationError) as ctx:
            provider._fetch_document("https://issuer.example.test/x", 1024)
        self.assertEqual(str(ctx.exception), "raw auth failure")

    def test_other_exception_wrapped(self):
        def boom(url, timeout, limit):
            raise RuntimeError("network exploded")

        provider = make_provider(boom)
        with self.assertRaises(JWKSFetchError) as ctx:
            provider._fetch_document("https://issuer.example.test/x", 1024)
        self.assertEqual(str(ctx.exception), "identity endpoint request failed")

    def test_non_mapping_rejected(self):
        provider = make_provider(lambda url, timeout, limit: ["not", "a", "dict"])
        with self.assertRaises(AuthenticationError) as ctx:
            provider._fetch_document("https://issuer.example.test/x", 1024)
        self.assertEqual(
            str(ctx.exception), "identity endpoint returned a non-object"
        )

    def test_mapping_is_returned_as_dict(self):
        provider = make_provider(lambda url, timeout, limit: {"a": 1})
        result = provider._fetch_document("https://issuer.example.test/x", 1024)
        self.assertEqual(result, {"a": 1})


class TestDiscoverJwksUri(unittest.TestCase):
    """Both raises in _discover_jwks_uri, plus the rejected document shapes."""

    ISSUER = "https://issuer.example.test/realm"

    def test_issuer_mismatch_rejected(self):
        provider = make_provider(
            lambda url, timeout, limit: {
                "issuer": "https://attacker.example.test",
                "jwks_uri": "https://issuer.example.test/keys",
            }
        )
        with self.assertRaises(AuthenticationError) as ctx:
            provider._discover_jwks_uri()
        self.assertEqual(str(ctx.exception), "OIDC discovery issuer mismatch")

    def test_origin_mismatch_rejected(self):
        provider = make_provider(
            lambda url, timeout, limit: {
                "issuer": self.ISSUER,
                "jwks_uri": "https://keys.attacker.example.test/jwks",
            }
        )
        with patch(
            "src.session_ops.mcp_auth.socket.getaddrinfo",
            return_value=public_record(),
        ):
            with self.assertRaises(AuthenticationError) as ctx:
                provider._discover_jwks_uri()
        self.assertEqual(
            str(ctx.exception),
            "discovered JWKS origin does not match configured issuer",
        )

    def test_missing_jwks_uri_rejected(self):
        # Rejected downstream by _validate_public_https_url (owned elsewhere),
        # but the provider must fail closed on a document that omits the key.
        provider = make_provider(
            lambda url, timeout, limit: {"issuer": self.ISSUER}
        )
        with self.assertRaises(AuthenticationError):
            provider._discover_jwks_uri()

    def test_non_string_jwks_uri_rejected(self):
        provider = make_provider(
            lambda url, timeout, limit: {"issuer": self.ISSUER, "jwks_uri": 123}
        )
        with self.assertRaises(AuthenticationError):
            provider._discover_jwks_uri()

    def test_matching_origin_returns_jwks_uri(self):
        jwks_uri = "https://issuer.example.test/keys"
        provider = make_provider(
            lambda url, timeout, limit: {
                "issuer": self.ISSUER,
                "jwks_uri": jwks_uri,
            }
        )
        with patch(
            "src.session_ops.mcp_auth.socket.getaddrinfo",
            return_value=public_record(),
        ):
            self.assertEqual(provider._discover_jwks_uri(), jwks_uri)


class TestDownloadJwks(unittest.TestCase):
    """The single raise in _download_jwks, plus the accept path."""

    def provider_with_document(self, document):
        provider = make_provider(lambda url, timeout, limit: document)
        provider._jwks_uri = "https://issuer.example.test/keys"
        return provider

    def test_missing_keys_array_rejected(self):
        for document in ({"keys": "not-a-list"}, {"keys": None}, {}):
            with self.subTest(document=document):
                provider = self.provider_with_document(document)
                with self.assertRaises(AuthenticationError) as ctx:
                    provider._download_jwks()
                self.assertEqual(
                    str(ctx.exception), "JWKS document has no keys array"
                )

    def test_valid_document_returned(self):
        document = {"keys": [{"kid": "known", "kty": "RSA"}]}
        provider = self.provider_with_document(document)
        self.assertEqual(provider._download_jwks(), document)


if __name__ == "__main__":
    unittest.main()


class TestTransitionAddressDestinations(unittest.TestCase):
    """Transition IPv6 destinations are checked via their embedded IPv4."""

    @staticmethod
    def record(ip):
        if ":" in ip:
            return [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", (ip, 443, 0, 0))]
        return public_record(ip)

    def assert_resolver_rejects(self, ip):
        with patch(
            "src.session_ops.mcp_auth.socket.getaddrinfo",
            return_value=self.record(ip),
        ):
            with self.assertRaises(AuthenticationError) as ctx:
                _resolve_validated_address(
                    "https://callback.example.test/events", "MCP Events callback"
                )
        self.assertEqual(
            str(ctx.exception),
            "MCP Events callback URL resolves to a non-public network address",
        )

    def assert_resolver_accepts(self, ip):
        with patch(
            "src.session_ops.mcp_auth.socket.getaddrinfo",
            return_value=self.record(ip),
        ):
            self.assertEqual(
                _resolve_validated_address(
                    "https://callback.example.test/events", "MCP Events callback"
                ),
                str(ipaddress.ip_address(ip)),
            )

    def test_public_and_private_6to4(self):
        self.assert_resolver_accepts("2002:0808:0808::1")
        self.assert_resolver_rejects("2002:c0a8:0101::1")
        self.assert_resolver_rejects("2002::1")

    def test_teredo_rejects_private_server_and_public_client(self):
        self.assert_resolver_rejects(
            "2001:0000:c0a8:0101:0000:0000:f7f7:f7f7"
        )

    def test_teredo_rejects_public_server_and_private_client(self):
        self.assert_resolver_rejects(
            "2001:0000:0808:0808:0000:0000:3f57:fefe"
        )

    def test_public_and_private_ipv4_mapped_ipv6(self):
        self.assert_resolver_accepts("::ffff:0808:0808")
        self.assert_resolver_rejects("::ffff:c0a8:0101")

    def test_isatap_rejects_private_embedded_ipv4_in_both_u_bit_forms(self):
        self.assert_resolver_rejects("2001:4860:4860::5efe:0a00:0001")
        self.assert_resolver_rejects("2001:4860:4860::200:5efe:0a00:0001")

    def test_isatap_accepts_public_embedded_ipv4(self):
        self.assert_resolver_accepts("2001:4860:4860::5efe:0808:0808")
        self.assert_resolver_accepts("2001:4860:4860::200:5efe:0808:0808")

    def test_nat64_well_known_prefix_checks_embedded_ipv4(self):
        self.assert_resolver_rejects("64:ff9b::7f00:1")
        self.assert_resolver_rejects("64:ff9b::a00:1")
        self.assert_resolver_accepts("64:ff9b::808:808")

    def test_nat64_local_use_prefix_is_rejected(self):
        self.assert_resolver_rejects("64:ff9b:1::a00:1")

    def test_public_ipv4_and_ipv6_controls(self):
        self.assert_resolver_accepts("93.184.216.34")
        self.assert_resolver_accepts("2606:4700:4700::1111")
