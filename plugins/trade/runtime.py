"""Process-local coordination shared by trading frontends.

No exchange-specific behavior, credentials, network transport,
or trading mathematics belongs in this module.
"""

from contextlib import contextmanager
from functools import wraps
from threading import RLock


class TradingRuntime:
    """Serialize desk access and track admitted operations."""

    def __init__(self):
        self._execution_lock = RLock()
        self._state_lock = RLock()
        self._active_operations = 0

    @property
    def active_operations(self):
        """Count running and waiting coordinated operations."""
        with self._state_lock:
            return self._active_operations

    @property
    def busy(self):
        return self.active_operations > 0

    @contextmanager
    def operation(self):
        """Hold shared execution ownership until work completes.

        Reentrancy permits desk methods to call other coordinated
        methods without deadlocking the calling thread.
        """
        with self._state_lock:
            self._active_operations += 1

        try:
            with self._execution_lock:
                yield
        finally:
            with self._state_lock:
                self._active_operations -= 1


_RUNTIME = TradingRuntime()


def get_runtime():
    """Return the process-wide coordination owner."""
    return _RUNTIME


def coordinated(function):
    """Run an existing synchronous function under shared ownership."""

    @wraps(function)
    def wrapped(*args, **kwargs):
        with get_runtime().operation():
            return function(*args, **kwargs)

    return wrapped


def get_futures_desk():
    """Reuse the existing TradeDesk singleton."""
    from .tradedesk import get_tradedesk

    return get_tradedesk()


def get_spot_desk():
    """Reuse the existing SpotDesk singleton."""
    from .spotdesk import get_spotdesk

    return get_spotdesk()
