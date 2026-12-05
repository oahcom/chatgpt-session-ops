"""Compatibility facade for the modular authority implementation.

Python 3.11+, standard library only.
"""

from __future__ import annotations

import time

from .authority_pkg import *
from .authority_pkg import __all__ as _authority_exports

__all__ = list(_authority_exports)
