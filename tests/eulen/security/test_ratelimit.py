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
from eulen.security.ratelimit import SEGMENT, RateLimiter, TokenBucket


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
    # A window comfortably longer than a broker round trip: at `300ms` the *second* check could
    # land after the window had already expired on this broker, which makes the case measure the
    # network. The property is that a window resets, and its length is incidental to that.
    window = timedelta(seconds=2)
    assert (await limiter.check(scope, limit=1, window=window)).allowed is True
    assert (await limiter.check(scope, limit=1, window=window)).allowed is False

    await asyncio.sleep(2.5)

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


# --------------------------------------------------------------- token buckets ---
#
# §21.4's per-host politeness and §32.11's provider ceiling use a bucket rather than a
# window, because there the *rate* is the promise. These are the properties that makes it
# one: a bounded burst, a continuous refill, and a refusal that spends nothing.


async def test_a_bucket_spends_its_burst_then_stops(redis: RedisConnection, scope: str) -> None:
    bucket = TokenBucket(redis, segment=scope)

    decisions = [
        await bucket.try_consume("host", capacity=3, refill_per_second=0.001) for _ in range(4)
    ]

    assert [decision.allowed for decision in decisions] == [True, True, True, False]


async def test_a_refusal_spends_nothing(redis: RedisConnection, scope: str) -> None:
    """**The boundary a window could not hold.**

    A fixed window counts refusals and clears them all at once, so a client could be refused,
    wait out the boundary, and immediately spend a whole fresh allowance. A bucket has no
    boundary: a refusal costs nothing, and the next attempt succeeds only once enough time has
    actually accrued for a token.
    """
    bucket = TokenBucket(redis, segment=scope)
    for _ in range(2):
        await bucket.try_consume("host", capacity=2, refill_per_second=0.001)

    refused = await bucket.try_consume("host", capacity=2, refill_per_second=0.001)
    still_refused = await bucket.try_consume("host", capacity=2, refill_per_second=0.001)

    assert refused.allowed is False
    assert still_refused.allowed is False


async def test_a_bucket_refills_at_the_configured_rate(redis: RedisConnection, scope: str) -> None:
    """The configured number is a *rate*, not an allowance: half a token a second means one in two.

    **The sleeps here are sized against the broker's round trip, not against a localhost.** This
    suite runs against a managed instance across the network, so a call costs a hundred-odd
    milliseconds; at a rate where `rate × round trip` approaches a whole token, a case asserting
    "one allowed, then refused" measures the network rather than the bucket. Half a token a
    second leaves a tenth of a token of drift per call, which is the margin these need.
    """
    bucket = TokenBucket(redis, segment=scope)
    for _ in range(2):
        await bucket.try_consume("host", capacity=2, refill_per_second=0.5)

    await asyncio.sleep(3.0)  # one and a half tokens' worth

    decisions = [
        await bucket.try_consume("host", capacity=2, refill_per_second=0.5) for _ in range(3)
    ]

    assert [decision.allowed for decision in decisions] == [True, False, False]


async def test_an_idle_bucket_banks_no_more_than_its_capacity(
    redis: RedisConnection, scope: str
) -> None:
    """Without the clamp, a quiet hour would buy an hour's worth of burst — which is exactly
    what the ceiling exists to prevent."""
    bucket = TokenBucket(redis, segment=scope)
    await bucket.try_consume("host", capacity=1, refill_per_second=0.5)

    await asyncio.sleep(4.0)  # two tokens' worth, against a capacity of one

    decisions = [
        await bucket.try_consume("host", capacity=1, refill_per_second=0.5) for _ in range(2)
    ]

    assert [decision.allowed for decision in decisions] == [True, False]


async def test_buckets_are_independent_per_key(redis: RedisConnection, scope: str) -> None:
    """One host at its budget must not stop another, which is the whole point of keying the
    bucket by host."""
    bucket = TokenBucket(redis, segment=scope)
    for _ in range(2):
        await bucket.try_consume("busy", capacity=2, refill_per_second=0.001)

    assert (await bucket.try_consume("busy", capacity=2, refill_per_second=0.001)).allowed is False
    assert (await bucket.try_consume("idle", capacity=2, refill_per_second=0.001)).allowed is True


async def test_segments_are_independent(redis: RedisConnection, scope: str) -> None:
    """Two promises must not share a counter: §21.4's per-host politeness and §32.11's vendor
    ceiling are obligations to different parties."""
    host_bucket = TokenBucket(redis, segment=f"{scope}-hosts")
    vendor_bucket = TokenBucket(redis, segment=f"{scope}-vendor")
    await host_bucket.try_consume("x", capacity=1, refill_per_second=0.001)

    assert (
        await host_bucket.try_consume("x", capacity=1, refill_per_second=0.001)
    ).allowed is False
    assert (
        await vendor_bucket.try_consume("x", capacity=1, refill_per_second=0.001)
    ).allowed is True


async def test_concurrent_takes_cannot_overshoot_the_capacity(
    redis: RedisConnection, scope: str
) -> None:
    """Atomicity, which is why the refill and the take are one Lua script. A read-then-write
    would lose tokens and let more requests through than the bucket holds."""
    bucket = TokenBucket(redis, segment=scope)

    decisions = await asyncio.gather(
        *(bucket.try_consume("host", capacity=5, refill_per_second=0.001) for _ in range(20))
    )

    assert sum(1 for decision in decisions if decision.allowed) == 5


async def test_a_bucket_key_expires(redis: RedisConnection, scope: str) -> None:
    """A short-lived, TTL-bearing value under §4.4's application-cache role, like every other
    limiter key."""
    bucket = TokenBucket(redis, segment=scope)
    await bucket.try_consume("host", capacity=1, refill_per_second=0.001)

    key = namespaced_key(KeyRole.CACHE, scope, "host")

    assert await redis.client.pttl(key) > 0


async def test_an_unconfigured_redis_fails_open(scope: str) -> None:
    """These limits protect third parties from Eulen; Redis being down is not a reason for
    retrieval to stop working."""
    from config import Environment, load_settings

    unconfigured = RedisConnection(
        load_settings(Environment.TEST).model_copy(update={"redis_url": None})
    )
    bucket = TokenBucket(unconfigured, segment=scope)

    decisions = [
        await bucket.try_consume("host", capacity=1, refill_per_second=0.001) for _ in range(5)
    ]

    assert all(decision.allowed for decision in decisions)


@pytest.mark.parametrize(("capacity", "refill"), [(0, 1.0), (-1, 1.0), (1, 0.0), (1, -2.0)])
async def test_a_bucket_refuses_impossible_parameters(
    redis: RedisConnection, scope: str, capacity: int, refill: float
) -> None:
    """A bucket with no capacity or no refill is not a limit, and a caller that built one has
    a bug rather than a deployment to tune."""
    bucket = TokenBucket(redis, segment=scope)

    with pytest.raises(ValueError):
        await bucket.try_consume("host", capacity=capacity, refill_per_second=refill)
