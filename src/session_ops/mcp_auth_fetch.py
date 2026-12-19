from __future__ import annotations
import base64
import http.client
import ipaddress
import json
import queue
import re
import socket
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlparse, urlunparse
from src.session_ops.authority import InvalidPrincipal, Principal
from src.session_ops.network_security import is_public_destination
from src.session_ops.scopes import (
    CHATGPT_SESSION_READ_SCOPE,
    CHATGPT_SESSION_WRITE_SCOPE,
    EVENTS_READ_SCOPE,
    EVENTS_WRITE_SCOPE,
)

import http.client
import ipaddress
import json
import queue
import socket
import sys
import threading
import time
import urllib.error
import urllib.request

from typing import Any, Dict
from urllib.parse import urlparse

from src.session_ops.network_security import is_public_destination
from src.session_ops.mcp_auth_claims import (
    AuthenticationError,
    AuthConfigurationError,
    JWKSFetchError,
    _parse_json_object,
)

MAX_JWKS_BYTES = 1048576
MAX_DISCOVERY_BYTES = 65536
DEFAULT_HTTP_TIMEOUT_SECONDS = 3.0
DNS_RESOLUTION_TIMEOUT_SECONDS = 5.0
_DNS_RESOLVER_SLOTS = threading.BoundedSemaphore(2)

def _facade_attr(name, default):
    """Read monkeypatchable symbols from the legacy authentication facade."""
    import sys

    facade = sys.modules.get("src.session_ops.mcp_auth")
    if facade is None:
        return default
    return getattr(facade, name, default)


def _validate_https_url(value: Any, description: str) -> str:
    if not isinstance(value, str) or not value:
        raise AuthenticationError("%s URL is missing" % description)

    try:
        parsed = urlparse(value)
        _ = parsed.port
    except ValueError as exc:
        raise AuthenticationError("%s URL is malformed" % description) from exc

    if parsed.scheme != "https" or not parsed.netloc:
        raise AuthenticationError("%s URL must use HTTPS" % description)
    if parsed.username is not None or parsed.password is not None:
        raise AuthenticationError("%s URL must not contain credentials" % description)
    if parsed.fragment:
        raise AuthenticationError("%s URL must not contain a fragment" % description)
    return value


def _remaining_before_deadline(deadline: float | None, message: str) -> float | None:
    if deadline is None:
        return None
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError(message)
    return remaining


def _is_loopback_host(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _getaddrinfo_bounded(
    host: str,
    port: int,
    *,
    deadline: float | None = None,
) -> list[tuple[Any, ...]]:
    """Run libc DNS resolution within both a per-lookup cap and a request deadline.

    getaddrinfo has no portable timeout. A daemon resolver thread prevents a
    stuck system resolver from pinning the MCP dispatcher or process shutdown;
    the semaphore prevents repeated timeouts from creating unbounded threads.
    """
    remaining = _remaining_before_deadline(
        deadline, "request deadline expired before DNS resolution"
    )
    acquire_timeout = 0.1 if remaining is None else min(0.1, remaining)
    slots = _facade_attr("_DNS_RESOLVER_SLOTS", _DNS_RESOLVER_SLOTS)
    if not slots.acquire(timeout=acquire_timeout):
        _remaining_before_deadline(
            deadline, "request deadline expired waiting for DNS capacity"
        )
        raise AuthenticationError("DNS resolver capacity is temporarily exhausted")
    if deadline is not None and time.monotonic() >= deadline:
        slots.release()
        raise TimeoutError("request deadline expired before DNS worker startup")
    result: queue.Queue[tuple[bool, Any]] = queue.Queue(maxsize=1)

    def resolve() -> None:
        try:
            result.put((True, socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)))
        except BaseException as exc:
            result.put((False, exc))
        finally:
            slots.release()

    try:
        worker = threading.Thread(target=resolve, name="mcp-dns-resolver", daemon=True)
        worker.start()
    except BaseException:
        slots.release()
        raise
    remaining = _remaining_before_deadline(
        deadline, "request deadline expired during DNS startup"
    )
    dns_timeout = _facade_attr(
        "DNS_RESOLUTION_TIMEOUT_SECONDS", DNS_RESOLUTION_TIMEOUT_SECONDS
    )
    wait_timeout = dns_timeout if remaining is None else min(dns_timeout, remaining)
    try:
        succeeded, value = result.get(timeout=wait_timeout)
    except queue.Empty as exc:
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("request deadline expired during DNS resolution") from exc
        raise AuthenticationError("DNS hostname resolution timed out") from exc
    _remaining_before_deadline(
        deadline, "request deadline expired during DNS resolution"
    )
    if not succeeded:
        raise value
    return value


def _resolve_validated_address(
    value: Any,
    description: str,
    *,
    deadline: float | None = None,
) -> str:
    """Validate an HTTPS URL and return the address the connection must use.

    The returned address is the first entry of the set that was fully checked.
    Returning it is the whole point: the caller pins the connection to this
    address instead of letting the HTTP client resolve the hostname again, which
    is what closes the rebinding window between validation and connect.

    Every answer is still checked. A hostname that resolves to one public and one
    private address is rejected, not silently filtered down to the public one,
    because a mixed answer is evidence of a hostile resolver, not of bad luck.
    """
    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutError("request deadline expired before URL validation")
    value = _validate_https_url(value, description)
    parsed = urlparse(value)
    host = parsed.hostname
    if not host:
        raise AuthenticationError("%s URL has no hostname" % description)

    try:
        literal = ipaddress.ip_address(host)
        addresses = [literal]
    except ValueError:
        try:
            records = _getaddrinfo_bounded(host, parsed.port or 443, deadline=deadline)
        except TimeoutError:
            raise
        except OSError as exc:
            raise AuthenticationError(
                "%s hostname could not be resolved" % description
            ) from exc
        addresses = []
        for record in records:
            try:
                addresses.append(ipaddress.ip_address(record[4][0]))
            except ValueError as exc:
                raise AuthenticationError(
                    "%s hostname resolved to an invalid address" % description
                ) from exc

    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutError("request deadline expired after URL resolution")
    if not addresses:
        raise AuthenticationError("%s hostname has no addresses" % description)

    # Fail closed if even one DNS answer is private, loopback, link-local,
    # reserved, multicast, unspecified, or otherwise non-global.
    if any(not is_public_destination(address) for address in addresses):
        raise AuthenticationError(
            "%s URL resolves to a non-public network address" % description
        )
    return str(addresses[0])


def _validate_public_https_url(
    value: Any,
    description: str,
    *,
    deadline: float | None = None,
) -> str:
    """Require HTTPS and reject destinations resolving to non-public IPs.

    Returns the URL unchanged. The address that was validated is discarded here;
    a call site that is about to open a connection must use
    _resolve_validated_address instead, so the check and the connect agree.
    """
    _facade_attr("_resolve_validated_address", _resolve_validated_address)(value, description, deadline=deadline)
    return value


def _validate_discovery_override_url(value: Any) -> str:
    """Validate an explicit discovery URL.

    Plain HTTP is permitted only for loopback addresses. Remote discovery
    overrides must use HTTPS and therefore retain normal certificate checks.
    """
    if not isinstance(value, str) or not value:
        raise AuthConfigurationError("discovery URL must be a non-empty string")

    try:
        parsed = urlparse(value)
        _ = parsed.port
    except ValueError as exc:
        raise AuthConfigurationError("discovery URL is malformed") from exc

    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise AuthConfigurationError("discovery URL must be absolute HTTP or HTTPS")
    if parsed.username is not None or parsed.password is not None:
        raise AuthConfigurationError("discovery URL must not contain credentials")
    if parsed.query or parsed.fragment:
        raise AuthConfigurationError("discovery URL must not contain query or fragment")
    if not parsed.path.endswith("/.well-known/openid-configuration"):
        raise AuthConfigurationError(
            "discovery URL must end with /.well-known/openid-configuration"
        )

    if parsed.scheme == "http":
        host = parsed.hostname or ""
        is_loopback = host.lower() == "localhost"
        if not is_loopback:
            try:
                is_loopback = ipaddress.ip_address(host).is_loopback
            except ValueError:
                is_loopback = False
        if not is_loopback:
            raise AuthConfigurationError(
                "plain HTTP discovery is allowed only on loopback"
            )

    return value


def _validate_fetch_url(value: str, description: str) -> None:
    """Validate fetch URLs; HTTP is restricted to loopback."""
    try:
        parsed = urlparse(value)
        _ = parsed.port
    except ValueError as exc:
        raise AuthenticationError("%s URL is malformed" % description) from exc

    if parsed.scheme == "http" and parsed.netloc:
        if not _is_loopback_host(parsed.hostname or ""):
            raise AuthenticationError("plain HTTP fetch is allowed only on loopback")
    elif not (parsed.scheme == "https" and parsed.netloc):
        raise AuthenticationError("%s URL must use HTTPS or loopback HTTP" % description)

    if parsed.username is not None or parsed.password is not None:
        raise AuthenticationError("%s URL must not contain credentials" % description)
    if parsed.fragment:
        raise AuthenticationError("%s URL must not contain a fragment" % description)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS connection that dials a validated IP but keeps the host for TLS.

    Two properties matter and both are asserted by tests:

    - the socket is opened to the IP that was validated, so a second DNS answer
      cannot redirect the connection;
    - server_hostname stays the original hostname, so SNI and certificate
      hostname verification still work. Pinning the address must not weaken TLS.
    """

    def __init__(
        self,
        host: str,
        *,
        pinned_ip: str,
        total_timeout: float | None = None,
        deadline: float | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(host, **kwargs)
        self._pinned_ip = pinned_ip
        self._total_timeout = total_timeout
        self._deadline = deadline
        self._deadline_timer = None
        self._deadline_lock = threading.Lock()
        self._deadline_expired = False
        # http.client may clear self.sock after handing a close-delimited
        # response body to HTTPResponse. Keep a separate reference only when
        # a wall-clock watchdog is active so it can interrupt body reads too.
        self._watchdog_sock = None

    def _expire_deadline(self) -> None:
        with self._deadline_lock:
            self._deadline_expired = True
            sock = self._watchdog_sock or self.sock
            self._watchdog_sock = None
            self.sock = None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass

    def cancel_deadline(self) -> None:
        with self._deadline_lock:
            timer, self._deadline_timer = self._deadline_timer, None
            self._watchdog_sock = None
        if timer is not None:
            timer.cancel()

    def _start_deadline_timer(self) -> None:
        if self._deadline is None and self._total_timeout is not None:
            self._deadline = time.monotonic() + self._total_timeout
        if self._deadline is not None:
            deadline_remaining = self._deadline - time.monotonic()
            if deadline_remaining <= 0:
                raise TimeoutError("HTTPS request exceeded its total deadline")
            self._deadline_timer = threading.Timer(
                deadline_remaining, self._expire_deadline
            )
            self._deadline_timer.daemon = True
            self._deadline_timer.start()

    def _open_pinned_socket(self, remaining: float | None) -> socket.socket:
        if self._deadline is None:
            # Non-callback JWKS fetches retain the standard helper and
            # its ordinary inactivity timeout; no watchdog is installed.
            sock = socket.create_connection(
                (self._pinned_ip, self.port),
                remaining,
                self.source_address,
            )
            with self._deadline_lock:
                self.sock = sock
            return sock
        # Register the raw socket before bind/connect. A timer that
        # fires while connect() is blocked can then shutdown/close the
        # exact socket instead of merely setting an expired flag.
        address = ipaddress.ip_address(self._pinned_ip)
        family = socket.AF_INET if address.version == 4 else socket.AF_INET6
        sock = socket.socket(family, socket.SOCK_STREAM, socket.IPPROTO_TCP)
        with self._deadline_lock:
            if self._deadline_expired:
                sock.close()
                raise TimeoutError("HTTPS request exceeded its total deadline")
            self.sock = sock
            self._watchdog_sock = sock
        sock.settimeout(remaining)
        if self.source_address:
            sock.bind(self.source_address)
        target = (
            (str(address), self.port)
            if address.version == 4
            else (str(address), self.port, 0, 0)
        )
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("HTTPS request exceeded its total deadline")
        sock.settimeout(remaining)
        sock.connect(target)
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("HTTPS request exceeded its total deadline")
        sock.settimeout(remaining)
        return sock

    def _apply_deadline_timeout(self, wrapped: Any) -> None:
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            self.sock = None
            wrapped.close()
            raise TimeoutError("HTTPS request exceeded its total deadline")
        # The timer owns the absolute deadline and closes this exact socket.
        # Giving the TLS socket the same per-operation timeout creates a race:
        # OpenSSL can raise its own TimeoutError before the watchdog thread runs,
        # so the request exits without the watchdog interrupting the handshake
        # (or a response-body read). Keep the socket blocking while the watchdog
        # is armed; cancel_deadline() is called only after the request completes.
        wrapped.settimeout(None)

    def _finalize_tls_handshake(self, wrapped: Any) -> None:
        with self._deadline_lock:
            if self._deadline_expired:
                wrapped.close()
                self.sock = None
                raise TimeoutError("HTTPS request exceeded its total deadline")
            self.sock = wrapped
            if self._deadline is not None:
                self._watchdog_sock = wrapped
                self._apply_deadline_timeout(wrapped)
        # For the real SSLContext this is the blocking TLS handshake. The
        # watchdog now owns the SSLSocket and can interrupt it at deadline.
        handshake = getattr(wrapped, "do_handshake", None)
        if callable(handshake):
            handshake()
        with self._deadline_lock:
            if self._deadline_expired:
                self.sock = None
                wrapped.close()
                raise TimeoutError("HTTPS request exceeded its total deadline")
            if self._deadline is not None:
                self._apply_deadline_timeout(wrapped)

    def connect(self) -> None:
        # A tunnel would hand the hostname to a proxy, which is exactly the
        # bypass this class exists to prevent. Refuse rather than silently
        # dial through it.
        if self._tunnel_host:
            raise OSError("HTTPS proxy tunnels are not supported")

        self._start_deadline_timer()

        remaining = (
            max(0.001, self._deadline - time.monotonic())
            if self._deadline is not None else self.timeout
        )
        try:
            sock = self._open_pinned_socket(remaining)
            # Defer the TLS handshake until the SSLSocket is installed as
            # self.sock. SSLContext.wrap_socket() normally performs the
            # handshake before returning; during that interval the raw socket
            # may already have been detached, so the watchdog cannot reliably
            # close the socket that is actually blocked in the handshake.
            wrapped = self._context.wrap_socket(
                sock,
                server_hostname=self.host,
                do_handshake_on_connect=False,
            )
            self._finalize_tls_handshake(wrapped)
        except BaseException:
            self.cancel_deadline()
            sock_to_close = self.sock
            self.sock = None
            if sock_to_close is not None:
                sock_to_close.close()
            raise


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    """Build HTTPS connections that use one request's validated IP."""

    def __init__(
        self,
        pinned_ip: str,
        *,
        total_timeout: float | None = None,
        deadline: float | None = None,
    ) -> None:
        self._pinned_ip = pinned_ip
        self._total_timeout = total_timeout
        self._deadline = deadline
        self._connections: list[_PinnedHTTPSConnection] = []
        super().__init__()

    def cancel_deadlines(self) -> None:
        for connection in self._connections:
            connection.cancel_deadline()

    def https_open(self, request: Any) -> Any:
        pinned_ip = self._pinned_ip
        total_timeout = self._total_timeout
        deadline = self._deadline
        owner = self

        class PinnedConnection(_PinnedHTTPSConnection):
            def __init__(self, host: str, **kwargs: Any) -> None:
                super().__init__(
                    host,
                    pinned_ip=pinned_ip,
                    total_timeout=total_timeout,
                    deadline=deadline,
                    **kwargs,
                )
                owner._connections.append(self)

        return self.do_open(
            PinnedConnection,
            request,
            context=self._context,
        )


def _default_json_fetcher(url: str, timeout: float, max_bytes: int) -> Dict[str, Any]:
    """Fetch one bounded JSON document using the stdlib.

    HTTPS is accepted normally. HTTP is accepted only for loopback URLs, which
    is used when a configured internal discovery URL maps the issuer's JWKS
    path onto the local Keycloak listener.
    """
    deadline = time.monotonic() + timeout
    handler = None

    class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
        def redirect_request(
            self, req, fp, code, msg, headers, newurl
        ):
            return None

    # ProxyHandler({}) is not decoration. build_opener installs a proxy handler
    # by default and urllib consults the system proxy configuration, including
    # the Windows registry where no environment variable exists. With a proxy in
    # play the request never resolves the hostname locally at all -- the proxy
    # does -- so the address check above would describe a host the process never
    # contacts. Measured on this machine: validation resolved the hostname once,
    # and the actual connection went to 127.0.0.1:7000.
    try:
        _validate_fetch_url(url, "request")
        original_scheme = urlparse(url).scheme
        pinned_ip = None
        if original_scheme == "https":
            # DNS validation and the HTTPS watchdog share this request deadline.
            pinned_ip = _facade_attr("_resolve_validated_address", _resolve_validated_address)(
                url, "request", deadline=deadline
            )

        request = urllib.request.Request(
            url,
            headers={
                "Accept": "application/json",
                "User-Agent": "Session-Ops-MCP/1.0",
            },
            method="GET",
        )
        handlers = [
            urllib.request.ProxyHandler({}),
            _NoRedirectHandler(),
        ]
        if pinned_ip is not None:
            handler = _facade_attr("_PinnedHTTPSHandler", _PinnedHTTPSHandler)(pinned_ip, deadline=deadline)
            handlers.append(handler)
        opener = urllib.request.build_opener(*handlers)

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("identity endpoint request exceeded its total deadline")
        with opener.open(request, timeout=remaining) as response:
            final_url = response.geturl()
            _validate_fetch_url(final_url, "response")
            if urlparse(final_url).scheme == "https":
                _validate_public_https_url(final_url, "response", deadline=deadline)

            original = urlparse(url)
            final = urlparse(final_url)
            if original.scheme == "http" and (
                final.scheme != original.scheme
                or final.netloc.lower() != original.netloc.lower()
            ):
                raise AuthenticationError(
                    "internal identity endpoint redirected to another origin"
                )

            raw = response.read(max_bytes + 1)
    except AuthenticationError:
        raise
    except urllib.error.HTTPError as exc:
        # HTTPError is also a response object; close its body even when the
        # status is rejected so repeated identity fetch failures do not leak
        # sockets/file descriptors.
        try:
            exc.close()
        except Exception:
            pass
        raise JWKSFetchError("identity endpoint request failed") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise JWKSFetchError("identity endpoint request failed") from exc
    except Exception as exc:
        raise JWKSFetchError("identity endpoint request failed") from exc
    finally:
        if handler is not None:
            handler.cancel_deadlines()

    if len(raw) > max_bytes:
        raise AuthenticationError("identity endpoint response is too large")

    return _parse_json_object(raw, "identity endpoint response")
