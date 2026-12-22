"""Bounded in-memory rate limiting for Sentinel 2.0 (Mission 28.1.3.2).

Protects ``POST /auth/login`` with fixed-window counters keyed by client IP
and by normalised account identifier. The store is deliberately small and
process-local:

* each key maps to ``(window_start, count)`` — O(1) memory per key;
* expired windows are evicted lazily on access and periodically on insert;
* ``max_keys`` bounds total memory — when the map is full of *live* keys, new
  keys are rejected (fail closed) rather than growing without limit;
* a threading lock makes the limiter safe for sync callers and tests.

**Deployment note:** these limits are per-process. A multi-worker or
multi-instance production deployment needs a shared rate limiter (for
example a Redis-backed store or an edge/WAF rule) for consistent enforcement;
this module intentionally adds no such dependency.
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from typing import Dict, Optional, Tuple


class RateLimiter:
    """Fixed-window in-memory rate limiter with bounded key cardinality."""

    def __init__(
        self,
        *,
        max_attempts: int = 5,
        window_seconds: float = 60.0,
        max_keys: int = 10_000,
    ) -> None:
        if max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        if window_seconds <= 0:
            raise ValueError("window_seconds must be > 0")
        if max_keys < 1:
            raise ValueError("max_keys must be >= 1")
        self._max_attempts = max_attempts
        self._window = float(window_seconds)
        self._max_keys = max_keys
        # key -> (window_start_epoch, attempts_in_window)
        self._buckets: "OrderedDict[str, Tuple[float, int]]" = OrderedDict()
        self._lock = threading.Lock()

    def _purge_expired(self, now: float) -> None:
        """Drop buckets whose window has fully elapsed. Caller holds the lock."""
        expired = [
            key
            for key, (start, _) in self._buckets.items()
            if now - start >= self._window
        ]
        for key in expired:
            del self._buckets[key]

    def allow(self, key: str, *, now: Optional[float] = None) -> bool:
        """Record one attempt for *key*; return True while under the limit.

        Returns False once ``max_attempts`` attempts occur inside the current
        window. The attempt that exceeds the limit is still counted, so a
        client cannot probe the boundary for free.
        """
        current = time.monotonic() if now is None else now
        with self._lock:
            # Bound cleanup cost: full purge only every window, otherwise a
            # cheap single-pass sweep is enough to keep memory bounded.
            if len(self._buckets) >= self._max_keys or len(self._buckets) % 64 == 0:
                self._purge_expired(current)

            bucket = self._buckets.get(key)
            if bucket is None:
                if len(self._buckets) >= self._max_keys:
                    # Map full of live keys: fail closed for new identities
                    # rather than grow memory without bound.
                    return False
                self._buckets[key] = (current, 1)
                self._buckets.move_to_end(key)
                return True

            start, count = bucket
            if current - start >= self._window:
                self._buckets[key] = (current, 1)
                self._buckets.move_to_end(key)
                return True

            self._buckets[key] = (start, count + 1)
            self._buckets.move_to_end(key)
            return count < self._max_attempts

    def reset(self) -> None:
        """Clear all buckets (test hook)."""
        with self._lock:
            self._buckets.clear()

    @property
    def tracked_keys(self) -> int:
        """Number of live buckets — used by tests to prove bounded memory."""
        with self._lock:
            return len(self._buckets)


class LoginRateLimiter:
    """Composite IP + account rate limiter for ``POST /auth/login``.

    An attempt is permitted only when BOTH the client-IP bucket and the
    normalised-account bucket allow it, so neither dimension alone can be
    used to bypass the other.
    """

    def __init__(
        self,
        *,
        max_attempts_per_minute: int = 5,
        window_seconds: float = 60.0,
        max_keys: int = 10_000,
    ) -> None:
        self._ip = RateLimiter(
            max_attempts=max_attempts_per_minute,
            window_seconds=window_seconds,
            max_keys=max_keys,
        )
        self._account = RateLimiter(
            max_attempts=max_attempts_per_minute,
            window_seconds=window_seconds,
            max_keys=max_keys,
        )

    def allow(self, client_ip: str, account: str) -> bool:
        """Return True when this login attempt is within both limits."""
        ip_ok = self._ip.allow(f"ip:{client_ip}")
        acct_ok = self._account.allow(f"acct:{account}")
        return ip_ok and acct_ok

    @property
    def tracked_keys(self) -> int:
        return self._ip.tracked_keys + self._account.tracked_keys


__all__ = ["LoginRateLimiter", "RateLimiter"]
