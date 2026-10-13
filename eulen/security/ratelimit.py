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
  return {current, tonumber(ARGV[1])}
end
return {current, redis.call('PTTL', KEYS[1])}
"""
"""Increment a window counter, and report how long the window has left.

The expiry is set only when the counter is created, so a burst does not keep extending
its own window — a sliding expiry would let sustained traffic hold one window open
indefinitely and never reset the count.

**The remaining TTL comes back with the count** because a refusal has to say when to come
back: `Retry-After` is the standard way a `429` says that, and reading the TTL afterwards in a
second round trip would race the window it is describing.
"""

_TAKE_TOKEN: Final = """
local capacity = tonumber(ARGV[1])
local refill = tonumber(ARGV[2])
local ttl = tonumber(ARGV[3])
local clock = redis.call('TIME')
local now = tonumber(clock[1]) * 1000 + math.floor(tonumber(clock[2]) / 1000)
local state = redis.call('HMGET', KEYS[1], 'tokens', 'at')
local tokens = tonumber(state[1])
local at = tonumber(state[2])
if tokens == nil then
  tokens = capacity
  at = now
else
  local elapsed = now - at
  if elapsed < 0 then elapsed = 0 end
  tokens = math.min(capacity, tokens + elapsed * refill)
  at = now
end
local allowed = 0
if tokens >= 1 then
  tokens = tokens - 1
  allowed = 1
end
redis.call('HSET', KEYS[1], 'tokens', string.format('%.9f', tokens), 'at', tostring(at))
redis.call('PEXPIRE', KEYS[1], ttl)
return allowed
"""
"""Take one token from a bucket, refilling it first, in one atomic round trip.

**`redis.call('TIME')` rather than a caller-supplied clock.** §30.1 runs several replicas
of the `api` role, and a bucket refilled from each replica's own clock would enforce a
different rate on whichever replica happened to have drifted — the same reason the window
limiter lets Redis expire its own keys rather than sending a deadline. The server's clock
is the only one all the replicas agree on.

The state is two fields — the token count and when it was last refilled — so an empty
bucket is not "denied until a window resets" but "denied until enough time has accrued",
which is what makes the configured number a rate rather than a per-window allowance.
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

    retry_after_seconds: float = 0.0
    """How long until this window resets — what a refusal's `Retry-After` states.

    A `429` that does not say when to come back leaves a client guessing, and the guess a
    client makes is a tight retry loop (§6.4). The window is fixed, so this is exact rather
    than an estimate: it is the counter's own remaining life.
    """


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

    async def check(
        self, *parts: str, limit: int, window: timedelta, label: str | None = None
    ) -> RateLimitDecision:
        """Count one request against `parts`' window and say whether it is allowed.

        The request is counted whether or not it is allowed. Counting only the allowed
        ones would let a client that is already over the limit reset its own window by
        continuing to hammer, since the counter would stop advancing while the key's TTL
        ran down.

        `label` names the limit in the log line and nowhere else — a fixed-window limiter has no
        counter to increment (no metrics facility exists here, §25.1 keeps diagnostics in
        structured logs), so an operator reads refusals from the log. It is deliberately a
        caller-supplied label rather than the key's parts, because those carry the account id
        and a log line about *which* limit fired does not need to name *who* hit it.
        """
        key = namespaced_key(KeyRole.CACHE, SEGMENT, *parts)
        milliseconds = int(window.total_seconds() * 1000)
        count, remaining_ms = (
            int(value) for value in await self._increment()(keys=[key], args=[milliseconds])
        )
        allowed = count <= limit
        retry_after = max(0.0, remaining_ms / 1000.0)
        if not allowed:
            logger.warning(
                "Rate limit exceeded",
                extra={
                    "rate_limit_label": label or SEGMENT,
                    "rate_limit_count": count,
                    "rate_limit_limit": limit,
                    "rate_limit_retry_after_seconds": round(retry_after, 3),
                },
            )
        return RateLimitDecision(
            allowed=allowed, count=count, limit=limit, retry_after_seconds=retry_after
        )


@dataclass(frozen=True, slots=True)
class BucketDecision:
    """The outcome of one token-bucket check."""

    allowed: bool
    """Whether a token was available. A refusal spent nothing — there is no window to be
    over, only a bucket that had not refilled yet."""


def fixed_decimal(value: float) -> str:
    """A float as a decimal string, for arguments that Lua has to read.

    **`repr` is not safe on this wire, and `str` is not either.** Redis's Lua parses numbers
    with `tonumber`, which returns `nil` for exponent notation — `tonumber('1e-06')` is `nil`
    while `tonumber('0.000001')` is not — and Python only produces that notation below `1e-4`.
    A bucket whose refill rate is `0.1 tokens/second` or lower would therefore hand the script
    a `nil`, the script would fail, and both callers of this module fail *open*: the limit
    silently stops limiting rather than reporting that it cannot run.

    The mirror image is on the way back, which is why the scripts write balances with
    `string.format('%.9f', …)` rather than `tostring`: Lua's own `tostring` uses exponent
    notation for small magnitudes, so a bucket holding `1e-05` of a token — a bucket that has
    just begun refilling — would read back as `nil`, look *fresh*, and refill to full.

    Both were found by running the suite against a real broker. An in-process fake sharing a
    general-purpose Lua interpreter parses `1e-06` happily, which is exactly why the notation
    is eliminated rather than relied upon.
    """
    return f"{value:.12f}"


class TokenBucket:
    """A limiter that enforces a *rate* rather than counting a window.

    **Why a second limiter lives beside `RateLimiter`, since two mechanisms in one module
    needs a reason (§32.2).** A fixed window answers "has this principal made more than N
    requests since the window opened", which is the right question for §6.4's abuse control
    — and its two-times overshoot across a boundary is explicitly acceptable there, because
    the limit exists to stop scripted enumeration rather than to shape traffic.

    It is the wrong question wherever the *rate itself* is the obligation. §21.4's per-host
    politeness and §32.11's vendor ceiling are promises about how fast Eulen asks, and a
    window that admits its whole allowance either side of a boundary sends an origin twice
    what was configured. That is a promise broken, not a measurement rounded, so those two
    callers use a bucket: it refills continuously, which makes the configured rate the rate,
    and bounds the burst by `capacity` rather than by when a window happened to open.
    """

    def __init__(self, connection: RedisConnection, *, segment: str) -> None:
        self._connection = connection
        self._segment = segment
        self._script: AsyncScript | None = None

    def _take(self) -> AsyncScript:
        """The registered Lua script, loaded once per process.

        Lazily, for `RateLimiter._increment`'s reason: `RedisConnection` may be
        unconfigured in `local` and `test`, and constructing a limiter must not be the thing
        that fails.
        """
        if self._script is None:
            self._script = self._connection.client.register_script(_TAKE_TOKEN)
        return self._script

    async def try_consume(
        self, *parts: str, capacity: int, refill_per_second: float
    ) -> BucketDecision:
        """Take one token for `parts`, or refuse without spending anything.

        `capacity` is the burst: how many requests may be made back to back from an idle
        bucket before the refill rate takes over. It is what lets a caller separate "one
        turn's own few fetches, which must never throttle themselves" from "a sustained rate,
        which must not exceed what was configured".

        **An unconfigured Redis fails open**, for `HostThrottle`'s reason: these limits
        protect third parties from Eulen, and Redis being down is not a reason for retrieval
        to stop working.
        """
        if capacity < 1:
            raise ValueError("A token bucket needs capacity for at least one request.")
        if refill_per_second <= 0.0:
            raise ValueError("A token bucket's refill rate must be positive.")
        if not self._connection.is_configured:
            return BucketDecision(allowed=True)
        # Long enough that an idle bucket refills to full before its key expires, so a key
        # that disappears is never mistaken for one that was throttled.
        ttl_ms = max(60_000, int(capacity / refill_per_second * 1000) + 1_000)
        allowed = await self._take()(
            keys=[namespaced_key(KeyRole.CACHE, self._segment, *parts)],
            args=[str(capacity), fixed_decimal(refill_per_second / 1000.0), str(ttl_ms)],
        )
        return BucketDecision(allowed=bool(int(allowed)))
