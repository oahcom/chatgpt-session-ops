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

import threading
import time

from typing import Any, Callable, Dict, Mapping, Optional
from urllib.parse import urlparse, urlunparse

from src.session_ops.mcp_auth_claims import (    DEFAULT_CLOCK_SKEW_SECONDS,

    AuthConfigurationError,
    AuthenticationError,
    AuthContext,
    JWKSFetchError,
    _NAMESPACE_RE,
    _decode_base64url,
    parse_jwt,
    principal_from_claims,
    select_jwk,
    validate_registered_claims,
)

from src.session_ops.mcp_auth_fetch import (
    DEFAULT_HTTP_TIMEOUT_SECONDS,
    MAX_DISCOVERY_BYTES,
    MAX_JWKS_BYTES,
    _default_json_fetcher,
    _validate_discovery_override_url,
    _validate_https_url,
    _validate_public_https_url,
)

DEFAULT_CACHE_SECONDS = 300.0
DEFAULT_STALE_GRACE_SECONDS = 30.0
DEFAULT_REFRESH_WAIT_SECONDS = 0.4
MIN_RSA_BITS = 2048

class JWKSProvider:
    """OIDC discovery and JWKS cache with bounded refresh behavior.

    ``fetch_json`` is injectable and must have signature
    ``fetch_json(url, timeout, max_bytes) -> Mapping``. It can be a simple
    deterministic test fake; no MCP SDK or event loop is involved.

    When ``discovery_url`` is configured, discovery is fetched from that
    address, while the discovery document's issuer is still required to equal
    the configured public issuer. The discovered public JWKS URI must share
    the issuer's origin; only then is its origin mapped to the internal
    discovery origin. The JWT issuer claim is never rewritten.
    """

    def __init__(
        self,
        issuer: str,
        *,
        discovery_url: Optional[str] = None,
        fetch_json: Optional[Callable[[str, float, int], Mapping[str, Any]]] = None,
        timeout_seconds: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
        cache_seconds: float = DEFAULT_CACHE_SECONDS,
        stale_grace_seconds: float = DEFAULT_STALE_GRACE_SECONDS,
        refresh_wait_seconds: float = DEFAULT_REFRESH_WAIT_SECONDS,
    ) -> None:
        self.issuer = issuer.rstrip("/")
        _validate_https_url(self.issuer, "issuer")

        self._discovery_override = discovery_url is not None
        if discovery_url is None:
            self.discovery_url = (
                self.issuer + "/.well-known/openid-configuration"
            )
        else:
            self.discovery_url = _validate_discovery_override_url(discovery_url)

            expected_path = (
                urlparse(self.issuer).path.rstrip("/")
                + "/.well-known/openid-configuration"
            )
            if urlparse(self.discovery_url).path != expected_path:
                raise AuthConfigurationError(
                    "discovery URL path does not match configured issuer path"
                )

        self.fetch_json = fetch_json or _default_json_fetcher
        self.timeout_seconds = float(timeout_seconds)
        self.cache_seconds = float(cache_seconds)
        self.stale_grace_seconds = float(stale_grace_seconds)
        self.refresh_wait_seconds = float(refresh_wait_seconds)

        if self.timeout_seconds <= 0:
            raise AuthConfigurationError("HTTP timeout must be positive")
        if self.cache_seconds < 0:
            raise AuthConfigurationError("cache duration must not be negative")
        if self.stale_grace_seconds < 0:
            raise AuthConfigurationError("stale grace duration must not be negative")
        if self.refresh_wait_seconds < 0:
            raise AuthConfigurationError("refresh wait duration must not be negative")

        self._lock = threading.RLock()
        self._refresh_cond = threading.Condition(self._lock)
        self._jwks_uri = None
        self._jwks = None
        self._expires_at = 0.0
        # A single refresh may run at a time, but the network operation must
        # never run while _lock is held.
        self._refresh_in_progress = False
        self._refresh_retry_at = 0.0
        self._refresh_backoff_seconds = 5.0

    def _fetch_document(self, url: str, max_bytes: int) -> Dict[str, Any]:
        try:
            document = self.fetch_json(
                url,
                self.timeout_seconds,
                max_bytes,
            )
        except AuthenticationError:
            raise
        except Exception as exc:
            raise JWKSFetchError("identity endpoint request failed") from exc

        if not isinstance(document, Mapping):
            raise AuthenticationError("identity endpoint returned a non-object")
        return dict(document)

    def _discover_jwks_uri(self) -> str:
        document = self._fetch_document(
            self.discovery_url,
            MAX_DISCOVERY_BYTES,
        )

        if document.get("issuer") != self.issuer:
            raise AuthenticationError("OIDC discovery issuer mismatch")

        public_jwks_uri = _validate_public_https_url(
            document.get("jwks_uri"),
            "JWKS",
        )

        issuer_parts = urlparse(self.issuer)
        jwks_parts = urlparse(public_jwks_uri)

        if (
            jwks_parts.scheme.lower() != issuer_parts.scheme.lower()
            or jwks_parts.netloc.lower() != issuer_parts.netloc.lower()
        ):
            raise AuthenticationError(
                "discovered JWKS origin does not match configured issuer"
            )

        if not self._discovery_override:
            return public_jwks_uri

        internal_parts = urlparse(self.discovery_url)

        # Preserve the Keycloak JWKS path and query, changing only the network
        # origin to the explicitly configured internal discovery origin.
        internal_jwks_uri = urlunparse(
            (
                internal_parts.scheme,
                internal_parts.netloc,
                jwks_parts.path,
                jwks_parts.params,
                jwks_parts.query,
                "",
            )
        )
        if urlparse(internal_jwks_uri).scheme == "https":
            _validate_public_https_url(internal_jwks_uri, "internal JWKS")
        return internal_jwks_uri

    def _download_jwks(self) -> Dict[str, Any]:
        if self._jwks_uri is None:
            self._jwks_uri = self._discover_jwks_uri()

        document = self._fetch_document(
            self._jwks_uri,
            MAX_JWKS_BYTES,
        )

        keys = document.get("keys")
        if not isinstance(keys, list):
            raise AuthenticationError("JWKS document has no keys array")

        # Validate the top-level structure now; select_jwk validates the
        # requested key and rejects ambiguous duplicate key IDs.
        return document

    def _can_serve_stale(self, now: float) -> bool:
        return (
            self._jwks is not None
            and self.cache_seconds > 0
            and self.stale_grace_seconds > 0
            and self._expires_at > 0.0
            and now < self._expires_at + self.stale_grace_seconds
        )

    def _wait_for_inflight_refresh(self, kid: str) -> Dict[str, Any]:
        """Wait boundedly for an in-flight refresh; fail closed on timeout or failure."""
        deadline = time.monotonic() + self.refresh_wait_seconds
        while self._refresh_in_progress:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise JWKSFetchError("JWKS refresh is already in progress")
            self._refresh_cond.wait(timeout=remaining)

        now = time.monotonic()
        if self._jwks is not None and now < self._expires_at:
            return select_jwk(self._jwks, kid)
        if now < self._refresh_retry_at:
            raise JWKSFetchError("JWKS refresh is in backoff")
        raise JWKSFetchError("JWKS refresh is already in progress")

    def get_jwk(self, kid: str) -> Dict[str, Any]:
        """Return a matching JWK without allowing attacker-controlled kid
        values to trigger refreshes against a fresh cache.

        Refresh coordination is protected by _lock; discovery/JWKS network
        I/O is deliberately performed after releasing it.
        """
        if not isinstance(kid, str) or not kid:
            raise AuthenticationError("JWT kid header is required", category="jwks_key_missing")

        with self._lock:
            now = time.monotonic()
            cache_is_fresh = self._jwks is not None and now < self._expires_at

            if cache_is_fresh:
                # A miss on a fresh cache is an invalid/unknown kid, not a
                # signal to perform attacker-triggered network I/O.
                return select_jwk(self._jwks, kid)

            if self._refresh_in_progress:
                if self._can_serve_stale(now):
                    try:
                        return select_jwk(self._jwks, kid)
                    except AuthenticationError:
                        # Unknown/rotated kid not in stale cache: wait briefly
                        # for the in-flight refresh to fetch the new key set.
                        pass
                return self._wait_for_inflight_refresh(kid)

            if now < self._refresh_retry_at:
                raise JWKSFetchError("JWKS refresh is in backoff")

            self._refresh_in_progress = True

        # Never hold _lock across discovery or JWKS network I/O.
        try:
            refreshed = self._download_jwks()
        except Exception:
            with self._lock:
                self._refresh_in_progress = False
                self._refresh_retry_at = (
                    time.monotonic() + self._refresh_backoff_seconds
                )
                self._refresh_cond.notify_all()
            raise
        except BaseException:
            with self._lock:
                self._refresh_in_progress = False
                self._refresh_cond.notify_all()
            raise

        with self._lock:
            self._jwks = refreshed
            self._expires_at = time.monotonic() + self.cache_seconds
            self._refresh_retry_at = 0.0
            self._refresh_in_progress = False
            self._refresh_cond.notify_all()
            return select_jwk(self._jwks, kid)


def _rsa_public_key_from_jwk(jwk: Mapping[str, Any]) -> Any:
    """Construct a cryptography RSA public key from an RSA JWK."""
    try:
        from cryptography.hazmat.primitives.asymmetric.rsa import (
            RSAPublicNumbers,
        )
    except ImportError as exc:
        raise AuthenticationError(
            "RS256 verification requires the cryptography package",
            category="dependency_unavailable",
        ) from exc

    try:
        modulus_bytes = _decode_base64url(jwk["n"])
        exponent_bytes = _decode_base64url(jwk["e"])
        modulus = int.from_bytes(modulus_bytes, "big")
        exponent = int.from_bytes(exponent_bytes, "big")

        if modulus.bit_length() < MIN_RSA_BITS:
            raise AuthenticationError("RSA signing key is too small")
        if exponent < 3 or exponent % 2 == 0:
            raise AuthenticationError("RSA public exponent is invalid")

        return RSAPublicNumbers(exponent, modulus).public_key()
    except AuthenticationError:
        raise
    except Exception as exc:
        raise AuthenticationError("RSA JWK is malformed") from exc


def verify_rs256_signature(
    signing_input: bytes,
    signature: bytes,
    jwk: Mapping[str, Any],
) -> None:
    """Verify RSASSA-PKCS1-v1_5 with SHA-256; fail closed on every error."""
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding
    except ImportError as exc:
        raise AuthenticationError(
            "RS256 verification requires the cryptography package",
            category="dependency_unavailable",
        ) from exc

    public_key = _rsa_public_key_from_jwk(jwk)
    try:
        public_key.verify(
            signature,
            signing_input,
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
    except InvalidSignature as exc:
        raise AuthenticationError("JWT signature verification failed", category="signature_invalid") from exc
    except Exception as exc:
        raise AuthenticationError("JWT signature verification failed", category="signature_invalid") from exc


class JWTVerifier:
    """Verify OIDC RS256 bearer tokens and return a trusted AuthContext."""

    def __init__(
        self,
        *,
        issuer: str,
        audience: str,
        realm_namespace: str,
        tenant_claim: str = "tenant_id",
        jwks_provider: Optional[JWKSProvider] = None,
        discovery_url: Optional[str] = None,
        fetch_json: Optional[
            Callable[[str, float, int], Mapping[str, Any]]
        ] = None,
        timeout_seconds: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
        cache_seconds: float = DEFAULT_CACHE_SECONDS,
        clock_skew_seconds: float = DEFAULT_CLOCK_SKEW_SECONDS,
    ) -> None:
        if not isinstance(issuer, str) or not issuer:
            raise AuthConfigurationError("issuer is required")
        if not isinstance(audience, str) or not audience:
            raise AuthConfigurationError("audience is required")
        if not isinstance(realm_namespace, str) or not _NAMESPACE_RE.fullmatch(
            realm_namespace
        ):
            raise AuthConfigurationError("valid realm_namespace is required")
        if not isinstance(tenant_claim, str) or not tenant_claim:
            raise AuthConfigurationError("tenant_claim is required")
        if jwks_provider is not None and discovery_url is not None:
            raise AuthConfigurationError(
                "provide jwks_provider or discovery_url, not both"
            )

        self.issuer = issuer.rstrip("/")
        _validate_https_url(self.issuer, "issuer")
        self.audience = audience
        self.realm_namespace = realm_namespace
        self.tenant_claim = tenant_claim
        self.clock_skew_seconds = float(clock_skew_seconds)

        if self.clock_skew_seconds < 0:
            raise AuthConfigurationError("clock skew must not be negative")

        self.jwks_provider = jwks_provider or JWKSProvider(
            self.issuer,
            discovery_url=discovery_url,
            fetch_json=fetch_json,
            timeout_seconds=timeout_seconds,
            cache_seconds=cache_seconds,
        )

        if self.jwks_provider.issuer != self.issuer:
            raise AuthConfigurationError(
                "JWKS provider issuer does not match verifier issuer"
            )

    def verify(self, token: str, now: Optional[float] = None) -> AuthContext:
        """Authenticate one compact JWT and return its principal and scopes."""
        try:
            header, claims, signature, signing_input = parse_jwt(token)
        except AuthenticationError as exc:
            raise AuthenticationError("malformed JWT", category="malformed_jwt") from exc

        # Algorithm confusion is rejected before any key lookup.
        if header.get("alg") != "RS256":
            raise AuthenticationError("only RS256 JWTs are accepted", category="malformed_jwt")
        if header.get("typ") not in (None, "JWT"):
            raise AuthenticationError("unexpected JWT typ header", category="malformed_jwt")
        if "crit" in header:
            raise AuthenticationError("critical JWT headers are unsupported", category="malformed_jwt")

        kid = header.get("kid")
        if not isinstance(kid, str) or not kid:
            raise AuthenticationError("JWT kid header is required", category="jwks_key_missing")

        validate_registered_claims(
            claims,
            issuer=self.issuer,
            audience=self.audience,
            now=now,
            clock_skew_seconds=self.clock_skew_seconds,
        )

        jwk = self.jwks_provider.get_jwk(kid)
        verify_rs256_signature(signing_input, signature, jwk)

        return principal_from_claims(
            claims,
            expected_issuer=self.issuer,
            expected_audience=self.audience,
            realm_namespace=self.realm_namespace,
            tenant_claim=self.tenant_claim,
        )
