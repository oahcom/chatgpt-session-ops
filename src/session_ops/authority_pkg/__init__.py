"""Modular implementation of the authority boundary."""

from __future__ import annotations

from .schema_constants import *
from .models_authz import *
from .store_init_core import StoreInitCoreMixin
from .research_gate_ops import ResearchGateOpsMixin
from .assignments_ops import AssignmentsOpsMixin
from .work_items_ops import WorkItemsOpsMixin
from .specs_acceptance_ops import SpecsAcceptanceOpsMixin
from .grants_landing_ops import GrantsLandingOpsMixin
from .session_links_ops import SessionLinksOpsMixin


class SecureWorkItemStore(
    StoreInitCoreMixin,
    ResearchGateOpsMixin,
    AssignmentsOpsMixin,
    WorkItemsOpsMixin,
    SpecsAcceptanceOpsMixin,
    GrantsLandingOpsMixin,
    SessionLinksOpsMixin,
):
    """WorkItemStore plus transactional ownership, grants, links and audit."""



__all__ = [
    name for name in globals()
    if not name.startswith("__")
]
