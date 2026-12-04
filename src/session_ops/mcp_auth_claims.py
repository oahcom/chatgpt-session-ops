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

from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

from src.session_ops.authority import InvalidPrincipal, Principal
from src.session_ops.scopes import (
    CHATGPT_SESSION_READ_SCOPE,
    CHATGPT_SESSION_WRITE_SCOPE,
    EVENTS_READ_SCOPE,
    EVENTS_WRITE_SCOPE,
)

MAX_TOKEN_BYTES = 16384
DEFAULT_CLOCK_SKEW_SECONDS = 30.0
_SCOPE_TOKEN_RE = re.compile(r"^[\x21-\x7e]{1,128}$")
_NAMESPACE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,47}$")

class AuthenticationError(Exception):
    """The bearer token could not be authenticated.

    ``category`` is suitable for internal classification and diagnostics.
    Do not expose detailed messages to an unauthenticated caller.
    """

    def __init__(self, message: str, category: str = "invalid_token") -> None:
        super().__init__(message)
        self.category = category
        self.code = "UNAUTHENTICATED"


class ScopeError(Exception):
    """The authenticated principal lacks one or more required scopes."""

    def __init__(self, required: Sequence[str]) -> None:
        self.required = tuple(required)
        super().__init__("required OAuth scope is missing")
        self.code = "PERMISSION_DENIED"


class AuthConfigurationError(ValueError):
    """The verifier configuration is invalid."""


class JWKSFetchError(AuthenticationError):
    """The issuer discovery or JWKS endpoint could not be reached."""

    def __init__(self, message: str) -> None:
        super().__init__(message, category="dependency_unavailable")


class AuthContext:
    """Verified identity and OAuth scopes for one bearer token."""

    __slots__ = ("principal", "scopes", "issuer", "subject", "realm_namespace")

    def __init__(
        self,
        principal: Principal,
        scopes: Sequence[str],
        issuer: str,
        subject: str,
        realm_namespace: str,
    ) -> None:
        self.principal = principal
        self.scopes = frozenset(scopes)
        self.issuer = issuer
        self.subject = subject
        self.realm_namespace = realm_namespace

    def require(self, *required_scopes: str) -> None:
        require_scopes(self, required_scopes)


# The scope contract is intentionally explicit. Each tool receives only the
# minimum read/write capabilities it needs. Grant/revoke require both write
# authority and the dedicated access-management capability.
TOOL_REQUIRED_SCOPES = {
    "work_item.create": ("session_ops.work_item.write",),
    "work_item.spec.create": ("session_ops.work_item.write",),
    "work_item.spec.get": ("session_ops.work_item.read",),
    "work_item.accept": ("session_ops.work_item.write",),
    "work_item.submit": (
        "session_ops.work_item.write",
        CHATGPT_SESSION_WRITE_SCOPE,
    ),
    "work_item.get": ("session_ops.work_item.read",),
    "work_item.list": ("session_ops.work_item.read",),
    "work_item.activity.list": (),
    "work_item.update": ("session_ops.work_item.write",),
    "work_item.pr.bind": ("session_ops.work_item.write",),
    "work_item.finish": ("session_ops.work_item.write",),
    "work_item.grant": (
        "session_ops.work_item.write",
        "session_ops.access.manage",
    ),
    "work_item.revoke": (
        "session_ops.work_item.write",
        "session_ops.access.manage",
    ),
    "session.link": (
        "session_ops.session.write",
        "session_ops.work_item.write",
    ),
    "session.unlink": (
        "session_ops.session.write",
        "session_ops.work_item.write",
    ),
    "session.list": (
        "session_ops.session.read",
        "session_ops.work_item.read",
    ),
    "session.context": (
        "session_ops.context.read",
        "session_ops.session.read",
        "session_ops.work_item.read",
    ),
    "chatgpt.session.send": (CHATGPT_SESSION_WRITE_SCOPE,),
    "chatgpt.session.read": (CHATGPT_SESSION_READ_SCOPE,),
    "session.deliverability": (
        "session_ops.session.read",
        "session_ops.work_item.read",
    ),
    "session.rotation.get": (
        "session_ops.session.read",
        "session_ops.work_item.read",
    ),
    "chatgpt.session.create": (CHATGPT_SESSION_WRITE_SCOPE,),
    "chatgpt.session.list": (CHATGPT_SESSION_READ_SCOPE,),
    "chatgpt.job.get": (CHATGPT_SESSION_READ_SCOPE,),
    "chatgpt.job.wait": (CHATGPT_SESSION_READ_SCOPE,),
    "chatgpt.events.list": (EVENTS_READ_SCOPE,),
    "chatgpt.events.ack": (EVENTS_WRITE_SCOPE,),
}


def required_scopes_for_tool(tool_name: str) -> Tuple[str, ...]:
    """Return the minimum scope tuple for a known MCP tool."""
    try:
        return TOOL_REQUIRED_SCOPES[tool_name]
    except KeyError as exc:
        raise ValueError("unknown MCP tool: %s" % tool_name) from exc


def require_scopes(
    auth: AuthContext,
    required_scopes: Sequence[str],
) -> None:
    """Raise ScopeError unless every required scope is present."""
    if not isinstance(auth, AuthContext):
        raise AuthenticationError("verified authentication context required")

    required = tuple(required_scopes)
    if not required:
        return

    missing = [scope for scope in required if scope not in auth.scopes]
    if missing:
        raise ScopeError(required)


def require_tool_scope(auth: AuthContext, tool_name: str) -> None:
    """Enforce the minimum scope set declared for a tool."""
    require_scopes(auth, required_scopes_for_tool(tool_name))


def _reject_duplicate_json_keys(pairs: list) -> Dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object key")
        result[key] = value
    return result


def _parse_json_object(raw: bytes, description: str) -> Dict[str, Any]:
    try:
        value = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_reject_duplicate_json_keys,
        )
    except (UnicodeError, ValueError, TypeError) as exc:
        raise AuthenticationError(
            "%s is not valid JSON" % description
        ) from exc

    if not isinstance(value, dict):
        raise AuthenticationError(
            "%s must be a JSON object" % description
        )
    return value


def _decode_base64url(value: str) -> bytes:
    """Decode a strict, unpadded or correctly padded Base64URL segment."""
    if not isinstance(value, str) or not value:
        raise AuthenticationError("JWT segment is empty")

    if not re.fullmatch(r"[A-Za-z0-9_-]+={0,2}", value):
        raise AuthenticationError("JWT segment is not valid Base64URL")

    unpadded = value.rstrip("=")
    if len(unpadded) % 4 == 1:
        raise AuthenticationError("JWT segment has invalid Base64URL length")

    padded = unpadded + ("=" * ((4 - len(unpadded) % 4) % 4))
    try:
        decoded = base64.b64decode(
            padded.encode("ascii"),
            altchars=b"-_",
            validate=True,
        )
    except (ValueError, UnicodeError) as exc:
        raise AuthenticationError("JWT segment is not valid Base64URL") from exc

    # Reject non-canonical encodings and unexpected padding.
    canonical = base64.urlsafe_b64encode(decoded).decode("ascii").rstrip("=")
    if canonical != unpadded:
        raise AuthenticationError("JWT segment is not canonically encoded")
    return decoded


def parse_jwt(token: str) -> Tuple[Dict[str, Any], Dict[str, Any], bytes, bytes]:
    """Parse compact JWT syntax without trusting or verifying its contents.

    Returns (header, claims, signature, signing_input). This function is pure
    and does not require cryptography or the MCP SDK.
    """
    if not isinstance(token, str):
        raise AuthenticationError("bearer token must be text")

    try:
        encoded = token.encode("ascii")
    except UnicodeError as exc:
        raise AuthenticationError("bearer token must be ASCII") from exc

    if not encoded or len(encoded) > MAX_TOKEN_BYTES:
        raise AuthenticationError("bearer token is empty or too large")

    parts = token.split(".")
    if len(parts) != 3:
        raise AuthenticationError("JWT must contain three segments")

    header_raw = _decode_base64url(parts[0])
    claims_raw = _decode_base64url(parts[1])
    signature = _decode_base64url(parts[2])

    header = _parse_json_object(header_raw, "JWT header")
    claims = _parse_json_object(claims_raw, "JWT claims")
    signing_input = (parts[0] + "." + parts[1]).encode("ascii")

    return header, claims, signature, signing_input


def select_jwk(
    jwks_document: Mapping[str, Any],
    kid: str,
) -> Dict[str, Any]:
    """Select exactly one usable RS256 signing JWK by key ID.

    This pure function never fetches or refreshes keys. Duplicate matching
    ``kid`` values are rejected rather than selected ambiguously.
    """
    if not isinstance(jwks_document, Mapping):
        raise AuthenticationError("JWKS document must be an object")

    keys = jwks_document.get("keys")
    if not isinstance(keys, list):
        raise AuthenticationError("JWKS document has no keys array")

    matches = []
    for key in keys:
        if not isinstance(key, dict):
            continue
        if key.get("kid") != kid:
            continue
        if key.get("kty") != "RSA":
            continue
        if key.get("use", "sig") != "sig":
            continue
        if key.get("alg", "RS256") != "RS256":
            continue
        if not isinstance(key.get("n"), str):
            continue
        if not isinstance(key.get("e"), str):
            continue
        matches.append(key)

    if len(matches) != 1:
        if not matches:
            raise AuthenticationError("no matching RS256 signing key", category="jwks_key_missing")
        raise AuthenticationError("JWKS contains duplicate matching key IDs")

    return dict(matches[0])


def scopes_from_claims(claims: Mapping[str, Any]) -> frozenset:
    """Parse the OAuth ``scope`` claim as a space-delimited scope string."""
    value = claims.get("scope")

    if not isinstance(value, str):
        raise AuthenticationError("scope claim must be a string")

    if not value or value != value.strip():
        raise AuthenticationError("scope claim is empty or malformed")

    scopes = value.split(" ")
    if any(not scope or not _SCOPE_TOKEN_RE.fullmatch(scope) for scope in scopes):
        raise AuthenticationError("scope claim contains an invalid scope")

    if len(scopes) != len(set(scopes)):
        raise AuthenticationError("scope claim contains duplicate scopes")

    return frozenset(scopes)


def _audience_matches(claim: Any, expected_audience: str) -> bool:
    if isinstance(claim, str):
        return claim == expected_audience

    if isinstance(claim, list):
        return (
            bool(claim)
            and all(isinstance(item, str) and item for item in claim)
            and expected_audience in claim
        )

    return False


def _numeric_date(
    claims: Mapping[str, Any],
    name: str,
    required: bool,
) -> Optional[float]:
    value = claims.get(name)
    if value is None:
        if required:
            raise AuthenticationError("%s claim is required" % name)
        return None

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise AuthenticationError("%s claim must be a NumericDate" % name)

    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise AuthenticationError("%s claim is invalid" % name) from exc

    if result != result or result in (float("inf"), float("-inf")):
        raise AuthenticationError("%s claim is not finite" % name)

    return result


def validate_registered_claims(
    claims: Mapping[str, Any],
    *,
    issuer: str,
    audience: str,
    now: Optional[float] = None,
    clock_skew_seconds: float = DEFAULT_CLOCK_SKEW_SECONDS,
) -> None:
    """Validate issuer, audience, and JWT NumericDate claims."""
    if claims.get("iss") != issuer:
        raise AuthenticationError("issuer mismatch", category="issuer_mismatch")

    if not _audience_matches(claims.get("aud"), audience):
        raise AuthenticationError("audience mismatch", category="audience_mismatch")

    current_time = time.time() if now is None else float(now)
    skew = float(clock_skew_seconds)
    if skew < 0:
        raise ValueError("clock skew must not be negative")

    expiration = _numeric_date(claims, "exp", required=True)
    not_before = _numeric_date(claims, "nbf", required=False)
    issued_at = _numeric_date(claims, "iat", required=False)

    if current_time >= expiration + skew:
        raise AuthenticationError("token has expired", category="token_expired")

    if not_before is not None and current_time + skew < not_before:
        raise AuthenticationError("token is not active yet", category="token_not_active")

    if issued_at is not None and issued_at > current_time + skew:
        raise AuthenticationError("token was issued in the future", category="token_not_active")


def principal_from_claims(
    claims: Mapping[str, Any],
    *,
    expected_issuer: str,
    expected_audience: str,
    realm_namespace: str,
    tenant_claim: str = "tenant_id",
) -> AuthContext:
    """Map already-verified claims to an authority Principal.

    The tenant comes only from the configured trusted claim. The subject is
    namespaced by the configured Keycloak realm namespace to prevent equal
    ``sub`` values from different realms colliding in the authority database.
    """
    if claims.get("iss") != expected_issuer:
        raise AuthenticationError("issuer mismatch", category="issuer_mismatch")

    if not _audience_matches(claims.get("aud"), expected_audience):
        raise AuthenticationError("audience mismatch", category="audience_mismatch")

    if not isinstance(realm_namespace, str):
        raise AuthenticationError("realm namespace is not configured")
    if not _NAMESPACE_RE.fullmatch(realm_namespace):
        raise AuthenticationError("realm namespace is malformed")

    if not isinstance(tenant_claim, str) or not tenant_claim:
        raise AuthenticationError("tenant claim name is not configured")

    subject = claims.get("sub")
    tenant_id = claims.get(tenant_claim)

    if not isinstance(subject, str) or not subject:
        raise AuthenticationError("sub claim is required")
    if not isinstance(tenant_id, str) or not tenant_id:
        raise AuthenticationError("trusted tenant claim is required")

    # Principal.principal_id is limited to 128 safe ASCII characters by the
    # authority layer. Reject overflow; never truncate or normalize identity.
    namespaced_subject = realm_namespace + ":" + subject
    if len(namespaced_subject) > 128:
        raise AuthenticationError("namespaced subject exceeds principal limit")

    try:
        principal = Principal(
            tenant_id=tenant_id,
            principal_id=namespaced_subject,
        )
    except (InvalidPrincipal, TypeError, ValueError) as exc:
        raise AuthenticationError("principal claims are malformed") from exc

    return AuthContext(
        principal=principal,
        scopes=scopes_from_claims(claims),
        issuer=expected_issuer,
        subject=subject,
        realm_namespace=realm_namespace,
    )
