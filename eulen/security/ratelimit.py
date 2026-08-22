"""Redis-backed rate limiting (§6.4).

**Never conflated with credit metering (§18), and the distinction is the whole point.**
Credit metering is an *entitlement* mechanism: it has user-visible, honest exhaustion
copy naming the binding window and the exact reset instant (§18.8). Rate limiting is an
*infrastructure* control: it returns a bare `429` with no copy, because there is nothing
honest to say to a student who cannot have reached it. Anything that blurs the two turns
an infrastructure hiccup into what looks like a billing wall.

**Redis-backed so limits hold across processes.** §30.1 scales the `api` role
horizontally, and a per-process limiter under N replicas is an N-times-larger limit that
changes every time the platform scales — which is not a limit.

**Fixed windows, not a sliding log.** A fixed counter is one `INCR` and one `PEXPIRE`;
a sliding log is a sorted set holding one member per request, trimmed on every call. The
cost difference is real and the accuracy difference is not, for a limit sized to stop
scripted enumeration rather than to shape traffic: the worst case a fixed window admits
is twice the limit across a window boundary, which is still two orders of magnitude
below what systematic interrogation needs (§21.2).

**Atomicity comes from a Lua script**, the same mechanism §4.4 requires of the credit
buckets and for the same reason: `INCR` then `PEXPIRE` as two round trips leaves a
window where a process that dies between them creates a counter with no expiry, and a
key that never expires is a student locked out until someone notices.

**Keyspace.** Counters sit under §4.4's application-cache role, in a `ratelimit`
segment. §4.4 gives Redis five roles and a sixth would be an architecture change rather
than a convenience; a limiter counter is a short-lived, TTL-bearing, non-authoritative
value, which is exactly the application-cache role's contract, so it belongs inside that
role rather than beside it. Losing it to a Redis flush resets a window — a fail-open on
an infrastructure control, which is the correct direction for one (§4.4: Redis is never
the system of record).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import timedelta
from typing import Final

from redis.commands.core import AsyncScript

from eulen.data.redis import KeyRole, RedisConnection, namespaced_key

logger = logging.getLogger(__name__)

SEGMENT: Final = "ratelimit"
"""Key segment separating limiter counters from every other cached value."""

_INCREMENT_AND_EXPIRE: Final = """
local current = redis.call('INCR', KEYS[1])
if current == 1 then
  redis.call('PEXPIRE', KEYS[1], ARGV[1])
end
return current
"""
"""Increment a window counter, setting its expiry on the first request of the window.

The expiry is set only when the counter is created, so a burst does not keep extending
its own window — a sliding expiry would let sustained traffic hold one window open
indefinitely and never reset the count.
"""


@dataclass(frozen=True, slots=True)
class RateLimitDecision:
    """The outcome of one limit check."""

    allowed: bool
    """Whether the request may proceed."""

    count: int
    """Requests made in the current window, including this one."""

    limit: int
    """The ceiling the count was compared against."""


class RateLimiter:
    """A fixed-window limiter over the process's shared Redis connection."""

    def __init__(self, connection: RedisConnection) -> None:
        self._connection = connection
        self._script: AsyncScript | None = None

    def _increment(self) -> AsyncScript:
        """The registered Lua script, loaded once per process.

        Registered lazily rather than in `__init__`, because `RedisConnection` may be
        unconfigured — in `local` and `test` a fresh checkout has no `REDIS_URL` — and
        constructing a limiter must not be the thing that fails.
        """
        if self._script is None:
            self._script = self._connection.client.register_script(_INCREMENT_AND_EXPIRE)
        return self._script

    async def check(self, *parts: str, limit: int, window: timedelta) -> RateLimitDecision:
        """Count one request against `parts`' window and say whether it is allowed.

        The request is counted whether or not it is allowed. Counting only the allowed
        ones would let a client that is already over the limit reset its own window by
        continuing to hammer, since the counter would stop advancing while the key's TTL
        ran down.
        """
        key = namespaced_key(KeyRole.CACHE, SEGMENT, *parts)
        milliseconds = int(window.total_seconds() * 1000)
        count = int(await self._increment()(keys=[key], args=[milliseconds]))
        allowed = count <= limit
        if not allowed:
            logger.warning(
                "Rate limit exceeded",
                extra={"rate_limit_scope": SEGMENT, "rate_limit_count": count},
            )
        return RateLimitDecision(allowed=allowed, count=count, limit=limit)
