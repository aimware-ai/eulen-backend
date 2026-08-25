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
"""

from __future__ import annotations

import asyncio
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
from eulen.data.redis import KeyRole, RedisConnection, namespaced_key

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
"""How often a waiting request re-checks its place.

Not a setting. It trades a fixed 50 ms against a model call measured in seconds, so
there is no deployment that wants a different value — and the alternative, a blocking
Redis primitive, cannot express "admit the N highest-priority waiters" without giving up
the global ordering that makes aging work.
"""

WAITER_STALE_AFTER: Final = timedelta(seconds=5)
"""How long a waiter may stop polling before it is treated as gone.

A hundred poll intervals. A process that dies while queued would otherwise hold a place
in the ordering forever, and a place held by nobody is capacity nobody can use.
"""

LEASE_MARGIN: Final = timedelta(seconds=30)
"""How much longer a lease lives than the request timeout it covers.

A lease is a dead-replica reclaim, not a second timeout: it must outlive the longest call
the client itself will allow, or a slow but healthy request would have its slot handed to
somebody else while it was still using it.
"""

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

-- Reclaim slots whose holder died or overran. A lease is scored by its expiry, so this
-- is the whole of the dead-replica story.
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

-- The breaker decides how many slots exist at all (Sec 20.5).
local state = redis.call('HGET', KEYS[4], 'state')
local effective = capacity
if state == 'open' then
  local opened = tonumber(redis.call('HGET', KEYS[4], 'opened_at'))
  if opened == nil or now - opened < cooldown then
    effective = 0
  else
    redis.call('HSET', KEYS[4], 'state', 'half_open')
    state = 'half_open'
    effective = 1
  end
elseif state == 'half_open' then
  effective = 1
end

local granted = 0
if effective > 0 then
  local free = effective - redis.call('ZCARD', KEYS[1])
  if free > 0 then
    -- Rank rather than head: with N slots free, the N highest-priority waiters are all
    -- admitted on this pass. Admitting only the head would cap throughput at one
    -- request per poll interval, which is a bound nobody asked for.
    local rank = redis.call('ZRANK', KEYS[2], waiter)
    if rank ~= false and rank < free then
      redis.call('ZREM', KEYS[2], waiter)
      redis.call('ZREM', KEYS[3], waiter)
      redis.call('ZADD', KEYS[1], now + lease_ms, lease)
      granted = 1
    end
  end
end

for i = 1, 4 do redis.call('PEXPIRE', KEYS[i], ttl) end

-- A missing hash field comes back as `false`, which `tostring` would render as the
-- string "false" and put in a log line as if it were a state.
local reported = 'closed'
if state then reported = state end
return {granted, reported}
"""
"""Reclaim, enqueue, and admit if this waiter's rank is inside the free capacity.

One script, because the three steps have to be atomic against each other: two replicas
reading the same free-slot count and both admitting is precisely the overdraw the credit
buckets' own Lua script exists to prevent (§18.4), one layer up.
"""

_RELEASE: Final = """
redis.call('ZREM', KEYS[1], ARGV[1])
return 1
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

local state = redis.call('HGET', KEYS[1], 'state')

if success == 1 then
  -- A provider that answered is a provider that works. Clearing the whole record rather
  -- than decrementing a count is deliberate: Sec 20.5's breaker is about *repeated*
  -- failure, and a single success is evidence the run of failures ended.
  redis.call('DEL', KEYS[1])
  return 'closed'
end

if state == 'half_open' or state == 'open' then
  -- The probe failed. Straight back to open, with the cooldown starting again.
  redis.call('HSET', KEYS[1], 'state', 'open', 'opened_at', now,
             'failures', threshold, 'window_start', now)
  redis.call('PEXPIRE', KEYS[1], ttl)
  return 'open'
end

local window_start = tonumber(redis.call('HGET', KEYS[1], 'window_start'))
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
  return 'open'
end

redis.call('HSET', KEYS[1], 'state', 'closed',
           'failures', failures, 'window_start', window_start)
redis.call('PEXPIRE', KEYS[1], ttl)
return 'closed'
"""
"""Count one provider outcome against §20.5's breaker."""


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
        lease: timedelta,
        namespace: str = DEFAULT_NAMESPACE,
        failure_threshold: int = BREAKER_FAILURE_THRESHOLD,
        breaker_window: timedelta = BREAKER_WINDOW,
        breaker_cooldown: timedelta = BREAKER_COOLDOWN,
    ) -> None:
        self._connection = connection
        self._capacity = capacity
        self._aging = aging
        self._lease = lease
        self._namespace = namespace
        self._failure_threshold = failure_threshold
        self._breaker_window = breaker_window
        self._breaker_cooldown = breaker_cooldown
        """§20.5's breaker, as parameters with the module's constants as defaults.

        Parameters rather than module globals read at the call site, so that exercising
        the open → half-open → closed cycle is an ordinary construction rather than a
        test that reaches in and rewrites a constant other tests are still reading."""
        self._acquire_script: AsyncScript | None = None
        self._release_script: AsyncScript | None = None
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
        """
        arrived = datetime.now(UTC)
        waiter = str(uuid.uuid4())
        deadline = self.deadline_for(priority, arrived)
        token = str(uuid.uuid4())
        queued = False

        try:
            while True:
                granted, state = await self._attempt(waiter, deadline, token)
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
                await asyncio.sleep(POLL_INTERVAL.total_seconds())
        except BaseException:
            await self._abandon(waiter)
            raise

        try:
            yield Lease(token=token, priority=priority, queued=queued)
        finally:
            await self._release(token)

    async def _attempt(self, waiter: str, deadline: float, token: str) -> tuple[bool, str]:
        raw = await self._script("_acquire_script", _ACQUIRE)(
            keys=[self._key(_LEASES), self._key(_WAITING), self._key(_SEEN), self._key(_BREAKER)],
            args=[
                str(int(datetime.now(UTC).timestamp() * 1000)),
                str(self._capacity),
                str(int(self._lease.total_seconds() * 1000)),
                str(int(self._lease.total_seconds() * 1000) * 10),
                waiter,
                str(int(deadline)),
                token,
                str(int(WAITER_STALE_AFTER.total_seconds() * 1000)),
                str(int(self._breaker_cooldown.total_seconds() * 1000)),
            ],
        )
        granted, state = raw
        return bool(int(granted)), str(state)

    async def _abandon(self, waiter: str) -> None:
        await self._script("_abandon_script", _ABANDON)(
            keys=[self._key(_WAITING), self._key(_SEEN)], args=[waiter]
        )

    async def _release(self, token: str) -> None:
        await self._script("_release_script", _RELEASE)(keys=[self._key(_LEASES)], args=[token])

    async def record_success(self) -> None:
        """The provider answered. Closes §20.5's breaker if it was open."""
        await self._record(success=True)

    async def record_failure(self) -> None:
        """The provider failed or timed out (§20.5).

        Called only for a **transient** failure. A 4xx is Eulen's request being wrong,
        and counting it here would trip the whole admission layer into a queued posture
        over a bug that queueing cannot resolve — which is why `client.translate` sorts
        the two before this is ever reached.
        """
        await self._record(success=False)

    async def _record(self, *, success: bool) -> None:
        state = await self._script("_record_script", _RECORD)(
            keys=[self._key(_BREAKER)],
            args=[
                str(int(datetime.now(UTC).timestamp() * 1000)),
                "1" if success else "0",
                str(self._failure_threshold),
                str(int(self._breaker_window.total_seconds() * 1000)),
                str(
                    int(max(self._breaker_window, self._breaker_cooldown).total_seconds() * 1000)
                    * 4
                ),
            ],
        )
        if str(state) == BreakerState.OPEN.value and not success:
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
