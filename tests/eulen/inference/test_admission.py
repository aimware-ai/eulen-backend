"""§20's admission layer, against a real Redis (§29.3).

Real Redis rather than a fake, for the same reason the credit buckets are tested that
way: the atomicity that makes the semaphore a bound at all lives inside a Lua script, and
a fake that reimplemented the script would be testing the fake.

**Every controller here takes its own namespace.** The development instance is shared
with Track A's backend at the founder's direction, and a suite that contended for the
same keys as a running deployment would be draining somebody else's provider bound.
Nothing in this module flushes.

The plan's verification asks for two things by name — "priority ordering holds under
load, and aging prevents Standard-class starvation — asserted, not assumed" — and both
are below with the queue actually saturated rather than simulated.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import fields
from datetime import UTC, datetime, timedelta

import pytest

from eulen.accounts.entitlements import QueuePriority
from eulen.data.redis import RedisConnection
from eulen.inference.admission import (
    CLASS_OFFSET,
    HEAD_WINDOW,
    MAX_POLL_INTERVAL,
    POLL_INTERVAL,
    WAITER_STALE_AFTER,
    AdmissionController,
    BreakerState,
    Lease,
    poll_delay,
)

pytestmark = pytest.mark.usefixtures("redis")

AGING = timedelta(seconds=1)
LEASE = timedelta(seconds=30)


def controller(
    redis: RedisConnection,
    *,
    capacity: int = 1,
    aging: timedelta = AGING,
    failure_threshold: int = 3,
    breaker_window: timedelta = timedelta(seconds=30),
    breaker_cooldown: timedelta = timedelta(milliseconds=200),
) -> AdmissionController:
    """A controller in a keyspace of its own.

    The breaker's cooldown is milliseconds here rather than §20.5's thirty seconds, and
    it is a constructor parameter for exactly this reason: exercising the open →
    half-open → closed cycle should be an ordinary construction, not a test that rewrites
    a module constant other tests are still reading.
    """
    return AdmissionController(
        redis,
        capacity=capacity,
        aging=aging,
        lease=LEASE,
        namespace=f"test-{uuid.uuid4().hex}",
        failure_threshold=failure_threshold,
        breaker_window=breaker_window,
        breaker_cooldown=breaker_cooldown,
    )


def _resolved(seen: list[str], count: int) -> Awaitable[bool]:
    """A synchronous condition, lifted so `_until` can await it uniformly."""

    async def check() -> bool:
        return len(seen) == count

    return check()


async def _until(condition: Callable[[], Awaitable[bool]], *, timeout: float = 20.0) -> None:
    """Wait for a condition rather than for a duration.

    Every assertion in this module is about ordering, and the Redis these tests run
    against is a network hop away — a fixed sleep would be asserting on the round-trip
    time of whoever ran the suite. Polling the condition is what makes the ordering
    claims real rather than lucky.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if await condition():
            return
        await asyncio.sleep(POLL_INTERVAL.total_seconds())
    raise AssertionError("the admission layer did not reach the expected state in time")


def _in_ms(wait: timedelta) -> int:
    """The moment `wait` from now, as the lease set scores it."""
    return int((datetime.now(UTC) + wait).timestamp() * 1000)


async def _queued(admission: AdmissionController, count: int) -> None:
    """Wait until exactly `count` requests are registered as waiting."""
    await _until(lambda: _waiting_is(admission, count))


async def _waiting_is(admission: AdmissionController, count: int) -> bool:
    return await admission.waiting() == count


async def _in_flight_is(admission: AdmissionController, count: int) -> bool:
    return await admission.in_flight() == count


# ------------------------------------------------------------------ the bound holds ---


async def test_a_request_within_capacity_is_admitted_without_queueing(
    redis: RedisConnection,
) -> None:
    admission = controller(redis, capacity=2)

    async with admission.admit(QueuePriority.STANDARD) as lease:
        assert isinstance(lease, Lease)
        assert lease.queued is False
        assert await admission.in_flight() == 1


async def test_capacity_bounds_concurrent_calls(redis: RedisConnection) -> None:
    """§20.2's semaphore: the bound is the provider's, so it holds across callers."""
    admission = controller(redis, capacity=1)
    admitted: list[str] = []

    async def hold(name: str, release: asyncio.Event) -> None:
        async with admission.admit(QueuePriority.STANDARD):
            admitted.append(name)
            await release.wait()

    first_done = asyncio.Event()
    first = asyncio.create_task(hold("first", first_done))
    await _until(lambda: _in_flight_is(admission, 1))
    second = asyncio.create_task(hold("second", asyncio.Event()))
    await _queued(admission, 1)

    assert admitted == ["first"]

    first_done.set()
    await first
    await _until(lambda: _resolved(admitted, 2))

    assert admitted == ["first", "second"]
    second.cancel()
    await asyncio.gather(second, return_exceptions=True)


async def test_a_released_lease_returns_its_slot(redis: RedisConnection) -> None:
    admission = controller(redis, capacity=1)

    async with admission.admit(QueuePriority.HIGHEST):
        pass

    assert await admission.in_flight() == 0


async def test_an_abandoned_waiter_gives_its_place_back(redis: RedisConnection) -> None:
    """A cancelled turn must not hold capacity until its liveness window lapses."""
    admission = controller(redis, capacity=1)
    holding = asyncio.Event()

    async def hold() -> None:
        async with admission.admit(QueuePriority.STANDARD):
            await holding.wait()

    async def give_up() -> None:
        async with admission.admit(QueuePriority.STANDARD):
            pass

    holder = asyncio.create_task(hold())
    await _until(lambda: _in_flight_is(admission, 1))
    waiter = asyncio.create_task(give_up())
    await _queued(admission, 1)

    waiter.cancel()
    await asyncio.gather(waiter, return_exceptions=True)

    await _queued(admission, 0)
    holding.set()
    await holder


# ------------------------------------------------------------- the queued state (§20.3) ---


async def test_a_queued_request_emits_the_event_once_and_carries_no_number(
    redis: RedisConnection,
) -> None:
    """§20.3: a genuine status event, distinct from latency, with no ETA and no position.

    The assertion about *absence* is the load-bearing one. §20.3 makes the backend compute
    no estimate and expose no position "not as a UI choice, but so no future client can
    render one", so a `Lease` that carried either would be the defect.
    """
    admission = controller(redis, capacity=1)
    events: list[None] = []
    holding = asyncio.Event()

    async def on_queued() -> None:
        events.append(None)

    async def hold() -> None:
        async with admission.admit(QueuePriority.HIGHEST):
            await holding.wait()

    holder = asyncio.create_task(hold())
    await _until(lambda: _in_flight_is(admission, 1))

    async def wait_then_run() -> Lease:
        async with admission.admit(QueuePriority.STANDARD, on_queued=on_queued) as lease:
            return lease

    queued = asyncio.create_task(wait_then_run())
    await _queued(admission, 1)
    # Several more poll cycles, so a callback fired per poll would show up here.
    await asyncio.sleep(POLL_INTERVAL.total_seconds() * 5)
    holding.set()
    await holder
    lease = await queued

    assert len(events) == 1, "the queued event is emitted once, not on every poll"
    assert lease.queued is True
    numeric = {
        field.name: getattr(lease, field.name)
        for field in fields(lease)
        if isinstance(getattr(lease, field.name), int | float)
        and not isinstance(getattr(lease, field.name), bool)
    }
    assert numeric == {}, "a queued turn carries no estimate and no position (§20.3)"


async def test_an_immediately_admitted_request_emits_no_queued_event(
    redis: RedisConnection,
) -> None:
    """Latency is not the queued state, and the event must not blur the two."""
    admission = controller(redis, capacity=1)
    events: list[None] = []

    async def on_queued() -> None:  # pragma: no cover — asserted not to run
        events.append(None)

    async with admission.admit(QueuePriority.STANDARD, on_queued=on_queued) as lease:
        assert lease.queued is False

    assert events == []


# ------------------------------------------------------ priority, and aging (§32.59) ---


def test_the_class_offsets_order_the_three_tiers(redis: RedisConnection) -> None:
    """Max waits behind nothing newer; Plus and Pro half a horizon; Idle a full one."""
    assert CLASS_OFFSET[QueuePriority.HIGHEST] == 0.0
    assert CLASS_OFFSET[QueuePriority.PRIORITY] == 0.5
    assert CLASS_OFFSET[QueuePriority.STANDARD] == 1.0


def test_a_higher_class_gets_an_earlier_virtual_deadline(redis: RedisConnection) -> None:
    admission = controller(redis)
    arrived = datetime.now(UTC)

    deadlines = {priority: admission.deadline_for(priority, arrived) for priority in QueuePriority}

    assert (
        deadlines[QueuePriority.HIGHEST]
        < deadlines[QueuePriority.PRIORITY]
        < deadlines[QueuePriority.STANDARD]
    )


def test_a_standard_request_outranks_max_traffic_that_arrives_later(
    redis: RedisConnection,
) -> None:
    """§32.59's aging, as the arithmetic that makes starvation impossible.

    Without this, "priority queue" degrades into "Idle does not work during exam week" —
    a materially different product from the one that was decided.
    """
    admission = controller(redis, aging=timedelta(seconds=30))
    early = datetime.now(UTC)
    late = early + timedelta(seconds=31)

    idle_first = admission.deadline_for(QueuePriority.STANDARD, early)
    max_later = admission.deadline_for(QueuePriority.HIGHEST, late)

    assert idle_first < max_later


async def test_priority_ordering_holds_when_the_queue_is_saturated(
    redis: RedisConnection,
) -> None:
    """The plan's verification, with the queue actually full rather than simulated.

    Every waiter arrives inside the aging horizon, so aging has not yet matured and the
    order is the tier order. One slot is freed at a time, and each is taken by the
    highest-priority waiter still queued.
    """
    admission = controller(redis, capacity=1, aging=timedelta(seconds=60))
    order: list[QueuePriority] = []
    holding = asyncio.Event()

    async def hold() -> None:
        async with admission.admit(QueuePriority.HIGHEST):
            await holding.wait()

    async def enqueue(priority: QueuePriority) -> None:
        async with admission.admit(priority):
            order.append(priority)
            await asyncio.sleep(0)

    holder = asyncio.create_task(hold())
    await _until(lambda: _in_flight_is(admission, 1))

    waiters = []
    for index, priority in enumerate(
        (QueuePriority.STANDARD, QueuePriority.PRIORITY, QueuePriority.HIGHEST), start=1
    ):
        waiters.append(asyncio.create_task(enqueue(priority)))
        await _queued(admission, index)

    holding.set()
    await holder
    await asyncio.gather(*waiters)

    assert order == [
        QueuePriority.HIGHEST,
        QueuePriority.PRIORITY,
        QueuePriority.STANDARD,
    ]


async def test_aging_admits_a_waiting_standard_request_ahead_of_new_max_traffic(
    redis: RedisConnection,
) -> None:
    """§32.59, asserted rather than assumed — the other half of the plan's verification.

    The Standard request has been waiting longer than the aging horizon, so a fresh
    Max request arriving now is behind it. This is the case that decides whether a
    free-tier student can be blocked indefinitely by a busy paid cohort.
    """
    admission = controller(redis, capacity=1, aging=timedelta(milliseconds=100))
    order: list[QueuePriority] = []
    holding = asyncio.Event()

    async def hold() -> None:
        async with admission.admit(QueuePriority.HIGHEST):
            await holding.wait()

    async def enqueue(priority: QueuePriority) -> None:
        async with admission.admit(priority):
            order.append(priority)
            await asyncio.sleep(0)

    holder = asyncio.create_task(hold())
    await _until(lambda: _in_flight_is(admission, 1))

    standard = asyncio.create_task(enqueue(QueuePriority.STANDARD))
    await _queued(admission, 1)
    await asyncio.sleep(0.25)  # longer than the aging horizon
    highest = asyncio.create_task(enqueue(QueuePriority.HIGHEST))
    await _queued(admission, 2)

    holding.set()
    await holder
    await asyncio.gather(standard, highest)

    assert order == [QueuePriority.STANDARD, QueuePriority.HIGHEST]


# ----------------------------------------------------------- the circuit breaker (§20.5) ---


async def _admitted(admission: AdmissionController) -> Lease:
    """A real lease, granted and returned — what every reported outcome is attached to."""
    async with admission.admit(QueuePriority.HIGHEST) as lease:
        return lease


async def _open(admission: AdmissionController, threshold: int) -> None:
    for _ in range(threshold):
        await admission.record_failure(await _admitted(admission))
    assert await admission.breaker_state() is BreakerState.OPEN


async def _half_open(admission: AdmissionController, cooldown: timedelta) -> Lease:
    """Wait out the cooldown and take the probe."""
    await asyncio.sleep(cooldown.total_seconds() * 1.5)
    probe = await _admitted(admission)
    assert await admission.breaker_state() is BreakerState.HALF_OPEN
    return probe


async def test_the_breaker_stays_closed_below_the_threshold(
    redis: RedisConnection,
) -> None:
    admission = controller(redis, failure_threshold=3)

    await admission.record_failure(await _admitted(admission))
    await admission.record_failure(await _admitted(admission))

    assert await admission.breaker_state() is BreakerState.CLOSED


async def test_repeated_failures_open_the_breaker(redis: RedisConnection) -> None:
    admission = controller(redis, failure_threshold=3)

    await _open(admission, 3)


async def test_a_success_admitted_after_the_failures_began_clears_them(
    redis: RedisConnection,
) -> None:
    """A provider that answered a call made after it started failing is working again."""
    admission = controller(redis, failure_threshold=2)
    await admission.record_failure(await _admitted(admission))

    await admission.record_success(await _admitted(admission))
    await admission.record_failure(await _admitted(admission))

    assert await admission.breaker_state() is BreakerState.CLOSED


async def test_a_success_admitted_before_the_failures_began_does_not_clear_them(
    redis: RedisConnection,
) -> None:
    """A long call that started before the provider failed proves nothing about it now."""
    admission = controller(redis, failure_threshold=2)
    early = await _admitted(admission)
    await asyncio.sleep(0.01)
    await admission.record_failure(await _admitted(admission))

    await admission.record_success(early)
    await admission.record_failure(await _admitted(admission))

    assert await admission.breaker_state() is BreakerState.OPEN


async def test_an_open_breaker_ignores_outcomes_of_calls_admitted_before_it_opened(
    redis: RedisConnection,
) -> None:
    """The defect the capacity simulation found (REPORT §4.4): calls that started before an
    outage and finished during it closed the breaker one by one, so it never held."""
    cooldown = timedelta(seconds=2)
    admission = controller(redis, failure_threshold=2, breaker_cooldown=cooldown)
    earlier = [await _admitted(admission) for _ in range(3)]
    await _open(admission, 2)

    await admission.record_success(earlier[0])
    assert await admission.breaker_state() is BreakerState.OPEN

    # A late failure does not restart the cooldown: the probe still goes at the original time.
    await asyncio.sleep(cooldown.total_seconds() / 2)
    await admission.record_failure(earlier[1])
    started = asyncio.get_running_loop().time()
    await _admitted(admission)
    waited = asyncio.get_running_loop().time() - started
    assert waited < cooldown.total_seconds() * 0.9
    assert await admission.breaker_state() is BreakerState.HALF_OPEN


async def test_an_open_breaker_queues_rather_than_failing_every_request(
    redis: RedisConnection,
) -> None:
    """§20.5's actual requirement, and the one easiest to implement backwards.

    The breaker "shifts the whole admission layer into a queued posture rather than
    failing every request individually" — so a request arriving while it is open waits,
    and is admitted once the cooldown lets a probe through.
    """
    cooldown = timedelta(seconds=3)
    admission = controller(redis, failure_threshold=2, breaker_cooldown=cooldown)
    await _open(admission, 2)

    queued: list[bool] = []

    async def attempt() -> None:
        async with admission.admit(QueuePriority.HIGHEST) as lease:
            queued.append(lease.queued)

    opened = asyncio.get_running_loop().time()
    task = asyncio.create_task(attempt())
    await _queued(admission, 1)

    # A cooldown measured in seconds rather than milliseconds, so what this observes is
    # the breaker holding the request rather than how fast the suite's Redis answered.
    assert not queued, "an open breaker must not admit"
    assert await admission.breaker_state() is BreakerState.OPEN

    await task

    assert queued == [True], "the request waited; it did not fail"
    assert asyncio.get_running_loop().time() - opened >= cooldown.total_seconds() * 0.9
    assert await admission.breaker_state() is BreakerState.HALF_OPEN


async def test_a_failed_probe_reopens_the_breaker(redis: RedisConnection) -> None:
    cooldown = timedelta(milliseconds=100)
    admission = controller(redis, failure_threshold=2, breaker_cooldown=cooldown)
    await _open(admission, 2)
    probe = await _half_open(admission, cooldown)

    await admission.record_failure(probe)

    assert await admission.breaker_state() is BreakerState.OPEN


async def test_a_successful_probe_closes_the_breaker(redis: RedisConnection) -> None:
    cooldown = timedelta(milliseconds=100)
    admission = controller(redis, failure_threshold=2, breaker_cooldown=cooldown)
    await _open(admission, 2)
    probe = await _half_open(admission, cooldown)

    await admission.record_success(probe)

    assert await admission.breaker_state() is BreakerState.CLOSED
    async with admission.admit(QueuePriority.STANDARD) as lease:
        assert lease.queued is False


async def test_only_the_probe_decides_a_half_open_breaker(redis: RedisConnection) -> None:
    cooldown = timedelta(milliseconds=100)
    admission = controller(redis, failure_threshold=2, breaker_cooldown=cooldown)
    straggler = await _admitted(admission)
    await _open(admission, 2)
    probe = await _half_open(admission, cooldown)

    await admission.record_success(straggler)
    assert await admission.breaker_state() is BreakerState.HALF_OPEN
    await admission.record_failure(straggler)
    assert await admission.breaker_state() is BreakerState.HALF_OPEN

    await admission.record_success(probe)
    assert await admission.breaker_state() is BreakerState.CLOSED


async def test_a_probe_that_never_reports_is_replaced(redis: RedisConnection) -> None:
    """A probe cancelled or refused as a 4xx reports nothing; its returned lease lets the
    next call in as the new probe, so the breaker cannot stay half-open for good."""
    cooldown = timedelta(milliseconds=100)
    admission = controller(redis, failure_threshold=2, breaker_cooldown=cooldown)
    await _open(admission, 2)
    abandoned = await _half_open(admission, cooldown)

    replacement = await _admitted(admission)
    await admission.record_success(abandoned)
    assert await admission.breaker_state() is BreakerState.HALF_OPEN

    await admission.record_success(replacement)
    assert await admission.breaker_state() is BreakerState.CLOSED


async def test_calls_still_running_from_before_the_opening_do_not_hold_back_the_probe(
    redis: RedisConnection,
) -> None:
    """Streams begun before an outage keep their leases through it. Counted against the
    half-open breaker's one slot, they held the probe back until the last of them finished —
    525 s after the provider had recovered (`eval/launch/capacity_sim/REPORT.md`, §11)."""
    cooldown = timedelta(milliseconds=100)
    admission = controller(redis, capacity=4, failure_threshold=2, breaker_cooldown=cooldown)
    finish = asyncio.Event()

    async def long_running() -> None:
        async with admission.admit(QueuePriority.HIGHEST):
            await finish.wait()

    running = [asyncio.create_task(long_running()) for _ in range(2)]
    await _until(lambda: _in_flight_is(admission, 2))
    await _open(admission, 2)
    await asyncio.sleep(cooldown.total_seconds() * 1.5)

    seen: list[str] = []

    async def second() -> None:
        async with admission.admit(QueuePriority.HIGHEST):
            seen.append("second")

    async with asyncio.timeout(5), admission.admit(QueuePriority.HIGHEST) as probe:
        assert await admission.breaker_state() is BreakerState.HALF_OPEN
        waiting = asyncio.create_task(second())
        await asyncio.sleep(0.5)
        assert seen == [], "half-open admits exactly one call beside those already running"
        await admission.record_success(probe)
    async with asyncio.timeout(5):
        await waiting
    assert seen == ["second"]

    finish.set()
    await asyncio.gather(*running)


async def test_a_retained_probe_keeps_its_slot_but_stops_being_the_probe(
    redis: RedisConnection,
) -> None:
    """An abandoned probe reports nothing. Kept as the probe for as long as its slot is
    held, it would hold the breaker half-open for that whole time."""
    cooldown = timedelta(milliseconds=100)
    admission = controller(redis, capacity=4, failure_threshold=2, breaker_cooldown=cooldown)
    await _open(admission, 2)
    await asyncio.sleep(cooldown.total_seconds() * 1.5)

    async with admission.admit(QueuePriority.HIGHEST) as abandoned:
        admission.retain(abandoned, 2.0)

    async with asyncio.timeout(1.5), admission.admit(QueuePriority.HIGHEST) as replacement:
        assert await admission.in_flight() == 2, "the abandoned call still holds its slot"
        await admission.record_success(replacement)
    assert await admission.breaker_state() is BreakerState.CLOSED
    await _until(lambda: _in_flight_is(admission, 0))


# ------------------------------------------------------------------- leases (§20.2) ---


async def test_a_held_lease_is_renewed_past_its_lifetime(redis: RedisConnection) -> None:
    """The overcommit the simulation found (REPORT §4.3): a lease outlived by its stream
    handed the slot on while the provider still counted it.

    The lease is brought nearer its end in Redis, and each time a renewal puts it back."""
    admission = AdmissionController(
        redis,
        capacity=1,
        aging=AGING,
        lease=LEASE,
        renew_every=timedelta(milliseconds=50),
        namespace=f"test-{uuid.uuid4().hex}",
    )
    leases = admission._key("leases")
    admitted: list[bool] = []

    async def second() -> None:
        async with admission.admit(QueuePriority.HIGHEST):
            admitted.append(True)

    async with admission.admit(QueuePriority.HIGHEST) as held:
        waiting = asyncio.create_task(second())
        await _queued(admission, 1)
        for _ in range(3):
            sooner = _in_ms(LEASE / 2)
            await redis.client.zadd(leases, {held.token: sooner})

            async def renewed(sooner: int = sooner) -> bool:
                return (await redis.client.zscore(leases, held.token) or 0) > sooner

            await _until(renewed)
        assert admitted == [], "a slot under a live call must not be handed on"
        assert await admission.in_flight() == 1
    await waiting
    assert admitted == [True]


async def test_a_dead_holders_slot_comes_back_when_its_lease_ends(redis: RedisConnection) -> None:
    admission = controller(redis)
    # A lease nobody renews: what a replica that died mid-call leaves behind.
    leases = admission._key("leases")
    await redis.client.zadd(leases, {"dead-replica": _in_ms(LEASE)})

    async def attempt() -> Lease:
        async with admission.admit(QueuePriority.HIGHEST) as lease:
            return lease

    task = asyncio.create_task(attempt())
    await _queued(admission, 1)
    assert not task.done(), "the slot is the dead holder's until its lease ends"

    await redis.client.zadd(leases, {"dead-replica": _in_ms(timedelta(seconds=-1))})
    async with asyncio.timeout(20):
        assert (await task).queued is True


def test_a_lease_must_be_renewed_more_often_than_it_lapses(redis: RedisConnection) -> None:
    with pytest.raises(ValueError, match="renewed more often"):
        AdmissionController(
            redis,
            capacity=1,
            aging=AGING,
            lease=timedelta(seconds=1),
            renew_every=timedelta(seconds=1),
        )


@pytest.mark.parametrize(
    ("rank", "free", "expected"),
    [
        (0, 1, POLL_INTERVAL.total_seconds()),
        (HEAD_WINDOW - 1, 0, POLL_INTERVAL.total_seconds()),
        (HEAD_WINDOW * 2, 0, POLL_INTERVAL.total_seconds() * 2),
        (10_000, 0, MAX_POLL_INTERVAL.total_seconds()),
        (5, -3, POLL_INTERVAL.total_seconds()),
    ],
)
def test_a_waiter_polls_by_its_distance_from_a_slot(rank: int, free: int, expected: float) -> None:
    assert poll_delay(rank, free) == pytest.approx(expected)


def test_the_slowest_poll_is_well_inside_the_stale_horizon() -> None:
    assert MAX_POLL_INTERVAL * 4 <= WAITER_STALE_AFTER
