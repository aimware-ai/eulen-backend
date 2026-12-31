"""§32.73's gate: the policy table and the reservation algorithm.

Every case here runs against the real broker the suite already requires (§29.3), because what
is being tested is one atomic Lua decision — a test double would test the double. **Time is
never mocked:** the scripts read `TIME` from the server, so where a case needs a different
instant it rewrites the stored state (the day index, a lease deadline) rather than moving a
clock that the script cannot see.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Awaitable
from dataclasses import replace
from typing import Any, Final, cast

import pytest

from config import Environment, load_settings
from eulen.data.redis import KeyRole, RedisConnection, namespaced_key
from eulen.knowledge.external.pacing import (
    KNOWN_VENDORS,
    POLICIES,
    SEGMENT,
    PacingDecision,
    PacingRefusal,
    ProviderPacer,
    ProviderPolicy,
    UnknownProviderError,
    policy_for,
)
from eulen.knowledge.external.providers import (
    ProviderError,
    ProviderRateLimitedError,
    ProviderRejectedError,
)
from eulen.security.ratelimit import TokenBucket

pytestmark = pytest.mark.usefixtures("redis")

VENDOR: Final = os.environ.get("PYTEST_XDIST_WORKER", "serial") + "_test"
"""The vendor every case here declares for itself, so a rate can be precise rather than a
vendor's published one. `POLICIES`' own rows are asserted structurally below.

The worker's name is in it because every case here reserves against the one hash its vendor
names, and `-n 4 --dist worksteal` runs cases from a single file on different workers at the
same time: one case's `fresh()` dropped the tokens another had just spent, so which cases
failed changed on every run — 34 passed at `--dist loadfile`, and 1, 6 and 2 failed on three
consecutive `--dist worksteal` runs. A worker still runs its own cases one after another, so
this is the only sharing there was to remove."""


def pacer(
    connection: RedisConnection,
    *,
    rate: float = 1.0,
    burst: int = 2,
    daily: int | None = None,
    single_flight: bool = False,
    in_flight: int = 0,
    monthly: int | None = None,
    reserve: int = 1,
    penalty: float = 60.0,
    threshold: int = 3,
    rate_limit_penalty: float | None = None,
) -> ProviderPacer:
    """A gate over the real broker, with the product's table plus one test vendor."""
    return ProviderPacer(
        connection,
        policies={
            **POLICIES,
            VENDOR: ProviderPolicy(
                vendor=VENDOR,
                rate_per_second=rate,
                burst=burst,
                daily_calls=daily,
                single_flight=single_flight,
                max_in_flight=in_flight,
                monthly_credits=monthly,
                interactive_reserve=reserve,
                penalty_seconds=penalty,
                failure_threshold=threshold,
                rate_limit_penalty_seconds=rate_limit_penalty,
            ),
        },
    )


def key() -> str:
    return namespaced_key(KeyRole.CACHE, SEGMENT, VENDOR)


async def fresh(redis: RedisConnection) -> None:
    """Drop the test vendor's state, so no case inherits another's tokens or cooldown."""
    await redis.client.delete(key())


async def take(gate: ProviderPacer, *, background: bool = False) -> PacingDecision:
    """One reservation, taken and released with no call behind it."""
    async with gate.reserve(VENDOR, timeout_seconds=1.0, background=background) as decision:
        return decision


async def field(redis: RedisConnection, name: str) -> int:
    """Read one stored counter, for the cases whose subject is the stored state."""
    raw = await cast(Awaitable[Any], redis.client.hget(key(), name))
    return int(raw) if raw is not None else 0


async def store(redis: RedisConnection, mapping: dict[str, int]) -> None:
    """Write pacing state directly, to stand in for the passage of a day or the end of a lease."""
    await cast(Awaitable[Any], redis.client.hset(key(), mapping=mapping))


def test_the_table_is_internally_consistent() -> None:
    """**The invariants are what make the table structural rather than decorative.**

    A burst below one turn's own calls would make Eulen throttle itself; a single-flight vendor
    with a burst above one would breach the rule the lease exists to honour; a reserve above
    the burst would mean background work could never run at all.
    """
    assert frozenset(POLICIES) == KNOWN_VENDORS
    for vendor, row in POLICIES.items():
        assert row.vendor == vendor
        assert row.rate_per_second > 0.0
        assert row.burst >= 1
        assert row.penalty_seconds > 0.0
        assert row.failure_threshold >= 1
        assert row.rate_limit_penalty_seconds is None or row.rate_limit_penalty_seconds > 0.0
        assert 0 <= row.interactive_reserve <= row.burst
        if row.single_flight:
            assert row.burst == 1
            assert row.interactive_reserve == 0
        else:
            assert row.burst >= row.requests_per_call
        if row.daily_calls is not None:
            assert row.daily_calls > 0
        assert row.max_in_flight >= 0
        assert not (row.single_flight and row.max_in_flight > 0)
        assert row.monthly_credits is None or row.monthly_credits > 0


def test_firecrawl_is_held_to_the_free_plan_whatever_plan_the_account_is_on() -> None:
    """Founder decision, 2026-10-06: Firecrawl's Free plan is Eulen's own ceiling. Free is 10
    requests a minute, 2 concurrent browsers and 1,000 credits a month (docs.firecrawl.dev
    `rate-limits` and `billing`), and the bucket is sized so that no minute can hold more than
    10 calls: its burst plus a minute of refill."""
    row = POLICIES["firecrawl"]

    assert row.burst + row.rate_per_second * 60.0 <= 10.0 + 1e-9
    assert row.max_in_flight == 2
    assert row.monthly_credits == 1000
    assert row.burst >= row.requests_per_call


def test_core_is_held_to_the_lowest_registered_tier_the_documentation_states() -> None:
    """CORE's tier is not established, so the row is the lowest figure its documentation gives
    each way: 10 tokens a minute and 1,000 a day, one token per search. Two consecutive UTC days of
    `daily_calls` must not exceed the day's tokens, which is what makes a rolling 24-hour window
    safe as well as a calendar one."""
    row = POLICIES["core"]

    assert row.burst == 1
    assert row.rate_per_second * 60.0 < 10.0
    assert row.daily_calls is not None
    assert 2 * row.daily_calls <= 1000


async def test_the_openalex_allowance_is_the_one_row_an_operator_can_raise(
    redis: RedisConnection,
) -> None:
    """The retrieval plan asks OpenAlex on every academic turn, so its $1 a day is the plan's
    capacity; money removes that ceiling, and the operator chooses the number
    (`openalex_daily_search_calls`). Nothing else in the table moves, and the default is the
    table's own."""
    from eulen.knowledge.runtime import build_provider_pacer

    fuse = cast(Any, None)

    raised = build_provider_pacer(redis, fuse, openalex_daily_calls=26_000)
    default = build_provider_pacer(redis, fuse)

    assert raised.policy("openalex").daily_calls == 26_000
    assert default.policy("openalex").daily_calls == POLICIES["openalex"].daily_calls == 900
    for vendor in KNOWN_VENDORS - {"openalex"}:
        assert raised.policy(vendor) == POLICIES[vendor]
    assert raised.policy("openalex").rate_per_second == POLICIES["openalex"].rate_per_second


def test_an_unknown_vendor_is_refused_rather_than_defaulted() -> None:
    """A provider added without a row would be unpaced, which is the defect the table closes."""
    with pytest.raises(UnknownProviderError):
        policy_for("not-a-vendor")


async def test_a_vendor_allows_its_burst_and_then_refuses(redis: RedisConnection) -> None:
    await fresh(redis)
    gate = pacer(redis, rate=0.001, burst=3)

    decisions = [await take(gate) for _ in range(4)]

    assert [decision.allowed for decision in decisions] == [True, True, True, False]
    assert decisions[-1].refusal is PacingRefusal.RATE


async def test_a_refusal_spends_nothing(redis: RedisConnection) -> None:
    """A cooled-down or exhausted vendor must not creep towards its daily cap while unpaced."""
    await fresh(redis)
    gate = pacer(redis, rate=0.001, burst=1, daily=5)

    assert (await take(gate)).allowed
    assert not (await take(gate)).allowed
    assert not (await take(gate)).allowed

    assert await field(redis, "used") == 1


async def test_a_daily_allowance_binds_and_a_new_utc_day_resets_it(
    redis: RedisConnection,
) -> None:
    await fresh(redis)
    gate = pacer(redis, rate=100.0, burst=10, daily=1)

    assert (await take(gate)).allowed
    assert (await take(gate)).refusal is PacingRefusal.DAILY_BUDGET
    assert await field(redis, "used") == 1

    # The script derives the day index from the broker's clock, so the boundary is tested by
    # rewinding the stored day rather than by waiting for midnight.
    await store(redis, {"day": await field(redis, "day") - 1, "used": 99})

    assert (await take(gate)).allowed
    assert await field(redis, "used") == 1


async def test_background_work_cannot_spend_the_interactive_reserve(
    redis: RedisConnection,
) -> None:
    """**This is how Deep Research's amplification is stopped without a second mechanism.**"""
    await fresh(redis)
    # A rate low enough that a broker round trip cannot refill a token: this broker is a
    # managed instance across the network, so at `100/s` a 20 ms trip would refill 2 tokens and
    # the bucket would look untouched. The subject here is the reserve, not the refill.
    gate = pacer(redis, rate=0.001, burst=2, reserve=1)

    assert (await take(gate, background=True)).allowed
    assert (await take(gate, background=True)).refusal is PacingRefusal.RATE
    assert (await take(gate)).allowed


async def test_a_single_flight_vendor_admits_one_request_and_releases_it(
    redis: RedisConnection,
) -> None:
    await fresh(redis)
    gate = pacer(redis, rate=100.0, burst=1, single_flight=True, reserve=0)

    async with gate.reserve(VENDOR, timeout_seconds=5.0) as held:
        assert held.allowed
        assert await field(redis, "lease_until") > 0
        assert (await take(gate)).refusal is PacingRefusal.SINGLE_FLIGHT

    # Released on the way out, so the next ask gets through rather than waiting for the TTL.
    assert await field(redis, "lease_until") == 0


async def test_a_vendor_with_two_slots_admits_two_requests_and_refuses_the_third(
    redis: RedisConnection,
) -> None:
    """Firecrawl's Free plan runs two concurrent browsers, so two calls may be in flight across
    every replica and a third is skipped — and a refusal holds nothing."""
    await fresh(redis)
    gate = pacer(redis, rate=100.0, burst=10, in_flight=2, reserve=0)

    async with (
        gate.reserve(VENDOR, timeout_seconds=5.0) as first,
        gate.reserve(VENDOR, timeout_seconds=5.0) as second,
    ):
        third = await take(gate)
        assert first.allowed and second.allowed
        assert third.refusal is PacingRefusal.CONCURRENCY
        assert third.retry_in_ms is not None

    # Both released on the way out, so the next ask is admitted at once.
    assert (await take(gate)).allowed


async def test_a_released_slot_is_reusable_while_the_other_is_still_held(
    redis: RedisConnection,
) -> None:
    await fresh(redis)
    gate = pacer(redis, rate=100.0, burst=10, in_flight=2, reserve=0)

    async with gate.reserve(VENDOR, timeout_seconds=5.0):
        async with gate.reserve(VENDOR, timeout_seconds=5.0):
            pass
        # One slot is free again though the outer call is still running.
        async with gate.reserve(VENDOR, timeout_seconds=5.0) as again:
            assert again.allowed


async def test_a_slot_a_dead_process_stranded_expires_with_its_own_timeout(
    redis: RedisConnection,
) -> None:
    """A process killed mid-call never reports, so its slot must not be held for ever: it carries
    its own deadline, and the next reservation prunes it."""
    await fresh(redis)
    gate = pacer(redis, rate=100.0, burst=10, in_flight=1, reserve=0)
    await store(redis, {"slot:dead": 1})  # a deadline in 1970

    async with gate.reserve(VENDOR, timeout_seconds=5.0) as decision:
        assert decision.allowed

    assert await cast(Awaitable[Any], redis.client.hget(key(), "slot:dead")) is None


async def test_a_refusal_for_concurrency_spends_no_token(redis: RedisConnection) -> None:
    await fresh(redis)
    gate = pacer(redis, rate=0.001, burst=2, in_flight=1, reserve=0)

    async with gate.reserve(VENDOR, timeout_seconds=5.0):
        refused = await take(gate)

    assert refused.refusal is PacingRefusal.CONCURRENCY
    # One token went to the held call and none to the refusal, so one is left.
    assert (await take(gate)).allowed


async def test_a_monthly_allowance_is_held_in_credits_and_refused_when_it_does_not_fit(
    redis: RedisConnection,
) -> None:
    await fresh(redis)
    gate = pacer(redis, rate=100.0, burst=10, monthly=1000, reserve=0)

    async with gate.reserve(VENDOR, timeout_seconds=1.0, credit_hold=600) as first:
        assert first.allowed
    async with gate.reserve(VENDOR, timeout_seconds=1.0, credit_hold=600) as second:
        assert second.refusal is PacingRefusal.MONTHLY_BUDGET

    # The refusal spent nothing: the first hold is still the only one counted.
    assert await field(redis, "month_used") == 600


async def test_unused_credits_go_back_and_a_zero_credit_call_is_never_refused(
    redis: RedisConnection,
) -> None:
    await fresh(redis)
    gate = pacer(redis, rate=100.0, burst=10, monthly=1000, reserve=0)

    async with gate.reserve(VENDOR, timeout_seconds=1.0, credit_hold=1000):
        pass
    assert await field(redis, "month_used") == 1000
    async with gate.reserve(VENDOR, timeout_seconds=1.0, credit_hold=0) as free:
        assert free.allowed

    await gate.refund(VENDOR, 995)

    assert await field(redis, "month_used") == 5
    async with gate.reserve(VENDOR, timeout_seconds=1.0, credit_hold=990) as again:
        assert again.allowed


async def test_a_refund_never_goes_below_zero_and_a_stale_one_is_dropped(
    redis: RedisConnection,
) -> None:
    await fresh(redis)
    gate = pacer(redis, rate=100.0, burst=10, monthly=1000, reserve=0)
    async with gate.reserve(VENDOR, timeout_seconds=1.0, credit_hold=10):
        pass

    await gate.refund(VENDOR, 500)
    assert await field(redis, "month_used") == 0

    # A refund arriving after the month turned says nothing about the new month.
    async with gate.reserve(VENDOR, timeout_seconds=1.0, credit_hold=10):
        pass
    await store(redis, {"month": await field(redis, "month") - 1})
    await gate.refund(VENDOR, 10)
    assert await field(redis, "month_used") == 10


async def test_the_monthly_allowance_resets_when_the_utc_month_turns(
    redis: RedisConnection,
) -> None:
    await fresh(redis)
    gate = pacer(redis, rate=100.0, burst=10, monthly=1000, reserve=0)
    async with gate.reserve(VENDOR, timeout_seconds=1.0, credit_hold=1000):
        pass

    async with gate.reserve(VENDOR, timeout_seconds=1.0, credit_hold=0) as free:
        assert free.allowed  # a call holding no credits is not stopped by the month
    async with gate.reserve(VENDOR, timeout_seconds=1.0, credit_hold=1) as full:
        assert full.refusal is PacingRefusal.MONTHLY_BUDGET

    # The month index comes from the broker's clock, so the boundary is tested by rewinding the
    # stored month rather than by waiting for the first of the month.
    await store(redis, {"month": await field(redis, "month") - 1})

    async with gate.reserve(VENDOR, timeout_seconds=1.0, credit_hold=1) as fresh_month:
        assert fresh_month.allowed
    assert await field(redis, "month_used") == 1


async def test_a_finished_call_leaves_the_monthly_count_to_outlive_the_day(
    redis: RedisConnection,
) -> None:
    await fresh(redis)
    gate = pacer(redis, rate=100.0, burst=10, monthly=1000, reserve=0)

    async with gate.reserve(VENDOR, timeout_seconds=1.0, credit_hold=1):
        pass

    assert await redis.client.pttl(key()) > 31 * 86_400_000


async def test_a_vendor_with_no_monthly_allowance_ignores_a_hold_and_a_refund(
    redis: RedisConnection,
) -> None:
    await fresh(redis)
    gate = pacer(redis, rate=100.0, burst=10, reserve=0)

    async with gate.reserve(VENDOR, timeout_seconds=1.0, credit_hold=10**6) as decision:
        assert decision.allowed
    await gate.refund(VENDOR, 5)

    assert await field(redis, "month_used") == 0


async def test_cancellation_releases_the_lease(redis: RedisConnection) -> None:
    """A cancelled turn says nothing about the vendor, but it must not hold the slot."""
    await fresh(redis)
    gate = pacer(redis, rate=100.0, burst=1, single_flight=True, reserve=0)
    entered = asyncio.Event()

    async def hold() -> None:
        async with gate.reserve(VENDOR, timeout_seconds=30.0):
            entered.set()
            await asyncio.sleep(30)

    task = asyncio.create_task(hold())
    await entered.wait()
    assert await field(redis, "lease_until") > 0

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert await field(redis, "lease_until") == 0


async def test_a_rate_limit_cools_the_vendor_down_for_the_delay_it_stated(
    redis: RedisConnection,
) -> None:
    """`Retry-After` is an instruction Eulen obeys rather than its own default."""
    await fresh(redis)
    gate = pacer(redis, rate=100.0, burst=5, penalty=1.0)

    with pytest.raises(ProviderRateLimitedError):
        async with gate.reserve(VENDOR, timeout_seconds=1.0) as decision:
            assert decision.allowed
            raise ProviderRateLimitedError(VENDOR, status=429, retry_after="120")

    refused = await take(gate)
    assert refused.refusal is PacingRefusal.COOLDOWN
    assert refused.retry_in_ms is not None
    assert refused.retry_in_ms > 60_000


async def test_a_rejected_credential_cools_the_vendor_down_at_once(
    redis: RedisConnection,
) -> None:
    """A revoked key fails every turn identically; paying a round trip to learn it again is
    the defect this closes."""
    await fresh(redis)
    gate = pacer(redis, rate=100.0, burst=5, penalty=30.0)

    with pytest.raises(ProviderRejectedError):
        async with gate.reserve(VENDOR, timeout_seconds=1.0) as decision:
            assert decision.allowed
            raise ProviderRejectedError(VENDOR, 401)

    assert (await take(gate)).refusal is PacingRefusal.COOLDOWN


async def test_a_bare_rate_limit_earns_the_row_s_own_short_cooldown(
    redis: RedisConnection,
) -> None:
    """A vendor whose `429` was measured not to mean "too fast" (Semantic Scholar's) is not silenced
    for a minute by one; a stated wait and a rejected key keep their full weight."""
    await fresh(redis)
    gate = pacer(redis, rate=100.0, burst=5, penalty=60.0, rate_limit_penalty=20.0)

    with pytest.raises(ProviderRateLimitedError):
        async with gate.reserve(VENDOR, timeout_seconds=1.0):
            raise ProviderRateLimitedError(VENDOR, status=429, retry_after=None)

    refused = await take(gate)
    assert refused.refusal is PacingRefusal.COOLDOWN
    assert refused.retry_in_ms is not None
    assert refused.retry_in_ms <= 20_000
    await store(redis, {"cooldown_until": 1})  # over, without the call above having to beat it
    assert (await take(gate)).allowed

    await fresh(redis)
    with pytest.raises(ProviderRateLimitedError):
        async with gate.reserve(VENDOR, timeout_seconds=1.0):
            raise ProviderRateLimitedError(VENDOR, status=429, retry_after="120")
    stated = await take(gate)
    assert stated.retry_in_ms is not None
    assert stated.retry_in_ms > 60_000

    await fresh(redis)
    with pytest.raises(ProviderRejectedError):
        async with gate.reserve(VENDOR, timeout_seconds=1.0):
            raise ProviderRejectedError(VENDOR, 403)
    rejected = await take(gate)
    assert rejected.retry_in_ms is not None
    assert rejected.retry_in_ms > 30_000


async def test_the_default_cooldown_is_unchanged_for_a_row_that_does_not_set_one(
    redis: RedisConnection,
) -> None:
    await fresh(redis)
    gate = pacer(redis, rate=100.0, burst=5, penalty=30.0)

    with pytest.raises(ProviderRateLimitedError):
        async with gate.reserve(VENDOR, timeout_seconds=1.0):
            raise ProviderRateLimitedError(VENDOR, status=429, retry_after=None)

    refused = await take(gate)
    assert refused.retry_in_ms is not None
    assert refused.retry_in_ms > 20_000


def test_the_retry_delay_is_the_longer_of_the_cooldown_and_one_refill() -> None:
    quick = ProviderPolicy(
        vendor="x", rate_per_second=1.0 / 1.1, burst=1, rate_limit_penalty_seconds=0.2
    )
    slow = ProviderPolicy(vendor="x", rate_per_second=100.0, burst=1, penalty_seconds=5.0)
    keyed = ProviderPolicy(
        vendor="x", rate_per_second=1.0, burst=1, keyed_rate_per_second=10.0, penalty_seconds=0.01
    )

    assert quick.retry_delay_seconds(authenticated=False) == pytest.approx(1.1)
    assert slow.retry_delay_seconds(authenticated=False) == 5.0
    assert keyed.retry_delay_seconds(authenticated=True) == pytest.approx(0.1)
    assert keyed.retry_delay_seconds(authenticated=False) == pytest.approx(1.0)


def test_semantic_scholar_s_row_is_its_published_limit_with_a_margin() -> None:
    """ "1 RPS on all endpoints", cumulative: one token, refilled slower than once a second, so no
    two requests can land inside one of the vendor's seconds."""
    row = POLICIES["semanticscholar"]

    assert row.burst == 1
    assert row.rate_per_second < 1.0
    assert 1.0 / row.rate_per_second == pytest.approx(1.1)
    assert row.requests_per_call == 1
    assert row.interactive_reserve == 0
    assert row.rate_limit_penalty_seconds is not None
    assert row.rate_limit_penalty_seconds < row.penalty_seconds


async def test_semantic_scholar_is_admitted_once_a_second_fleet_wide(
    redis: RedisConnection, caplog: pytest.LogCaptureFixture
) -> None:
    """The real row against the real broker: five simultaneous requests, one admitted; and after
    a refill interval, one more.

    **The row is the product's; the bucket is this worker's.** The vendor's own key is the whole
    fleet's, and in a test run the fleet is every worker: `tests/eulen/agent/conftest.py`'s
    `fresh_pacing` deletes each known vendor's key before its tests, and any turn another worker
    drives through the real pacer spends from it. A delete that landed between this case's
    admission and its reading of the balance left no balance to read — `assert await spent()`
    failing on `c1373a47`'s run 43576484868 — and one landing before the five calls would have
    refilled the bucket under them. So the row is reserved against under a name only this worker
    uses (as `VENDOR` is), which nothing else deletes or spends.
    """
    from eulen.knowledge.external.pacing import POLICIES as TABLE

    vendor = os.environ.get("PYTEST_XDIST_WORKER", "serial") + "_semanticscholar"
    key_name = namespaced_key(KeyRole.CACHE, SEGMENT, vendor)
    await cast(Awaitable[Any], redis.client.delete(key_name))
    gate = ProviderPacer(redis, policies={vendor: replace(TABLE["semanticscholar"], vendor=vendor)})

    async def ask() -> bool:
        async with gate.reserve(vendor, timeout_seconds=1.0) as decision:
            return decision.allowed

    # The bucket's own clock is pinned an hour ahead of the broker's, so `now > at` never holds
    # and no token refills between the five calls however long the loop takes to reach them. A
    # loaded runner once stretched five round trips past the 1.1 s interval and admitted a second
    # call on the refilled token (issue #34). `tokens` is written with `at` because the script
    # fills both when it finds the key empty.
    seconds, microseconds = await cast(Awaitable[tuple[int, int]], redis.client.time())
    tick = seconds * 1000 + microseconds // 1000

    async def spent() -> bool:
        """Whether the pinned token has left the bucket, read rather than inferred."""
        balance = await cast(Awaitable[Any], redis.client.hget(key_name, "tokens"))
        return balance is not None and float(balance) == 0.0

    async def five_at_once() -> list[bool]:
        await cast(
            Awaitable[Any],
            redis.client.hset(key_name, mapping={"tokens": "1", "at": tick + 3_600_000}),
        )
        return list(await asyncio.gather(*(ask() for _ in range(5))))

    # A reservation the gate fails open on is admitted *without spending its token*: `_take`
    # catches a broker error and lets the call through unpaced (§21.4, and this file's own case
    # for a script error), and says so in one warning. A round with a fail-open in it therefore
    # made no pacing decision for that call, and proves nothing either way: one `True` might be
    # the fail-open with the pinned token still held — how this case failed PR #65's run
    # 40821042291 with `assert True is False` — and two might be the fail-open beside the one
    # genuine admission — how it failed PR #74's run with `assert 2 == 1`. The script itself is
    # atomic and the bucket's clock is pinned, so two genuine admissions are impossible. Such a
    # round is repeated; a gate that fails open on every round never made a pacing decision, so
    # the case says that instead of asserting a property it did not exercise.
    for _ in range(3):
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="eulen.knowledge.external.pacing"):
            first = await five_at_once()
        if any("could not be evaluated" in record.getMessage() for record in caplog.records):
            continue
        assert first.count(True) == 1
        assert await spent()
        break
    else:
        pytest.fail("every round failed open: the gate is not pacing, so nothing was exercised")

    assert await ask() is False

    # The interval still has to be earned. Moving the stored tick the 1.2 s back a real wait
    # would have moved it exercises the same refill arithmetic without depending on wall time;
    # `TIME` itself stays the broker's, as the module docstring requires.
    await cast(Awaitable[Any], redis.client.hset(key_name, mapping={"at": tick - 1_200}))
    assert await ask() is True
    await cast(Awaitable[Any], redis.client.delete(key_name))


async def test_our_own_failures_have_to_repeat_before_anything_changes(
    redis: RedisConnection,
) -> None:
    """**The distinction the adaptive half is built on.** An explicit vendor signal is obeyed
    at once; Eulen's own failures must repeat, so one flaky second on the network cannot
    remove a source from the stack."""
    await fresh(redis)
    gate = pacer(redis, rate=100.0, burst=20, penalty=60.0, threshold=3)

    for _ in range(2):
        with pytest.raises(ProviderError):
            async with gate.reserve(VENDOR, timeout_seconds=1.0):
                raise ProviderError(VENDOR, "boom")

    assert await field(redis, "fails") == 2
    assert await field(redis, "cooldown_until") == 0

    with pytest.raises(ProviderError):
        async with gate.reserve(VENDOR, timeout_seconds=1.0):
            raise ProviderError(VENDOR, "boom")

    assert await field(redis, "cooldown_until") > 0
    assert await field(redis, "fails") == 0


async def test_one_turn_s_failures_of_a_vendor_count_as_one(redis: RedisConnection) -> None:
    """A turn asks a vendor again when it did not answer, and once more in other words (§32.161).
    Counted each time, two unlucky turns paused the web for every student."""
    await fresh(redis)
    gate = pacer(redis, rate=100.0, burst=20, penalty=60.0, threshold=3)

    async def turn(asks: int) -> None:
        unanswered: set[str] = set()
        for _ in range(asks):
            with pytest.raises(ProviderError):
                async with gate.reserve(VENDOR, timeout_seconds=1.0, unanswered=unanswered):
                    raise ProviderError(VENDOR, "boom")

    await turn(4)
    assert await field(redis, "fails") == 1
    await turn(2)
    assert (await field(redis, "fails"), await field(redis, "cooldown_until")) == (2, 0)

    await turn(1)
    assert await field(redis, "cooldown_until") > 0


async def test_a_success_clears_the_failure_count(redis: RedisConnection) -> None:
    await fresh(redis)
    gate = pacer(redis, rate=100.0, burst=20)

    with pytest.raises(ProviderError):
        async with gate.reserve(VENDOR, timeout_seconds=1.0):
            raise ProviderError(VENDOR, "boom")
    assert await field(redis, "fails") == 1

    assert (await take(gate)).allowed
    assert await field(redis, "fails") == 0


async def test_an_unconfigured_broker_fails_open() -> None:
    """§21.4's posture: pacing protects third parties from Eulen, and a broker that cannot be
    reached is not a reason for retrieval to stop."""
    connection = RedisConnection(
        load_settings(Environment.TEST).model_copy(update={"redis_url": None})
    )
    gate = pacer(connection)

    for _ in range(5):
        assert (await take(gate)).allowed


async def test_a_slow_refill_never_silently_over_grants(redis: RedisConnection) -> None:
    """**The two halves of Redis's exponent-notation hazard, both found on a real broker.**

    Redis's Lua reads numbers with `tonumber`, which returns `nil` for exponent notation —
    `tonumber('1e-06')` is `nil` while `tonumber('0.000001')` is not — and writes them with
    `tostring`, which *uses* exponent notation for small magnitudes. So at a rate below
    `0.1/s`, Python's `repr` renders the refill as `1e-06` (the script errors and the gate
    **fails open**, leaving the vendor silently unpaced), and Lua's own `tostring` renders a
    trickle of accrued tokens the same way (the balance reads back as `nil`, the bucket looks
    *fresh*, and it refills to full — the limit over-granting instead of holding).

    An in-process fake sharing a general-purpose Lua interpreter parses `1e-06` happily, which
    is exactly why this case uses the broker the product uses.
    """
    await fresh(redis)
    gate = pacer(redis, rate=0.0001, burst=2)

    assert (await take(gate)).allowed
    assert (await take(gate)).allowed

    # A millisecond's worth of this rate would round-trip as `1e-07` before the fix. Twenty is
    # still five orders of magnitude short of a whole token, so the answer must be no either
    # way — if the balance reset to full on the way back in, it would be yes.
    await asyncio.sleep(0.02)
    assert not (await take(gate)).allowed


async def test_the_state_lives_under_the_cache_role_with_a_positive_expiry(
    redis: RedisConnection,
) -> None:
    await fresh(redis)
    gate = pacer(redis, rate=1.0, burst=2)
    await take(gate)

    assert key().startswith(f"eulen:{KeyRole.CACHE.value}:{SEGMENT}:{VENDOR}")
    assert await redis.client.pttl(key()) > 0


async def test_concurrent_reservations_cannot_overshoot_the_burst(
    redis: RedisConnection,
) -> None:
    """The decision is one atomic evaluation, so twenty simultaneous askers share one bucket."""
    await fresh(redis)
    gate = pacer(redis, rate=0.001, burst=5)

    decisions = await asyncio.gather(*(take(gate) for _ in range(20)))

    assert sum(1 for decision in decisions if decision.allowed) == 5


async def test_this_gate_and_the_shared_token_bucket_agree(redis: RedisConnection) -> None:
    """**The one piece of arithmetic two modules implement.**

    `security.ratelimit.TokenBucket` paces §21.4's *page fetches* and this gate paces *vendor
    calls*; the refill formula is written in Lua in both, and this drives them with the same
    parameters so the two cannot drift apart unnoticed.
    """
    await fresh(redis)
    # The shared bucket's key is not the gate's, so it is cleared too: its key outlives a run
    # by design (the TTL covers a full refill), which would otherwise carry tokens between runs.
    await redis.client.delete(namespaced_key(KeyRole.CACHE, "test-equivalence", "k"))
    gate = pacer(redis, rate=0.001, burst=3)
    bucket = TokenBucket(redis, segment="test-equivalence")

    gated = [(await take(gate)).allowed for _ in range(4)]
    shared = [
        (await bucket.try_consume("k", capacity=3, refill_per_second=0.001)).allowed
        for _ in range(4)
    ]

    assert gated == shared == [True, True, True, False]
