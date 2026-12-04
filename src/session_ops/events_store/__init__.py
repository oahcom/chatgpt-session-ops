"""Modular MCP events store implementation."""

from __future__ import annotations

from . import transport_types as _transport_types
from . import schema_init as _schema_init
from . import subscriptions_outbox as _subscriptions_outbox
from . import github_bindings as _github_bindings
from . import delivery_reconcile as _delivery_reconcile
from . import delivery_wakeup as _delivery_wakeup

from .transport_types import *
from .schema_init import _EventsSchemaInitMixin
from .subscriptions_outbox import _EventsSubscriptionsOutboxMixin
from .github_bindings import _EventsGitHubBindingsMixin
from .delivery_reconcile import _EventsDeliveryReconcileMixin
from .delivery_wakeup import _EventsDeliveryWakeupMixin


class MCPEventsStore(
    _EventsSchemaInitMixin,
    _EventsSubscriptionsOutboxMixin,
    _EventsGitHubBindingsMixin,
    _EventsDeliveryReconcileMixin,
    _EventsDeliveryWakeupMixin,
):
    """Combined implementation of the modular MCP events store."""
    pass



def _reexport(_target, _modules, _skip):
    for _mod in _modules:
        for _name, _value in list(vars(_mod).items()):
            if _name.startswith('__') or _name in _skip:
                continue
            _target[_name] = _value

_reexport(globals(), (
    _transport_types,
    _schema_init,
    _subscriptions_outbox,
    _github_bindings,
    _delivery_reconcile,
    _delivery_wakeup,
), {'_delivery_reconcile', '_delivery_wakeup', '_github_bindings', '_schema_init', '_subscriptions_outbox', '_transport_types'})
del _reexport

__all__ = [
    _name for _name in globals()
    if not _name.startswith("__")
]
