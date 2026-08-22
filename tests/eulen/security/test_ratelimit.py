"""§6.4's Redis-backed rate limiting, against a real Redis (§29.3).

A real broker, not a stub: the property being asserted is that the limit holds **across
processes**, and a per-test in-memory counter would assert the opposite of that while
passing. §30.1 scales the `api` role horizontally, and a per-process limiter under N
replicas is an N-times-larger limit that changes every time the platform scales.

Keys are namespaced per test rather than flushed. The development Redis instance is
shared with Track A's backend at the founder's direction, and a suite that flushed it
would take out another product's queue.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta

import pytest

from eulen.data.redis import KeyRole, RedisConnection, namespaced_key
from eulen.security.ratelimit import SEGMENT, RateLimiter


@pytest.fixture
def scope() -> str:
    """A key segment unique to one test, so no case can see another's counter."""
    return uuid.uuid4().hex


async def test_requests_under_the_limit_are_allowed(redis: RedisConnection, scope: str) -> None:
    limiter = RateLimiter(redis)

    for expected in range(1, 4):
        decision = await limiter.check(scope, limit=3, window=timedelta(seconds=30))
        assert decision.allowed is True
        assert decision.count == expected


async def test_the_request_past_the_limit_is_refused(redis: RedisConnection, scope: str) -> None:
    limiter = RateLimiter(redis)
    for _ in range(3):
        await limiter.check(scope, limit=3, window=timedelta(seconds=30))

    decision = await limiter.check(scope, limit=3, window=timedelta(seconds=30))

    assert decision.allowed is False
    assert decision.count == 4
    assert decision.limit == 3


async def test_a_refused_request_still_counts(redis: RedisConnection, scope: str) -> None:
    """Counting only the allowed ones would let a client already over the limit reset
    its own window by continuing to hammer: the counter would stop advancing while the
    key's TTL ran down."""
    limiter = RateLimiter(redis)
    for _ in range(5):
        await limiter.check(scope, limit=2, window=timedelta(seconds=30))

    decision = await limiter.check(scope, limit=2, window=timedelta(seconds=30))

    assert decision.count == 6


async def test_scopes_are_independent(redis: RedisConnection, scope: str) -> None:
    """One student exhausting their budget must not touch anyone else's."""
    limiter = RateLimiter(redis)
    for _ in range(3):
        await limiter.check(scope, "one", limit=3, window=timedelta(seconds=30))

    decision = await limiter.check(scope, "two", limit=3, window=timedelta(seconds=30))

    assert decision.allowed is True
    assert decision.count == 1


async def test_the_counter_expires_with_its_window(redis: RedisConnection, scope: str) -> None:
    """The window has to end, or a student is locked out until someone notices."""
    limiter = RateLimiter(redis)
    await limiter.check(scope, limit=1, window=timedelta(seconds=30))

    remaining = await redis.client.ttl(namespaced_key(KeyRole.CACHE, SEGMENT, scope))

    assert 0 < remaining <= 30


async def test_a_burst_does_not_extend_its_own_window(redis: RedisConnection, scope: str) -> None:
    """The expiry is set only when the counter is created. A sliding expiry would let
    sustained traffic hold one window open indefinitely and never reset the count."""
    limiter = RateLimiter(redis)
    key = namespaced_key(KeyRole.CACHE, SEGMENT, scope)

    await limiter.check(scope, limit=10, window=timedelta(seconds=30))
    first = await redis.client.pttl(key)
    await asyncio.sleep(0.05)
    await limiter.check(scope, limit=10, window=timedelta(seconds=30))
    second = await redis.client.pttl(key)

    assert second < first


async def test_the_window_resets_once_it_elapses(redis: RedisConnection, scope: str) -> None:
    """The other half: a fixed window that never reset would be a permanent ban."""
    limiter = RateLimiter(redis)
    window = timedelta(milliseconds=300)
    assert (await limiter.check(scope, limit=1, window=window)).allowed is True
    assert (await limiter.check(scope, limit=1, window=window)).allowed is False

    await asyncio.sleep(0.4)

    assert (await limiter.check(scope, limit=1, window=window)).allowed is True


async def test_concurrent_checks_cannot_overshoot_the_count(
    redis: RedisConnection, scope: str
) -> None:
    """Atomicity, which is why the increment and the expiry are one Lua script.

    Twenty concurrent checks must produce the counts 1..20 exactly once each. A
    read-then-write would lose increments and let more requests through than the limit
    allows — the same failure mode §4.4 makes the credit buckets a Lua script to avoid.
    """
    limiter = RateLimiter(redis)

    decisions = await asyncio.gather(
        *(limiter.check(scope, limit=5, window=timedelta(seconds=30)) for _ in range(20))
    )

    assert sorted(decision.count for decision in decisions) == list(range(1, 21))
    assert sum(1 for decision in decisions if decision.allowed) == 5


async def test_a_second_limiter_shares_the_same_count(redis: RedisConnection, scope: str) -> None:
    """The whole point of Redis being involved: two limiter instances are two processes
    as far as this counter is concerned, and they must not each get the full budget."""
    first, second = RateLimiter(redis), RateLimiter(redis)
    await first.check(scope, limit=2, window=timedelta(seconds=30))
    await second.check(scope, limit=2, window=timedelta(seconds=30))

    decision = await first.check(scope, limit=2, window=timedelta(seconds=30))

    assert decision.allowed is False


async def test_counters_live_under_the_application_cache_role(
    redis: RedisConnection, scope: str
) -> None:
    """§4.4 gives Redis five roles and a sixth would be an architecture change rather
    than a convenience. A limiter counter is a short-lived, TTL-bearing, non-
    authoritative value, which is exactly the application-cache role's contract — so it
    sits inside that role, in its own segment, rather than beside it."""
    await RateLimiter(redis).check(scope, limit=1, window=timedelta(seconds=30))

    key = namespaced_key(KeyRole.CACHE, SEGMENT, scope)
    assert await redis.client.exists(key) == 1
    assert key.startswith(f"eulen:{KeyRole.CACHE.value}:{SEGMENT}:")
