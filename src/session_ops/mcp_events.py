"""Compatibility facade for the modular MCP events store."""

from __future__ import annotations

import urllib
import urllib.request

from src.session_ops.mcp_auth import (
    _PinnedHTTPSHandler,
    _resolve_validated_address,
)

from src.session_ops import events_store as _events_store
from src.session_ops.events_store import transport_types as _transport_types

from src.session_ops.events_store.transport_types import (
    MAX_DELIVERY_ATTEMPTS,
    CallbackEndpointError,
    build_event_request_models,
)

MCPEventsStore = _events_store.MCPEventsStore


def _reexport(_target, _modules, _skip):
    for _mod in _modules:
        for _name, _value in list(vars(_mod).items()):
            if _name.startswith('__') or _name in _skip:
                continue
            _target[_name] = _value

_reexport(globals(), (_events_store, _transport_types), {'_events_store', '_transport_types'})
del _reexport

__all__ = [
    _name for _name in globals()
    if not _name.startswith("__")
    and _name not in {"_events_store", "_transport_types"}
]
