"""Admission control, priority with aging, and the circuit breaker (§20, §32.59).

**Load beyond available inference capacity is absorbed by queueing, never a hard
failure** (§20.1). Every inference request passes through here, waits if it must, and is
admitted in priority order — there is no path that refuses a request because the system
is busy.

**The bound is the provider's, so it is held in Redis rather than in a process** (§4.4's
third role). `api` scales horizontally (§30.1), and a per-process semaphore under N
replicas is an N-times-larger bound that changes whenever the platform scales — which is
not a bound at all. What lives in Redis is a set of leases scored by expiry, so a replica
that dies mid-call returns its slot when the lease lapses rather than shrinking capacity
until someone notices.

**A lease is renewed while it is held, so it can never lapse under a live call.** It used to
live a fixed `inference_request_timeout_seconds` + 30 s, but a streamed call is bounded by its
rung's stream deadline instead (`InferenceClient.stream_deadline`, 1,600 to 3,200 s), which is
longer: the capacity simulation
(`eval/launch/capacity_sim/REPORT.md` §4.3) watched 107 requests reach the provider above
its 200-request limit, every one while a stream older than its lease was still running —
the slot had been handed on while the provider still counted it. Now the holder refreshes its
lease every `LEASE_RENEW_INTERVAL`, so a live call keeps its slot however long the call is
allowed to run, and a dead replica's slots return within `LEASE_TTL`.

**Aging is structural, not a timer** (§32.59). A waiting request is ordered by a *virtual
deadline* — the instant it arrived plus a per-class offset — and admitted when its rank
among waiters is inside the free capacity. Escape takes no offset, Mach half, Idle the
full `aging_seconds`. The consequence falls out of the arithmetic rather than out of a
background process nobody runs: an Idle request outranks every Escape request that
arrives more than `aging_seconds` after it, so a busy paid cohort can never indefinitely
block a free-tier student. Without that, "priority queue" degrades into "Idle does not
work during exam week", which is a different product from the one that was decided.

**Priority affects queue position only** — never capability, never reasoning quality,
never tool availability (§20.2). Nothing in this module reads a reasoning setting, a tool
set or an entitlement other than the class itself; coupling priority to capability would
violate §9.5's decoupling requirement by a different route.

**No ETA is computed and no queue position is exposed** (§20.3). `QUEUED` is a bare
event. That is not a rendering choice this module leaves to a client — the number is
never produced, so no future client can render one. This is the correct posture for a
moment that is genuinely unpredictable: a status is never wrong because it never claims
anything specific.

**A tripped breaker queues rather than fails** (§20.5). Repeated provider failures set
capacity to zero for a cooldown, so requests accumulate in the same queue instead of each
receiving its own error; the first request after the cooldown is admitted alone as a
probe, and its outcome closes the breaker or reopens it.

**Only outcomes that carry information move the breaker.** Every outcome is reported with
the lease of the call it belongs to. While the breaker is open, nothing moves it: every call
still finishing was admitted before it opened. While it is half-open, only the probe's outcome
counts. And while it is closed, a success clears the failures only if its call was admitted
after they began. The breaker used to be deleted by any success at all, so during the
simulation's three-minute outage the 90 streams that had started before it closed the breaker
again as they finished. It reopened 1,555 times and 89% of turns failed one by one instead of
queueing (`REPORT.md` §4.4). A failure from a call admitted before the breaker opened no longer
restarts the cooldown either.

**A waiter polls at a rate that matches its distance from a slot.** The head of the queue
polls every `POLL_INTERVAL`, so a freed slot is taken within one interval. A waiter far behind
it polls up to `MAX_POLL_INTERVAL` apart, because its place cannot come up sooner. Every waiter
polling every 50 ms is 4,000 scripts a second for a queue of 200 — load on Redis and on the
very event loops that are streaming answers — and nothing about who is admitted depends on
it, because rank alone decides that.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Final, cast

from redis.commands.core import AsyncScript

from eulen.accounts.entitlements import QueuePriority
from eulen.data.redis import BROKER_UNAVAILABLE, KeyRole, RedisConnection, namespaced_key

logger = logging.getLogger(__name__)

QUEUED_EVENT: Final = "queued"
"""The name of §20.3's event, as it will appear on the SSE stream.

Declared here rather than in the streaming layer because the fact it names is this
module's: the turn was admitted to a queue rather than to the provider. Phase 6 emits it;
Phase 5 decides that it exists, that it is distinct from ordinary latency and from a
usage-limit block, and that it carries nothing.
"""

CLASS_OFFSET: Final[dict[QueuePriority, float]] = {
    QueuePriority.HIGHEST: 0.0,
    QueuePriority.PRIORITY: 0.5,
    QueuePriority.STANDARD: 1.0,
}
"""Each class's share of the aging horizon, as a fraction (§20.2, §32.59).

Escape waits behind nothing that arrived after it; Mach behind anything more than half a
horizon older; Idle behind anything a full horizon older. Three numbers rather than three
queues, because a request's *place* is the only thing priority is allowed to change and a
single ordering makes that structurally true.
"""

POLL_INTERVAL: Final = timedelta(milliseconds=50)
"""How often a waiter at the head of the queue re-checks its place.

Not a setting. It trades a fixed 50 ms against a model call measured in seconds, so
there is no deployment that wants a different value — and the alternative, a blocking
Redis primitive, cannot express "admit the N highest-priority waiters" without giving up
the global ordering that makes aging work.
"""

MAX_POLL_INTERVAL: Final = timedelta(seconds=1)
"""The longest a waiter far down the queue goes between checks.

A fifth of `WAITER_STALE_AFTER`, so a live waiter can never be mistaken for a dead one."""

HEAD_WINDOW: Final = 16
"""How many places behind the free slots a waiter may be and still poll at `POLL_INTERVAL`.

Beyond it, the interval grows with the distance (`poll_delay`). Sixteen is several freed slots'
worth at once — slots return in bursts when a batch of answers finishes — so the waiters that
could be admitted on the next pass are always polling at full rate."""

WAITER_STALE_AFTER: Final = timedelta(seconds=5)
"""How long a waiter may stop polling before it is treated as gone.

A process that dies while queued would otherwise hold a place in the ordering forever, and
a place held by nobody is capacity nobody can use.
"""

LEASE_TTL: Final = timedelta(seconds=60)
"""How long a lease lives without being renewed: how fast a dead replica's slot comes back.

A lease is a dead-replica reclaim, never a timeout on a live call — the holder renews it
every `LEASE_RENEW_INTERVAL` for as long as its call runs, whatever bound that call has."""

LEASE_RENEW_INTERVAL: Final = timedelta(seconds=15)
"""How often a held lease is renewed: four renewals inside one `LEASE_TTL`, so three missed in
a row — a Redis blip, a briefly starved event loop — still lose nothing."""


def poll_delay(rank: int, free: int) -> float:
    """Seconds until a waiter at `rank` checks again, with `free` slots open on its last check.

    `rank - free` is how many waiters must be admitted before this one could be. Within
    `HEAD_WINDOW` of a slot the waiter polls at `POLL_INTERVAL`; further back the interval
    grows in proportion to the distance, up to `MAX_POLL_INTERVAL`.
    """
    behind = rank - max(free, 0)
    if behind < HEAD_WINDOW:
        return POLL_INTERVAL.total_seconds()
    return min(
        MAX_POLL_INTERVAL.total_seconds(),
        POLL_INTERVAL.total_seconds() * behind / HEAD_WINDOW,
    )


BREAKER_FAILURE_THRESHOLD: Final = 5
BREAKER_WINDOW: Final = timedelta(seconds=60)
BREAKER_COOLDOWN: Final = timedelta(seconds=30)
"""§20.5's breaker, as three constants rather than three settings.

Five failures inside a minute is well above the noise of an ordinary transient error and
well below the number of students who would each see their own failure while nobody
notices. Thirty seconds is long enough for a provider blip to pass and short enough that
a recovered provider is not left idle behind a closed door.

Constants because the values are only changeable by deploying, whichever form they take,
and a setting nobody sets is a variable in every environment file for no gain (§32.66's
discipline is that every *variable* is declared, not that every number is a variable).
"""


class BreakerState(StrEnum):
    """Where §20.5's circuit breaker is."""

    CLOSED = "closed"
    """Ordinary operation. Failures are counted; capacity is the provider's."""

    OPEN = "open"
    """Tripped. Capacity is zero and every request queues — which is the whole point:
    §20.5 asks for a queued posture, not for each request to fail individually."""

    HALF_OPEN = "half_open"
    """The cooldown has elapsed. Exactly one request is admitted, and its outcome decides
    whether the door opens or closes again."""


DEFAULT_NAMESPACE: Final = "global"
"""The keyspace one admission layer occupies under `eulen:adm:`.

One namespace means one semaphore, which is what §20.2 asks for: the bound belongs to the
provider, so every replica of one deployment must contend for the same slots. A second
value exists so that two deployments sharing one Redis instance — a staging environment
beside production, or the suite beside either — do not silently share a provider bound
neither of them is sized for. §4.4's instance is already shared with Track A's backend at
the founder's direction, so isolation inside the keyspace is the discipline this codebase
already runs on rather than a new idea.
"""

_LEASES: Final = "leases"
_WAITING: Final = "waiting"
_SEEN: Final = "seen"
_BREAKER: Final = "breaker"


_ACQUIRE: Final = """
local now       = tonumber(ARGV[1])
local capacity  = tonumber(ARGV[2])
local lease_ms  = tonumber(ARGV[3])
local ttl       = tonumber(ARGV[4])
local waiter    = ARGV[5]
local deadline  = tonumber(ARGV[6])
local lease     = ARGV[7]
local stale_ms  = tonumber(ARGV[8])
local cooldown  = tonumber(ARGV[9])

-- Reclaim slots whose holder died: a live holder renews its lease, so only a dead one's
-- lapses. A lease is scored by its expiry, so this is the whole of the dead-replica story.
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)

-- Drop waiters that stopped polling. A place held by a dead process is capacity nobody
-- can use, because rank is what decides admission.
local abandoned = redis.call('ZRANGEBYSCORE', KEYS[3], '-inf', now - stale_ms)
for i = 1, #abandoned do
  redis.call('ZREM', KEYS[2], abandoned[i])
  redis.call('ZREM', KEYS[3], abandoned[i])
end

-- NX on the deadline: re-polling must never reset the wait already accumulated, or
-- aging would restart on every poll and never mature.
redis.call('ZADD', KEYS[2], 'NX', deadline, waiter)
redis.call('ZADD', KEYS[3], now, waiter)

-- The breaker decides how many more calls may start (Sec 20.5).
local state = redis.call('HGET', KEYS[4], 'state')
if state == 'open' then
  local opened = tonumber(redis.call('HGET', KEYS[4], 'opened_at'))
  if opened ~= nil and now - opened >= cooldown then
    redis.call('HSET', KEYS[4], 'state', 'half_open')
    redis.call('HDEL', KEYS[4], 'probe')
    state = 'half_open'
  end
end

local held = redis.call('ZCARD', KEYS[1])
local free = capacity - held
if state == 'open' then
  free = 0
elseif state == 'half_open' then
  -- One probe beside whatever is still running. Calls admitted before the breaker opened
  -- keep their leases until they end, and counting them against the probe's one slot held
  -- it back until the last of them finished, long after the provider had recovered.
  local probe = redis.call('HGET', KEYS[4], 'probe')
  if probe and redis.call('ZSCORE', KEYS[1], probe) then
    free = 0
  else
    free = math.min(free, 1)
  end
end

local rank = redis.call('ZRANK', KEYS[2], waiter)
local granted = 0
-- Rank rather than head: with N slots free, the N highest-priority waiters are all
-- admitted on this pass. Admitting only the head would cap throughput at one request
-- per poll interval, which is a bound nobody asked for.
if free > 0 and rank ~= false and rank < free then
  redis.call('ZREM', KEYS[2], waiter)
  redis.call('ZREM', KEYS[3], waiter)
  redis.call('ZADD', KEYS[1], now + lease_ms, lease)
  granted = 1
  if state == 'half_open' then
    -- The one call admitted while half-open is the probe, and only its outcome decides
    -- the breaker. A probe that ended without reporting (cancelled, refused as a 4xx)
    -- gave its lease back, which is what let this one in, so it is replaced here.
    redis.call('HSET', KEYS[4], 'probe', lease)
  end
end

for i = 1, 4 do redis.call('PEXPIRE', KEYS[i], ttl) end

-- A missing hash field comes back as `false`, which `tostring` would render as the
-- string "false" and put in a log line as if it were a state.
local reported = 'closed'
if state then reported = state end
if rank == false then rank = -1 end
return {granted, reported, rank, free}
"""
"""Reclaim, enqueue, and admit if this waiter's rank is inside the free capacity.

One script, because the three steps have to be atomic against each other: two replicas
reading the same free-slot count and both admitting is precisely the overdraw the credit
buckets' own Lua script exists to prevent (§18.4), one layer up. It also returns the
waiter's rank and the free slots it saw, which is all `poll_delay` needs.
"""

_RENEW: Final = """
if redis.call('ZSCORE', KEYS[1], ARGV[1]) then
  redis.call('ZADD', KEYS[1], 'XX', tonumber(ARGV[2]), ARGV[1])
  redis.call('PEXPIRE', KEYS[1], tonumber(ARGV[3]))
  return 1
end
return 0
"""
"""Push a held lease's expiry out, only if it is still held.

`XX` and the existence check together mean a renewal can never resurrect a lease that was
already reclaimed — that slot has been handed on, and re-adding it would be the overcommit
this module exists to prevent.
"""

_RELEASE: Final = """
redis.call('ZREM', KEYS[1], ARGV[1])
return 1
"""

_STAND_DOWN: Final = """
if redis.call('HGET', KEYS[1], 'probe') == ARGV[1] then
  redis.call('HDEL', KEYS[1], 'probe')
end
return 1
"""
"""A retained call stops being the half-open breaker's probe; its slot stays held.

A probe abandoned in flight reports nothing, so it can decide nothing. Left as the probe while
its slot is kept (`AdmissionController.retain`), it would hold the breaker half-open for as
long as that hold lasts.
"""

_ABANDON: Final = """
redis.call('ZREM', KEYS[1], ARGV[1])
redis.call('ZREM', KEYS[2], ARGV[1])
return 1
"""
"""Remove a waiter that gave up — a cancelled request, a client that disconnected.

Without it a cancelled turn holds its place until `WAITER_STALE_AFTER` elapses, which is
five seconds of capacity spent on somebody who left.
"""

_RECORD: Final = """
local now       = tonumber(ARGV[1])
local success   = tonumber(ARGV[2])
local threshold = tonumber(ARGV[3])
local window    = tonumber(ARGV[4])
local ttl       = tonumber(ARGV[5])
local lease     = ARGV[6]
local admitted  = tonumber(ARGV[7])

local state = redis.call('HGET', KEYS[1], 'state')

if state == 'open' then
  -- Nothing is admitted while the breaker is open, so every outcome arriving now belongs
  -- to a call admitted before it opened. It says nothing about the provider the breaker
  -- has not already concluded: a success must not close it, a failure must not restart
  -- the cooldown.
  return 'open'
end

if state == 'half_open' then
  if redis.call('HGET', KEYS[1], 'probe') ~= lease then
    return 'half_open'
  end
  if success == 1 then
    redis.call('DEL', KEYS[1])
    return 'closed'
  end
  redis.call('HSET', KEYS[1], 'state', 'open', 'opened_at', now,
             'failures', threshold, 'window_start', now)
  redis.call('HDEL', KEYS[1], 'probe')
  redis.call('PEXPIRE', KEYS[1], ttl)
  return 'opened'
end

local window_start = tonumber(redis.call('HGET', KEYS[1], 'window_start'))

if success == 1 then
  -- A call admitted after the run of failures began, and answered, is evidence the run
  -- ended. One admitted before it began is not — it may simply have started first.
  if window_start ~= nil and admitted >= window_start then
    redis.call('DEL', KEYS[1])
  end
  return 'closed'
end

local failures
if window_start == nil or now - window_start > window then
  window_start = now
  failures = 1
else
  failures = (tonumber(redis.call('HGET', KEYS[1], 'failures')) or 0) + 1
end

if failures >= threshold then
  redis.call('HSET', KEYS[1], 'state', 'open', 'opened_at', now,
             'failures', failures, 'window_start', window_start)
  redis.call('PEXPIRE', KEYS[1], ttl)
  return 'opened'
end

redis.call('HSET', KEYS[1], 'state', 'closed',
           'failures', failures, 'window_start', window_start)
redis.call('PEXPIRE', KEYS[1], ttl)
return 'closed'
"""
"""Count one provider outcome against §20.5's breaker, for the call that held `lease`.

Returns the state afterwards, or `opened` when this outcome is the one that opened it."""


@dataclass(frozen=True, slots=True)
class Lease:
    """An admitted request's hold on one unit of provider capacity."""

    token: str
    priority: QueuePriority
    queued: bool
    """Whether this request had to wait.

    The only thing a caller learns about the queue, and deliberately: it is enough to
    decide whether §20.3's event was emitted and carries no number anybody could render
    as a position or an estimate.
    """

    admitted_at: datetime | None = None
    """When the slot was granted — what tells the breaker whether this call's outcome is news
    (`_RECORD`). An instant rather than a number, so nothing here could be rendered as a
    position or an estimate (§20.3)."""


QueuedCallback = Callable[[], Awaitable[None]]
"""Invoked once, the first time a request fails to be admitted immediately (§20.3)."""


class AdmissionController:
    """§20.2's semaphore and priority queue, over the process's shared Redis connection.

    Holds no per-request state. One instance per process, built beside the other runtime
    collaborators so the Lua scripts are registered once rather than on every call.
    """

    def __init__(
        self,
        connection: RedisConnection,
        *,
        capacity: int,
        aging: timedelta,
        lease: timedelta = LEASE_TTL,
        renew_every: timedelta = LEASE_RENEW_INTERVAL,
        namespace: str = DEFAULT_NAMESPACE,
        failure_threshold: int = BREAKER_FAILURE_THRESHOLD,
        breaker_window: timedelta = BREAKER_WINDOW,
        breaker_cooldown: timedelta = BREAKER_COOLDOWN,
    ) -> None:
        self._connection = connection
        self._capacity = capacity
        self._aging = aging
        self._lease = lease
        self._renew_every = renew_every
        if renew_every >= lease:
            raise ValueError("A lease must be renewed more often than it expires.")
        self._namespace = namespace
        self._failure_threshold = failure_threshold
        self._breaker_window = breaker_window
        self._breaker_cooldown = breaker_cooldown
        """§20.5's breaker, as parameters with the module's constants as defaults.

        Parameters rather than module globals read at the call site, so that exercising
        the open → half-open → closed cycle is an ordinary construction rather than a
        test that reaches in and rewrites a constant other tests are still reading."""
        self._retained: dict[str, float] = {}
        self._holding: set[asyncio.Task[None]] = set()
        self._acquire_script: AsyncScript | None = None
        self._renew_script: AsyncScript | None = None
        self._release_script: AsyncScript | None = None
        self._stand_down_script: AsyncScript | None = None
        self._abandon_script: AsyncScript | None = None
        self._record_script: AsyncScript | None = None

    def _key(self, segment: str) -> str:
        """One key in this admission layer's own slice of §4.4's third role."""
        return namespaced_key(KeyRole.ADMISSION, self._namespace, segment)

    def _script(self, attribute: str, source: str) -> AsyncScript:
        """Register a script lazily, once per process.

        Lazily because `RedisConnection` may be unconfigured — a fresh checkout in
        `local` or `test` has no `REDIS_URL` — and building a controller must not be the
        thing that fails.
        """
        registered: AsyncScript | None = getattr(self, attribute)
        if registered is None:
            registered = self._connection.client.register_script(source)
            setattr(self, attribute, registered)
        return registered

    def deadline_for(self, priority: QueuePriority, arrived: datetime) -> float:
        """The virtual deadline this request is ordered by (§32.59).

        Arrival plus the class's share of the aging horizon. Everything the priority
        mechanism does is in this one number, which is what makes "priority affects queue
        position only" checkable rather than merely intended.
        """
        offset = CLASS_OFFSET[priority] * self._aging.total_seconds()
        return arrived.timestamp() * 1000.0 + offset * 1000.0

    @asynccontextmanager
    async def admit(
        self, priority: QueuePriority, *, on_queued: QueuedCallback | None = None
    ) -> AsyncIterator[Lease]:
        """Hold one unit of provider capacity for the duration of the block (§20.2).

        Waits rather than refusing: §20.1 absorbs load by queueing, and there is no
        timeout here for the same reason there is no ETA — a deadline would turn
        saturation back into the hard failure the commitment rules out. A caller that
        gives up cancels this task, and the `finally` below gives the place back.

        While the block runs, the lease is renewed in the background (`_keep`), so it is
        held for exactly as long as the call is, never shorter.
        """
        arrived = datetime.now(UTC)
        waiter = str(uuid.uuid4())
        deadline = self.deadline_for(priority, arrived)
        token = str(uuid.uuid4())
        queued = False

        try:
            while True:
                granted, state, rank, free = await self._attempt(waiter, deadline, token)
                if granted:
                    break
                if not queued:
                    queued = True
                    logger.info(
                        "Inference request queued",
                        extra={"queue_priority": priority.value, "breaker_state": state},
                    )
                    if on_queued is not None:
                        await on_queued()
                await asyncio.sleep(poll_delay(rank, free))
        except BaseException:
            await self._abandon(waiter)
            raise

        admitted_at = datetime.now(UTC)
        keeping = asyncio.create_task(self._keep(token))
        try:
            yield Lease(token=token, priority=priority, queued=queued, admitted_at=admitted_at)
        finally:
            hold = self._retained.pop(token, 0.0)
            if hold > 0:
                holding = asyncio.create_task(self._release_after(token, keeping, hold))
                self._holding.add(holding)
                holding.add_done_callback(self._holding.discard)
            else:
                keeping.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await keeping
                await self._release(token)

    def retain(self, lease: Lease, seconds: float) -> None:
        """Keep `lease`'s slot for `seconds` after its block ends, renewed meanwhile.

        For a call abandoned while the provider may still be generating it — a non-streamed
        request that timed out, or one cancelled by a Stop. Nothing here can tell whether
        the provider stopped counting it when the connection closed, so the slot is not
        handed on until the call could no longer be running (`metered.abandoned_hold`).
        The caller does not wait for it: the hold is released in the background, and lapses
        with the lease if the process dies first.
        """
        if seconds > 0:
            self._retained[lease.token] = max(seconds, self._retained.get(lease.token, 0.0))

    async def _release_after(self, token: str, keeping: asyncio.Task[None], hold: float) -> None:
        try:
            try:
                await self._script("_stand_down_script", _STAND_DOWN)(
                    keys=[self._key(_BREAKER)], args=[token]
                )
            except BROKER_UNAVAILABLE:
                logger.warning("A retained call could not stand down as probe", exc_info=True)
            await asyncio.sleep(hold)
        finally:
            keeping.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await keeping
            await self._release(token)

    async def _keep(self, token: str) -> None:
        """Renew `token`'s lease until cancelled, so a live call never loses its slot.

        A failed renewal is retried on the next tick rather than ending the call: the lease
        outlives three missed renewals. One found already reclaimed is logged and not
        re-added — that slot has been handed on.
        """
        while True:
            await asyncio.sleep(self._renew_every.total_seconds())
            try:
                kept = await self._script("_renew_script", _RENEW)(
                    keys=[self._key(_LEASES)],
                    args=[
                        token,
                        str(int(datetime.now(UTC).timestamp() * 1000) + self._lease_ms()),
                        str(self._lease_ms() * 10),
                    ],
                )
            except BROKER_UNAVAILABLE:
                logger.warning("Admission lease renewal failed; retrying", exc_info=True)
                continue
            if not int(kept):
                logger.warning(
                    "Admission lease was reclaimed while its call was still running",
                    extra={"lease_token": token},
                )
                return

    def _lease_ms(self) -> int:
        return int(self._lease.total_seconds() * 1000)

    async def _attempt(
        self, waiter: str, deadline: float, token: str
    ) -> tuple[bool, str, int, int]:
        raw = await self._script("_acquire_script", _ACQUIRE)(
            keys=[self._key(_LEASES), self._key(_WAITING), self._key(_SEEN), self._key(_BREAKER)],
            args=[
                str(int(datetime.now(UTC).timestamp() * 1000)),
                str(self._capacity),
                str(self._lease_ms()),
                str(self._lease_ms() * 10),
                waiter,
                str(int(deadline)),
                token,
                str(int(WAITER_STALE_AFTER.total_seconds() * 1000)),
                str(int(self._breaker_cooldown.total_seconds() * 1000)),
            ],
        )
        granted, state, rank, free = raw
        return bool(int(granted)), str(state), int(rank), int(free)

    async def _abandon(self, waiter: str) -> None:
        """Withdraw a waiting request's place in the ordering.

        Failure is logged and swallowed: this runs from `admit`'s `except BaseException`
        path, while the cancellation or error that ended the wait is on its way out, and a
        broker error raised here would replace it. The waiter's entry goes stale instead
        and the acquire script drops it (`WAITER_STALE_AFTER`).
        """
        try:
            await self._script("_abandon_script", _ABANDON)(
                keys=[self._key(_WAITING), self._key(_SEEN)], args=[waiter]
            )
        except BROKER_UNAVAILABLE:
            logger.warning(
                "A queued request could not be withdrawn; its entry goes stale", exc_info=True
            )

    async def _release(self, token: str) -> None:
        """Give `token`'s slot back now.

        Failure is logged and swallowed. This is awaited from `admit`'s `finally`, so a
        broker error raised here replaced whatever the call itself was raising — a
        provider failure reaching the caller as a Redis `ConnectionError` — and from
        `_release_after`, whose task would then die with an unretrieved exception. A lease
        that cannot be released lapses with its TTL, which is already how a dead replica's
        slot comes back.
        """
        try:
            await self._script("_release_script", _RELEASE)(keys=[self._key(_LEASES)], args=[token])
        except BROKER_UNAVAILABLE:
            logger.warning(
                "An admission lease could not be released; it lapses with its TTL",
                exc_info=True,
            )

    async def record_success(self, lease: Lease) -> None:
        """The provider answered the call `lease` admitted (§20.5)."""
        await self._record(lease, success=True)

    async def record_failure(self, lease: Lease) -> None:
        """The provider failed or timed out the call `lease` admitted (§20.5).

        Called only for a **transient** failure. A 4xx is Eulen's request being wrong,
        and counting it here would trip the whole admission layer into a queued posture
        over a bug that queueing cannot resolve — which is why `client.translate` sorts
        the two before this is ever reached.
        """
        await self._record(lease, success=False)

    async def _record(self, lease: Lease, *, success: bool) -> None:
        """Move §20.5's breaker by one outcome.

        **Failure is logged and swallowed, because the call it describes has already
        finished.** Every caller reports here from a handler that is about to re-raise or
        return the provider's own outcome, or from the success path immediately after it;
        a broker error escaping this await replaced that outcome with a Redis one — a
        timeout reaching `Turn` as a `ConnectionError`, and in `Turn.stream` the billing
        line after the report never running at all. One sample of the counter is lost in a
        broker outage, which is the most a counter that lives in the broker can keep; the
        ledger keeps what the provider actually did.
        """
        try:
            state = await self._script("_record_script", _RECORD)(
                keys=[self._key(_BREAKER)],
                args=[
                    str(int(datetime.now(UTC).timestamp() * 1000)),
                    "1" if success else "0",
                    str(self._failure_threshold),
                    str(int(self._breaker_window.total_seconds() * 1000)),
                    str(
                        int(
                            max(self._breaker_window, self._breaker_cooldown).total_seconds() * 1000
                        )
                        * 4
                    ),
                    lease.token,
                    str(int((lease.admitted_at or datetime.now(UTC)).timestamp() * 1000)),
                ],
            )
        except BROKER_UNAVAILABLE:
            logger.warning("A breaker outcome could not be recorded", exc_info=True)
            return
        if str(state) == "opened":
            logger.warning(
                "Inference circuit breaker open; admission is in a queued posture",
                extra={"breaker_state": BreakerState.OPEN.value},
            )

    async def breaker_state(self) -> BreakerState:
        """§20.5's breaker, as it stands. Read by tests and by nothing on the hot path."""
        # `hget` is typed as possibly-synchronous by redis-py's shared command mixin;
        # on the async client it always returns an awaitable. The cast narrows the
        # declaration rather than the behaviour.
        stored = await cast(
            "Awaitable[str | None]", self._connection.client.hget(self._key(_BREAKER), "state")
        )
        if stored is None:
            return BreakerState.CLOSED
        return BreakerState(str(stored))

    async def in_flight(self) -> int:
        """How many leases are outstanding — §25.3's queue-depth counterpart.

        Read as a metric, never as a decision: the only place the count may be *acted*
        on is inside the Lua script, where it is read and written atomically.
        """
        client = self._connection.client
        await client.zremrangebyscore(
            self._key(_LEASES), "-inf", int(datetime.now(UTC).timestamp() * 1000)
        )
        return int(await client.zcard(self._key(_LEASES)))

    async def waiting(self) -> int:
        """How many requests are queued — §25.3's queue-depth metric.

        A count for operators, and never a value that reaches a client: §20.3 exposes no
        queue position, so nothing derived from this number may be put in a response.
        """
        return int(await self._connection.client.zcard(self._key(_WAITING)))
