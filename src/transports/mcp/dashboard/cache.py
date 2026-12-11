"""A small in-process async TTL cache with single-flight.

Concurrent callers of the same key share ONE computation; a failed computation
is not cached (every waiter of that flight sees the error, the next call
retries). No Redis: this is per process, per app, on purpose.
"""
from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar, cast

T = TypeVar("T")


class TTLCache:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._values: dict[str, tuple[float, Any]] = {}  # key -> (expires_at, value)
        self._flights: dict[str, asyncio.Future[Any]] = {}
        self._dirty: set[str] = set()  # in-flight keys invalidated mid-computation

    async def get_or_compute(
        self, key: str, ttl: float, compute: Callable[[], Awaitable[T]]
    ) -> T:
        hit = self._values.get(key)
        if hit is not None and hit[0] > self._clock():
            return cast(T, hit[1])

        flight = self._flights.get(key)
        if flight is not None:
            return await asyncio.shield(flight)

        flight = asyncio.get_running_loop().create_future()
        self._flights[key] = flight
        try:
            value = await compute()
        except BaseException as exc:
            if not isinstance(exc, asyncio.CancelledError):
                flight.set_exception(exc)
                flight.exception()  # mark retrieved: no "never retrieved" noise if nobody waits
            else:
                flight.cancel()
            raise
        else:
            if key not in self._dirty:
                self._values[key] = (self._clock() + ttl, value)
            flight.set_result(value)
            return value
        finally:
            self._flights.pop(key, None)
            self._dirty.discard(key)

    def invalidate(self, prefix: str = "") -> None:
        """Drop every cached value whose key starts with `prefix` ("" = all).
        A computation already in flight still finishes for its waiters, but a
        value computed from before the invalidation is dropped, not stored."""
        for key in [k for k in self._values if k.startswith(prefix)]:
            del self._values[key]
        self._dirty.update(k for k in self._flights if k.startswith(prefix))
