"""Download rate limiting (bytes per second).

A "virtual clock" limiter: every chunk reserves ``size / rate`` seconds after
the previous reservation and waits until its slot. Shared by several
downloads (the total limit) it hands out bandwidth in arrival order. The
rate is read on every call, so changes in the settings apply at once;
0 means unlimited.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable

# No burst credit: with two limiters in a chain (per file + total), time spent
# waiting in one looks like idle time to the other, so any credit for idle time
# would be granted again on every chunk and the limit would be exceeded.
BURST_SECONDS = 0.0


class RateLimiter:
    def __init__(self, rate: Callable[[], float], *, burst: float = BURST_SECONDS,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
        self._rate = rate
        self._burst = burst
        self._clock = clock
        self._sleep = sleep
        self._next = 0.0

    @property
    def rate(self) -> float:
        try:
            return max(0.0, float(self._rate() or 0))
        except (TypeError, ValueError):
            return 0.0

    async def consume(self, nbytes: int) -> float:
        """Account for ``nbytes`` just received; sleeps if ahead of the
        rate. Returns the time slept."""
        rate = self.rate
        if rate <= 0 or nbytes <= 0:
            self._next = 0.0
            return 0.0
        now = self._clock()
        start = max(self._next, now - self._burst)
        self._next = start + nbytes / rate
        wait = self._next - now
        if wait > 0:
            await self._sleep(wait)
            return wait
        return 0.0


def chain(*limiters: RateLimiter) -> Callable[[int], Awaitable[None]]:
    """One throttle function applying several limiters (per-file + total)."""
    async def throttle(nbytes: int) -> None:
        for limiter in limiters:
            await limiter.consume(nbytes)
    return throttle
