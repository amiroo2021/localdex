"""Backward-compatible alias for the spot capability."""
import sys as _sys
from plugins.tradespot import wizard as _implementation

_sys.modules[__name__] = _implementation
