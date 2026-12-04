"""Authentication boundary for the optional Session Ops MCP service.

This module has no MCP SDK dependency. It validates RS256 JWTs, maps trusted
claims to the authority Principal type, and enforces per-tool OAuth scopes.

Only the cryptographic RSA operation requires the optional ``cryptography``
package. Network access is synchronous and injectable for deterministic tests.
"""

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

from src.session_ops import mcp_auth_claims as _claims
from src.session_ops import mcp_auth_fetch as _fetch
from src.session_ops import mcp_auth_jwks as _jwks


def _reexport(_target, _modules, _skip):
    for _mod in _modules:
        for _name, _value in list(vars(_mod).items()):
            if _name.startswith('__') or _name in _skip:
                continue
            _target[_name] = _value

_reexport(globals(), (_claims, _fetch, _jwks,), {'_claims', '_fetch', '_jwks'})
del _reexport


__all__ = [
    _name for _name in globals()
    if not _name.startswith("__")
    and _name not in {"_claims", "_fetch", "_jwks"}
]
