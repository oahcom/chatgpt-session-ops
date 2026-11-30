"""URL-guard tests for ``scripts/mcp_connector.py`` (issue #116).

``assert_safe_url`` is the SSRF gate in front of ``inspect --url <arbitrary>``.
Before this file the module had no test at all. Two defects are pinned here:

* ``100.64.0.0/10`` (RFC 6598 CGNAT, which contains the Alibaba Cloud
  instance-metadata endpoint ``100.100.100.200``) satisfied none of the six
  ``ipaddress`` predicates the guard used, so it was allowed through.
* ``urlparse(...).port`` raises ``ValueError`` for ``https://fe80::1/mcp`` and
  ``https://host:bad/x``; that escaped the guard and the caller.

Every rejection asserts the ``CheckError.code`` and, where a message is
asserted, the complete ``str(exc)``. Name-based cases patch
``socket.getaddrinfo`` so the suite never touches the network; the numeric
literal cases deliberately run the real resolution path.
"""

from __future__ import annotations

import ipaddress
import socket
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import mcp_connector  # noqa: E402
from mcp_connector import CheckError, assert_safe_url, inspect  # noqa: E402


def _addrinfo(*ips):
    """Shape ``getaddrinfo`` results the way ``assert_safe_url`` reads them."""
    out = []
    for ip in ips:
        if ":" in ip:
            out.append((socket.AF_INET6, socket.SOCK_STREAM, 6, "", (ip, 443, 0, 0)))
        else:
            out.append((socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443)))
    return out


def _resolver(mapping):
    """Fake ``getaddrinfo``: known names resolve, everything else fails DNS."""

    def fake(host, port, *args, **kwargs):
        try:
            return _addrinfo(*mapping[host.lower()])
        except KeyError:
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")

    return fake


class GuardTestCase(unittest.TestCase):
    def assert_rejected(self, url, code, message=None):
        with self.assertRaises(CheckError) as ctx:
            assert_safe_url(url)
        self.assertEqual(ctx.exception.code, code, url)
        if message is not None:
            self.assertEqual(str(ctx.exception), f"{code}: {message}", url)

    def assert_allowed(self, url):
        self.assertIsNone(assert_safe_url(url), url)


class TestUrlShapeRejections(GuardTestCase):
    """Scheme / credentials / fragment / missing host, all before any DNS."""

    def test_non_https_scheme(self):
        for url in ("http://x/mcp", "file://x/mcp", "ftp://x/mcp"):
            with self.subTest(url=url):
                self.assert_rejected(url, "INVALID_URL", "scheme must be https")

    def test_credentials_in_url(self):
        for url in ("https://u:p@host/mcp", "https://u@host/mcp"):
            with self.subTest(url=url):
                self.assert_rejected(
                    url, "INVALID_URL", "credentials in URL are not allowed"
                )

    def test_fragment(self):
        self.assert_rejected(
            "https://host/mcp#frag", "INVALID_URL", "fragment is not allowed"
        )

    def test_missing_host(self):
        self.assert_rejected("https:///mcp", "INVALID_URL", "missing host")


class TestAddressRejections(GuardTestCase):
    """Real resolution path: numeric literals need no DNS lookup."""

    LITERALS = (
        "127.0.0.1",
        "127.0.0.2",
        "10.0.0.1",
        "192.168.1.1",
        "172.16.0.1",
        "169.254.169.254",
        "0.0.0.0",
        "224.0.0.1",
        "198.18.0.1",
        "240.0.0.1",
        "255.255.255.255",
        "::1",
        "::",
        "fe80::1",
        "fc00::1",
        "64:ff9b::1",
        "2002::1",
    )

    def test_literal_addresses_rejected(self):
        for ip in self.LITERALS:
            host = f"[{ip}]" if ":" in ip else ip
            with self.subTest(ip=ip):
                self.assert_rejected(
                    f"https://{host}/mcp", "UNSAFE_ENDPOINT", f"{ip} resolves to {ip}"
                )

    def test_localhost_rejected_by_real_resolver(self):
        # Whether the resolver maps localhost or refuses it, the code must hold.
        for url in ("https://localhost/mcp", "https://LOCALHOST/mcp",
                    "https://localhost./mcp"):
            with self.subTest(url=url):
                with self.assertRaises(CheckError) as ctx:
                    assert_safe_url(url)
                self.assertEqual(ctx.exception.code, "UNSAFE_ENDPOINT")

    def test_localhost_message(self):
        with mock.patch.object(
            socket, "getaddrinfo", _resolver({"localhost": ("127.0.0.1", "::1")})
        ):
            self.assert_rejected(
                "https://localhost/mcp",
                "UNSAFE_ENDPOINT",
                "localhost resolves to 127.0.0.1",
            )

    def test_ambiguous_numeric_forms_rejected(self):
        # decimal / hex / octal / short forms. On glibc these resolve to
        # 127.0.0.1; on Windows they fail DNS. Mock the glibc behaviour so the
        # address check is the thing under test rather than the host resolver.
        names = ("2130706433", "0x7f000001", "0177.0.0.1", "127.1", "127.")
        fake = _resolver({name: ("127.0.0.1",) for name in names})
        for name in names:
            with self.subTest(name=name):
                with mock.patch.object(socket, "getaddrinfo", fake):
                    self.assert_rejected(
                        f"https://{name}/mcp",
                        "UNSAFE_ENDPOINT",
                        f"{name} resolves to 127.0.0.1",
                    )


class TestCgnatRejections(GuardTestCase):
    """RFC 6598 shared address space, incl. the Alibaba Cloud metadata IP."""

    def test_network_is_module_level(self):
        self.assertEqual(
            mcp_connector.CGNAT_NETWORK, ipaddress.ip_network("100.64.0.0/10")
        )
        self.assertIsInstance(mcp_connector.CGNAT_NETWORK, ipaddress.IPv4Network)

    def test_cgnat_rejected(self):
        for ip in ("100.64.0.0", "100.64.0.1", "100.100.100.200", "100.127.255.255"):
            with self.subTest(ip=ip):
                self.assert_rejected(
                    f"https://{ip}/mcp", "UNSAFE_ENDPOINT", f"{ip} resolves to {ip}"
                )

    def test_cgnat_boundaries_and_public_addresses_allowed(self):
        for ip in ("100.63.255.255", "100.128.0.0", "8.8.8.8", "1.1.1.1"):
            with self.subTest(ip=ip):
                self.assert_allowed(f"https://{ip}/mcp")


class TestMalformedPort(GuardTestCase):
    """``urlparse().port`` raises ValueError; it must surface as INVALID_URL."""

    def test_unbracketed_ipv6(self):
        self.assert_rejected(
            "https://fe80::1/mcp",
            "INVALID_URL",
            "malformed URL: 'https://fe80::1/mcp' has an invalid port",
        )

    def test_non_numeric_port(self):
        self.assert_rejected(
            "https://host:bad/x",
            "INVALID_URL",
            "malformed URL: 'https://host:bad/x' has an invalid port",
        )

    def test_out_of_range_port(self):
        self.assert_rejected(
            "https://host:99999999999/x",
            "INVALID_URL",
            "malformed URL: 'https://host:99999999999/x' has an invalid port",
        )

    def test_bracketed_ipv6_still_checked_as_address(self):
        self.assert_rejected(
            "https://[fe80::1]/mcp", "UNSAFE_ENDPOINT", "fe80::1 resolves to fe80::1"
        )

    def test_inspect_reports_invalid_url_instead_of_raising(self):
        res = inspect("https://host:bad/x")
        self.assertEqual(res.error, "INVALID_URL")
        self.assertEqual(
            res.notes, ["malformed URL: 'https://host:bad/x' has an invalid port"]
        )


if __name__ == "__main__":
    unittest.main()


class TestTransitionAddressRejections(GuardTestCase):
    """The CLI and MCP auth resolver share the same transition-address policy."""

    def test_private_transition_addresses_rejected_with_patched_dns(self):
        cases = (
            "2002:c0a8:0101::1",
            "2002::1",
            "2001:0000:c0a8:0101:0000:0000:f7f7:f7f7",
            "2001:0000:0808:0808:0000:0000:3f57:fefe",
            "::ffff:c0a8:0101",
            "2001:4860:4860::5efe:0a00:0001",
            "2001:4860:4860::200:5efe:0a00:0001",
            "64:ff9b::7f00:1",
            "64:ff9b::a00:1",
            "64:ff9b:1::a00:1",
        )
        for ip in cases:
            with self.subTest(ip=ip):
                with mock.patch.object(
                    socket, "getaddrinfo", _resolver({"callback.example.test": (ip,)})
                ):
                    self.assert_rejected(
                        "https://callback.example.test/mcp",
                        "UNSAFE_ENDPOINT",
                        f"callback.example.test resolves to {ipaddress.ip_address(ip)}",
                    )

    def test_public_transition_addresses_and_controls_allowed(self):
        cases = (
            "2002:0808:0808::1",
            "2001:0000:0808:0808:0000:0000:f7f7:f7f7",
            "::ffff:0808:0808",
            "2001:4860:4860::5efe:0808:0808",
            "2001:4860:4860::200:5efe:0808:0808",
            "64:ff9b::808:808",
            "93.184.216.34",
            "2606:4700:4700::1111",
        )
        for ip in cases:
            with self.subTest(ip=ip):
                with mock.patch.object(
                    socket, "getaddrinfo", _resolver({"callback.example.test": (ip,)})
                ):
                    self.assert_allowed("https://callback.example.test/mcp")


class TestPinnedRequestTransport(unittest.TestCase):
    """Exercise _request's actual socket/TLS/HTTP path, not just the URL helper."""

    URL = "https://mcp.example.test:8443/mcp?mode=probe"

    def _fake_response(self, status=200, headers=(), body=b"ok"):
        response = mock.Mock()
        response.status = status
        response.getheaders.return_value = list(headers)
        response.read.return_value = body
        return response

    def _transport_mocks(self, status=200, headers=(), body=b"ok"):
        raw = mock.Mock(name="raw_socket")
        tls = mock.Mock(name="tls_socket")
        context = mock.Mock()
        context.wrap_socket.return_value = tls
        connection = mock.Mock()
        connection.getresponse.return_value = self._fake_response(status, headers, body)
        return raw, tls, context, connection

    def test_request_connects_to_validated_numeric_ip_and_keeps_tls_hostname(self):
        raw, tls, context, connection = self._transport_mocks()
        dns = mock.Mock(side_effect=_resolver({
            "mcp.example.test": ("8.8.8.8", "2606:4700:4700::1111")
        }))
        with mock.patch.object(mcp_connector.socket, "getaddrinfo", dns), mock.patch.object(mcp_connector.socket, "create_connection", return_value=raw) as dial, \
             mock.patch.object(mcp_connector.ssl, "create_default_context", return_value=context), \
             mock.patch.object(mcp_connector.http.client, "HTTPConnection", return_value=connection):
            status, response_headers, body = mcp_connector._request(self.URL, "POST", b"{}")
        self.assertEqual((status, response_headers, body), (200, {}, "ok"))
        dns.assert_called_once_with("mcp.example.test", 8443, type=socket.SOCK_STREAM,
                                    proto=socket.IPPROTO_TCP)
        dial.assert_called_once_with(("8.8.8.8", 8443), timeout=20)
        context.wrap_socket.assert_called_once_with(raw, server_hostname="mcp.example.test")
        connection.request.assert_called_once()
        self.assertEqual(connection.request.call_args.args[:2], ("POST", "/mcp?mode=probe"))
        self.assertEqual(connection.request.call_args.kwargs["headers"]["Host"],
                         "mcp.example.test:8443")
        connection.close.assert_called_once()

    def test_dns_rebinding_cannot_change_pinned_connection(self):
        raw, tls, context, connection = self._transport_mocks()
        resolver = mock.Mock(side_effect=[_addrinfo("8.8.8.8"), _addrinfo("127.0.0.1")])
        with mock.patch.object(mcp_connector.socket, "getaddrinfo", resolver), \
             mock.patch.object(mcp_connector.socket, "create_connection", return_value=raw) as dial, \
             mock.patch.object(mcp_connector.ssl, "create_default_context", return_value=context), \
             mock.patch.object(mcp_connector.http.client, "HTTPConnection", return_value=connection):
            status, _, _ = mcp_connector._request(self.URL)
        self.assertEqual(status, 200)
        resolver.assert_called_once()
        dial.assert_called_once_with(("8.8.8.8", 8443), timeout=20)

    def test_non_public_answer_is_rejected_before_any_network_dial(self):
        with mock.patch.object(mcp_connector.socket, "getaddrinfo",
                               _resolver({"mcp.example.test": ("8.8.8.8", "10.0.0.7")})), \
             mock.patch.object(mcp_connector.socket, "create_connection") as dial:
            status, _, body = mcp_connector._request(self.URL)
        self.assertEqual(status, 0)
        self.assertIn("UNSAFE_ENDPOINT", body)
        dial.assert_not_called()

    def test_tls_certificate_validation_and_sni_use_original_hostname(self):
        raw, _, _, connection = self._transport_mocks()
        context = mcp_connector.ssl.create_default_context()
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.verify_mode, mcp_connector.ssl.CERT_REQUIRED)
        context.wrap_socket = mock.Mock(return_value=mock.Mock(name="verified_tls_socket"))
        with mock.patch.object(mcp_connector.socket, "getaddrinfo",
                               _resolver({"mcp.example.test": ("8.8.8.8",)})), \
             mock.patch.object(mcp_connector.socket, "create_connection", return_value=raw), \
             mock.patch.object(mcp_connector.ssl, "create_default_context", return_value=context), \
             mock.patch.object(mcp_connector.http.client, "HTTPConnection", return_value=connection):
            mcp_connector._request(self.URL)
        context.wrap_socket.assert_called_once_with(raw, server_hostname="mcp.example.test")

    def test_redirect_is_returned_without_following_location(self):
        raw, _, context, connection = self._transport_mocks(
            status=302, headers=(("Location", "https://127.0.0.1/private"),), body=b"redirect"
        )
        with mock.patch.object(mcp_connector.socket, "getaddrinfo",
                               _resolver({"mcp.example.test": ("8.8.8.8",)})), \
             mock.patch.object(mcp_connector.socket, "create_connection", return_value=raw), \
             mock.patch.object(mcp_connector.ssl, "create_default_context", return_value=context), \
             mock.patch.object(mcp_connector.http.client, "HTTPConnection", return_value=connection) as factory:
            status, headers, body = mcp_connector._request(self.URL)
        self.assertEqual(status, 302)
        self.assertEqual(headers["Location"], "https://127.0.0.1/private")
        self.assertEqual(body, "redirect")
        factory.assert_called_once()
        connection.request.assert_called_once()


class TestSecondaryMetadataValidation(unittest.TestCase):
    URL = "https://mcp.example.test/mcp"

    def test_resource_metadata_is_validated_before_request(self):
        calls = []
        def fake_request(url, *args, **kwargs):
            calls.append(url)
            return 401, {"WWW-Authenticate": 'Bearer resource_metadata="https://127.0.0.1/metadata"'}, ""
        with mock.patch.object(mcp_connector, "assert_safe_url") as validate, \
             mock.patch.object(mcp_connector, "_request", side_effect=fake_request):
            result = inspect(self.URL)
        self.assertEqual(calls, [self.URL, "https://127.0.0.1/metadata", "https://mcp.example.test/.well-known/oauth-authorization-server"])
        self.assertEqual([c.args[0] for c in validate.call_args_list],
                         [self.URL, "https://127.0.0.1/metadata", "https://mcp.example.test/.well-known/oauth-authorization-server"])
        self.assertTrue(result.auth_required)

    def test_malicious_resource_metadata_never_causes_network_request(self):
        calls = []
        def fake_request(url, *args, **kwargs):
            calls.append(url)
            return 401, {"WWW-Authenticate": 'resource_metadata="https://127.0.0.1/metadata"'}, ""
        def validate(url):
            if "127.0.0.1" in url:
                raise CheckError("UNSAFE_ENDPOINT", "loopback")
        with mock.patch.object(mcp_connector, "assert_safe_url", side_effect=validate), \
             mock.patch.object(mcp_connector, "_request", side_effect=fake_request):
            inspect(self.URL)
        self.assertEqual(calls, [self.URL, "https://mcp.example.test/.well-known/oauth-authorization-server"])
        self.assertNotIn("https://127.0.0.1/metadata", calls)

    def test_authorization_server_url_is_validated_before_each_metadata_request(self):
        calls = []
        def fake_request(url, *args, **kwargs):
            calls.append(url)
            if url == self.URL:
                return 401, {"WWW-Authenticate": 'resource_metadata="https://mcp.example.test/resource"'}, ""
            if url.endswith("/resource"):
                return 200, {}, '{"authorization_servers":["https://127.0.0.1"]}'
            return 0, {}, ""
        def validate(url):
            if "127.0.0.1" in url:
                raise CheckError("UNSAFE_ENDPOINT", "loopback")
        with mock.patch.object(mcp_connector, "assert_safe_url", side_effect=validate) as validate_mock, \
             mock.patch.object(mcp_connector, "_request", side_effect=fake_request):
            inspect(self.URL)
        self.assertEqual(calls, [self.URL, "https://mcp.example.test/resource"])
        validated = [c.args[0] for c in validate_mock.call_args_list]
        self.assertIn("https://127.0.0.1/.well-known/openid-configuration", validated)
        self.assertIn("https://127.0.0.1/.well-known/oauth-authorization-server", validated)

    def test_malicious_authorization_server_never_causes_network_request(self):
        calls = []
        def fake_request(url, *args, **kwargs):
            calls.append(url)
            if url == self.URL:
                return 401, {"WWW-Authenticate": 'resource_metadata="https://mcp.example.test/resource"'}, ""
            return 200, {}, '{"authorization_servers":["https://127.0.0.1"]}'
        def validate(url):
            if "127.0.0.1" in url:
                raise CheckError("UNSAFE_ENDPOINT", "loopback")
        with mock.patch.object(mcp_connector, "assert_safe_url", side_effect=validate), \
             mock.patch.object(mcp_connector, "_request", side_effect=fake_request):
            inspect(self.URL)
        self.assertEqual(calls, [self.URL, "https://mcp.example.test/resource"])

    def test_legal_discovery_flow_still_completes(self):
        calls = []
        def fake_request(url, *args, **kwargs):
            calls.append(url)
            if url == self.URL:
                return 401, {"WWW-Authenticate": 'resource_metadata="https://mcp.example.test/resource"'}, ""
            if url.endswith("/resource"):
                return 200, {}, '{"authorization_servers":["https://auth.example.test"]}'
            if url.endswith("openid-configuration"):
                return 200, {}, '{"code_challenge_methods_supported":["S256"],"registration_endpoint":"https://auth.example.test/register"}'
            return 404, {}, ""
        with mock.patch.object(mcp_connector, "assert_safe_url") as validate, \
             mock.patch.object(mcp_connector, "_request", side_effect=fake_request):
            result = inspect(self.URL)
        self.assertEqual(calls, [self.URL, "https://mcp.example.test/resource",
                                 "https://auth.example.test/.well-known/openid-configuration"])
        self.assertTrue(result.pkce)
        self.assertTrue(result.dcr)
        self.assertGreaterEqual(validate.call_count, 3)
