"""The enforcement algorithm: two token buckets per pool, atomic, most-restrictive-wins
(§18.4, §18.5, §18.7, §18.8).

**Why token bucket, restated because it is load-bearing** (§18.4): it is the only
algorithm with **zero boundary effect by construction** — which is what "rolling window"
actually means — it natively supports variable-weight debits, which heterogeneous action
costs require, it is O(1) storage per user per window, and it is the exact mechanism the
reference class Eulen models its overage on already uses.

**The atomicity is the whole design.** Refill, check and deduct happen inside one Redis
Lua script (§18.4), because read-then-write across two round trips is the one real
objection to a token bucket: two concurrent requests both read a balance of 5, both
decide 4 is affordable, and both deduct. The script closes that by construction, and
`tests/eulen/accounts/test_buckets.py` fires concurrent spends at one bucket to prove it
— §29.2 lists that test as one that is not optional.

**Redis is not the system of record** (§4.4). Balances mirror to `credit_buckets` /
`web_search_quota` on settle, and a missing Redis key is re-seeded from Postgres rather
than treated as a full bucket. That ordering matters in one direction only: a Redis
flush must degrade to a re-read, never to granted usage. The seeding is a two-phase call
— attempt, and on `UNINITIALISED` load from Postgres and attempt again — so the warm
path costs one round trip and only a cold key costs two.

**The check order is 5h → 5d → overage** (§18.7), and overage is a third, non-time-based
ledger drawn only after both windows are exhausted. It is topped up by purchase, never
by refill.

**A hard block is computable, not approximate** (§18.8). A token bucket's refill rate is
known, so the exact instant the request would become affordable is arithmetic:
`(cost - balance) / refill_per_second`. That is what lets the refusal carry a real reset
time instead of "try again later", which is the single sharpest complaint the
competitive research found across the whole category.

**Tier changes clamp, they do not re-grant.** When a capacity changes mid-window the
balance is carried forward and clamped to the new ceiling. Granting a fresh full bucket
on every upgrade would make upgrade-then-downgrade a way to mint credits; clamping means
an upgrade gives a higher ceiling and a faster refill, which is what a higher tier
actually is.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Final

from redis.commands.core import AsyncScript
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.metering import (
    WINDOW_SECONDS,
    CreditBucket,
    OverageBalance,
    Pool,
    WebSearchQuota,
    Window,
)
from eulen.data.redis import KeyRole, RedisConnection, namespaced_key

logger = logging.getLogger(__name__)

OVERAGE_SEGMENT: Final = "overage"
"""Key segment for the non-time-based ledger, beside the two windowed buckets."""

KEY_TTL: Final = timedelta(days=10)
"""How long an untouched bucket key survives in Redis.

Twice the longest window, deliberately. A student who has not spent anything for ten
days has a bucket that refilled to capacity days ago, so reclaiming the key costs
nothing: the next request re-seeds from Postgres, and the refill computed from that
row's stale instant arrives at the same full balance. Below one window length this
would instead throw away balances that still had meaning.
"""

BucketRow = CreditBucket | WebSearchQuota
"""Either pool's mirror row.

§4.2 gives the two pools two tables of the same shape, so every read and write below has
to work against both. A union rather than the shared mixin, because the mixin is not a
mapped class and a query cannot be built from it — and rather than `type[Any]`, because
that would hand back an untyped row and lose the columns this module actually reads.
"""


async def _stored(session: AsyncSession, pool: Pool, user_id: uuid.UUID) -> list[BucketRow]:
    """This pool's mirror rows for one account.

    Branching on the pool rather than indexing a table of model classes: a mapped class
    selected out of a dictionary is a mapped class a type checker can only see as its
    base, and the columns below would then be unchecked on the one path where a typo
    silently means a bucket is never refilled.
    """
    if pool is Pool.WEB_SEARCH:
        found = await session.execute(
            select(WebSearchQuota).where(WebSearchQuota.user_id == user_id)
        )
        return list(found.scalars().all())
    general = await session.execute(select(CreditBucket).where(CreditBucket.user_id == user_id))
    return list(general.scalars().all())


async def _ensure_stored(
    session: AsyncSession,
    pool: Pool,
    user_id: uuid.UUID,
    *,
    capacities: Capacities,
    now: datetime,
) -> tuple[dict[Window, BucketRow], OverageBalance]:
    """This account's mirror rows for `pool` and its overage row, created where absent.

    A missing window starts **full at `now`**, which is the only defensible initial
    state: a token bucket that started empty would refuse a student's first message for
    five hours. A missing overage row starts at zero — it is topped up by purchase only.

    **Created with `ON CONFLICT DO NOTHING`, then read back**, the way `reference.py`
    creates its rows. A new account's first requests arrive together — the client reads
    its budget as the student sends — and both find nothing. A plain insert fails the
    second request on the unique key; this one waits for the first to commit, inserts
    nothing, and reads the rows that won, so both requests see one set of buckets.
    """
    stored = {row.window: row for row in await _stored(session, pool, user_id)}
    missing = [window for window in (Window.FIVE_HOURS, Window.FIVE_DAYS) if window not in stored]
    if missing:
        model = WebSearchQuota if pool is Pool.WEB_SEARCH else CreditBucket
        await session.execute(
            insert(model)
            .values(
                [
                    {
                        "id": uuid.uuid4(),
                        "user_id": user_id,
                        "window": window,
                        "balance": capacities.capacity(window),
                        "last_refill_at": now,
                        "capacity": capacities.capacity(window),
                        "refill_per_second": capacities.refill_per_second(window),
                    }
                    for window in missing
                ]
            )
            .on_conflict_do_nothing(index_elements=["user_id", "window"])
        )
        stored = {row.window: row for row in await _stored(session, pool, user_id)}

    overage = await _overage_row(session, user_id)
    if overage is None:
        await session.execute(
            insert(OverageBalance)
            .values(id=uuid.uuid4(), user_id=user_id, balance=Decimal(0))
            .on_conflict_do_nothing(index_elements=["user_id"])
        )
        overage = await _overage_row(session, user_id)

    if overage is None or any(window not in stored for window in missing):  # pragma: no cover
        # Each row was just inserted, or a concurrent writer's insert won.
        raise RuntimeError("A metering mirror row vanished between its insert and its read.")
    return stored, overage


async def overage_purchases_blocked(session: AsyncSession, user_id: uuid.UUID) -> bool:
    """Whether a lost payment dispute has ended this account's overage purchases (§18.7)."""
    row = await _overage_row(session, user_id)
    return row is not None and row.purchases_blocked_at is not None


async def _overage_row(session: AsyncSession, user_id: uuid.UUID) -> OverageBalance | None:
    found = await session.execute(select(OverageBalance).where(OverageBalance.user_id == user_id))
    return found.scalars().first()


class Outcome(StrEnum):
    """What the script decided."""

    UNINITIALISED = "uninitialised"
    """At least one key was missing and no seed was supplied. Not a refusal — the
    caller loads from Postgres and asks again."""

    ALLOWED_FROM_WINDOW = "allowed_from_window"
    """Both windows could afford it, and both were debited (§18.4)."""

    ALLOWED_FROM_OVERAGE = "allowed_from_overage"
    """A window was exhausted and purchased credits covered it (§18.7)."""

    BLOCKED = "blocked"
    """§18.8's hard block. The response carries the binding window and its exact reset
    instant, never a generic error."""


class SpendSource(StrEnum):
    """Which ledgers a spend may draw (§18.7).

    An admission may draw either — windows first, purchased credits once they are spent. A
    stepped action's top-up draws only the source its first hold came from, so every refund
    of that action returns to one ledger and a purchased credit is never silently
    converted into a window's allowance.
    """

    ANY = "any"
    WINDOWS = "windows"
    OVERAGE = "overage"


_SOURCE_ARGUMENT: Final[dict[SpendSource, str]] = {
    SpendSource.ANY: "0",
    SpendSource.WINDOWS: "1",
    SpendSource.OVERAGE: "2",
}


_STATUS_TO_OUTCOME: Final[dict[int, Outcome]] = {
    0: Outcome.UNINITIALISED,
    1: Outcome.ALLOWED_FROM_WINDOW,
    2: Outcome.ALLOWED_FROM_OVERAGE,
    3: Outcome.BLOCKED,
}

_SPEND: Final = """
-- A bucket key is a hash of two fields: 'b', the balance at 't', and 't', the instant
-- that balance was accurate. One character each because they are on the wire on every
-- request.
local function load(key, capacity, rate, now_ms, seeded, seed_balance, seed_ms)
  local stored = redis.call('HMGET', key, 'b', 't')
  local balance, instant
  if stored[1] == false then
    if seeded == 0 then return nil end
    balance, instant = seed_balance, seed_ms
  else
    balance, instant = tonumber(stored[1]), tonumber(stored[2])
  end
  -- The instant this balance will be accurate at is the later of the stored one and
  -- now: a clock behind the stored instant gets no refill and, above all, must not
  -- rewind the clock -- that would hand the next call the same refill a second time.
  local refilled_to = instant
  if now_ms > instant then
    balance = balance + ((now_ms - instant) / 1000.0) * rate
    refilled_to = now_ms
  end
  if balance > capacity then balance = capacity end
  -- No floor: a balance an overrun took below zero refills back through it at the ordinary
  -- rate, and nothing is admitted until it can afford a hold again (Sec 18.6).
  return balance, refilled_to
end

local now_ms       = tonumber(ARGV[1])
local cost         = tonumber(ARGV[2])
local seeded       = tonumber(ARGV[3])
local ttl          = tonumber(ARGV[4])
local cap_a        = tonumber(ARGV[5])
local rate_a       = tonumber(ARGV[6])
local seed_bal_a   = tonumber(ARGV[7])
local seed_ms_a    = tonumber(ARGV[8])
local cap_b        = tonumber(ARGV[9])
local rate_b       = tonumber(ARGV[10])
local seed_bal_b   = tonumber(ARGV[11])
local seed_ms_b    = tonumber(ARGV[12])
local seed_overage = tonumber(ARGV[13])
local source       = tonumber(ARGV[14])

local balance_a, refilled_a = load(KEYS[1], cap_a, rate_a, now_ms, seeded, seed_bal_a, seed_ms_a)
local balance_b, refilled_b = load(KEYS[2], cap_b, rate_b, now_ms, seeded, seed_bal_b, seed_ms_b)
if balance_a == nil or balance_b == nil then
  -- The uninitialised shape mirrors the six-element answer below; keeping the two in
  -- step is what lets the caller unpack one layout on every path.
  return {0, '0', '0', '0', '0', '0'}
end

local overage = redis.call('GET', KEYS[3])
local overage_missing = (overage == false)
if overage_missing then
  if seeded == 0 then return {0, '0', '0', '0', '0', '0'} end
  overage = seed_overage
else
  overage = tonumber(overage)
end

local status
if source ~= 2 and balance_a >= cost and balance_b >= cost then
  -- Most-restrictive-wins: admitted only if BOTH windows can afford it, and debited
  -- from both on success (Sec 18.4).
  balance_a = balance_a - cost
  balance_b = balance_b - cost
  status = 1
elseif source ~= 1 and overage >= cost then
  -- Sec 18.7's check order: 5h bucket, then 5d bucket, then the overage ledger. The
  -- windows are left untouched -- an exhausted window is exhausted, and spending
  -- purchased credits must not push a bucket negative and delay its own refill.
  overage = overage - cost
  status = 2
else
  status = 3
end

-- Written on every path, including the refusal. A refused request still advanced both
-- buckets' clocks by refilling them, and discarding that would mean a client retrying
-- in a tight loop never accumulates the refill it is waiting for. The instant written
-- is the effective one -- never a bare now_ms, which a stale clock would use to rewind
-- the bucket and mint back what was just spent.
redis.call('HSET', KEYS[1], 'b', string.format('%.6f', balance_a), 't', refilled_a)
redis.call('HSET', KEYS[2], 'b', string.format('%.6f', balance_b), 't', refilled_b)
redis.call('PEXPIRE', KEYS[1], ttl)
redis.call('PEXPIRE', KEYS[2], ttl)
if overage_missing or status == 2 then
  -- The overage ledger has no clock, so it is written only when it changed (or when it
  -- was just seeded); rewriting an unchanged value on every spend would refresh its TTL
  -- for nothing.
  redis.call('SET', KEYS[3], string.format('%.6f', overage), 'PX', ttl)
end

return {
  status,
  string.format('%.6f', balance_a),
  string.format('%.6f', balance_b),
  string.format('%.6f', overage),
  string.format('%.0f', refilled_a),
  string.format('%.0f', refilled_b)
}
"""
"""Refill, check and deduct across one pool's two windows and the overage ledger.

One script, because §18.4 requires the three steps to be atomic and because
most-restrictive-wins is a property of the *pair* — evaluating the windows in two calls
would admit a request that only one of them could afford.

Balances are written back as fixed six-decimal strings rather than as Lua numbers, so a
small balance never reaches Redis in scientific notation and come back as an unparseable
`1e-06`.

**The refill instant is monotone.** Each key's `t` only ever moves forward, to the later
of what is stored and the caller's clock: a request whose clock is behind the stored
instant refills nothing and leaves the instant alone. Writing a bare `now_ms` there would
let one stale clock rewind the bucket, and every later call would then re-mint the refill
between the two instants — the balance grows with no spend and no purchase. The answer
carries both effective instants back so the Postgres mirror can persist what was actually
written rather than what the wall clock happened to say at mirror time.
"""

_ADJUST: Final = """
local ttl          = tonumber(ARGV[1])
local amount       = tonumber(ARGV[2])
local now_ms       = tonumber(ARGV[3])
local cap_a        = tonumber(ARGV[4])
local rate_a       = tonumber(ARGV[5])
local cap_b        = tonumber(ARGV[6])
local rate_b       = tonumber(ARGV[7])
local to_overage   = tonumber(ARGV[8])
local seeded       = tonumber(ARGV[9])
local seed_bal_a   = tonumber(ARGV[10])
local seed_ms_a    = tonumber(ARGV[11])
local seed_bal_b   = tonumber(ARGV[12])
local seed_ms_b    = tonumber(ARGV[13])
local seed_overage = tonumber(ARGV[14])

if to_overage == 1 then
  local overage = redis.call('GET', KEYS[3])
  if overage == false then
    if seeded == 0 then return 0 end
    overage = seed_overage
  end
  redis.call('SET', KEYS[3], string.format('%.6f', tonumber(overage) + amount), 'PX', ttl)
  return 1
end

local keys   = {KEYS[1], KEYS[2]}
local caps   = {cap_a, cap_b}
local rates  = {rate_a, rate_b}
local seeds  = {{seed_bal_a, seed_ms_a}, {seed_bal_b, seed_ms_b}}
local stored = {}
for i = 1, 2 do
  stored[i] = redis.call('HMGET', keys[i], 'b', 't')
  if stored[i][1] == false and seeded == 0 then return 0 end
end
for i = 1, 2 do
  local balance, instant
  if stored[i][1] == false then
    balance, instant = seeds[i][1], seeds[i][2]
  else
    balance, instant = tonumber(stored[i][1]), tonumber(stored[i][2])
  end
  local refilled_to = instant
  if now_ms > instant then
    balance = balance + ((now_ms - instant) / 1000.0) * rates[i]
    refilled_to = now_ms
  end
  -- The accrual is capped before the amount lands: a bucket never exceeded capacity at
  -- any instant, so a debit must not be re-minted by the clamp afterwards.
  if balance > caps[i] then balance = caps[i] end
  balance = balance + amount
  if balance > caps[i] then balance = caps[i] end
  redis.call('HSET', keys[i], 'b', string.format('%.6f', balance), 't', refilled_to)
  redis.call('PEXPIRE', keys[i], ttl)
end
return 1
"""
"""Move a signed amount into or out of whichever ledger an action drew (§18.5, §18.6).

Positive returns an unused hold; negative charges what an action cost beyond its hold, or
post-turn work beyond its retention. Only a return is capped at capacity; a charge has no
floor, because a student bears what their action cost (founder, 2026-09-27).

**Refill, then apply, then clamp.** The amount lands at the instant it is applied, after
the refill owed to the present has accrued. Applying it at a stored instant instead is
*not* arithmetically the same under the capacity clamp: a debit taken near capacity would
be re-minted by the clamp as the bucket refilled, silently absorbing what an action cost
beyond its hold (or a post-turn charge) — the student would be handed back the debit. The
accrual itself is capped before the amount for the same reason: a bucket never exceeds
capacity at any instant.

**The instant written is monotone** — the later of the stored one and `now`, exactly as
`_SPEND` writes it. A stale clock must not rewind the bucket and mint the same refill
twice; a clock ahead of the stored instant keeps its lead rather than being told it is
earlier than the state it is correcting.

**A missing key is seeded from Postgres, never from the amount.** Inventing a key from a
refund would be Redis granting usage (§4.4); dropping the amount — what this script did
before, returning 0 on a missing key — lost the refund outright, because the mirror that
follows re-seeded from the row the refund never reached. So the call is two-phase like
`_SPEND`: attempt, and on a missing key load the seed and attempt again.
"""


@dataclass(frozen=True, slots=True)
class Capacities:
    """One pool's two capacities for one tier, and the refill rates they imply."""

    five_hour: Decimal
    five_day: Decimal

    def capacity(self, window: Window) -> Decimal:
        return self.five_hour if window is Window.FIVE_HOURS else self.five_day

    def refill_per_second(self, window: Window) -> Decimal:
        """`capacity / window_seconds` — §18.4's continuous refill rate."""
        return self.capacity(window) / Decimal(WINDOW_SECONDS[window])


@dataclass(frozen=True, slots=True)
class PoolState:
    """What a pool's budget looks like right now, for §18.8's disclosure."""

    pool: Pool
    remaining: dict[Window, Decimal]
    capacity: dict[Window, Decimal]
    refilled_to: dict[Window, datetime]
    """The instant each balance is accurate at — what the bucket's clock actually holds.

    Never earlier than the caller's own clock: the scripts only move an instant forward
    (see `_SPEND`). Reading this back is what lets `mirror` persist the instant the
    bucket was really left at, rather than the wall clock at mirror time, which a stale
    settle would otherwise use to rewind the row."""

    @property
    def binding_window(self) -> Window:
        """The window with the least headroom — the one that will refuse first.

        Compared as a fraction of capacity rather than in absolute credits, because the
        5-day bucket is 3.25x the 5-hour one: an absolute comparison would name the
        5-hour window as binding almost always, including when the 5-day budget is the
        one actually about to run out.
        """
        five_hour, five_day = Window.FIVE_HOURS, Window.FIVE_DAYS
        return five_hour if self._fraction(five_hour) <= self._fraction(five_day) else five_day

    def _fraction(self, window: Window) -> Decimal:
        capacity = self.capacity[window]
        if capacity <= 0:
            return Decimal(0)
        return self.remaining[window] / capacity

    def reset_at(self, cost: Decimal, capacities: Capacities) -> datetime | None:
        """When this pool could next afford `cost`, exactly (§18.8).

        Counted from `refilled_to`, not from the caller's clock: the balances are
        accurate at that instant, so the refill that closes the shortfall cannot arrive
        before it — a bucket whose clock leads a skewed caller would otherwise be
        promised an instant it is not yet at.

        `None` when the cost exceeds a window's entire capacity — a Deep Research run
        against an Idle allowance never becomes affordable by waiting, and reporting a
        reset instant for it would be a promise the refill cannot keep. That case is a
        tier gate, not a usage block, and the caller says so.
        """
        latest: datetime | None = None
        for window in (Window.FIVE_HOURS, Window.FIVE_DAYS):
            shortfall = cost - self.remaining[window]
            if shortfall <= 0:
                continue
            if cost > self.capacity[window]:
                return None
            rate = capacities.refill_per_second(window)
            if rate <= 0:
                return None
            at = self.refilled_to[window] + timedelta(seconds=float(shortfall / rate))
            latest = at if latest is None or at > latest else latest
        return latest


@dataclass(frozen=True, slots=True)
class SpendResult:
    """The outcome of one check-and-deduct, with everything §18.8 asks a refusal to
    carry."""

    outcome: Outcome
    pool: Pool
    state: PoolState
    overage_remaining: Decimal

    @property
    def from_overage(self) -> bool:
        """Whether purchased credits paid for this, which is what a refund must know."""
        return self.outcome is Outcome.ALLOWED_FROM_OVERAGE


_ADJUST_OVERAGE: Final = """
local current = redis.call('GET', KEYS[1])
if current == false then current = ARGV[3] end
local updated = string.format('%.6f', tonumber(current) + tonumber(ARGV[2]))
redis.call('SET', KEYS[1], updated, 'PX', tonumber(ARGV[1]))
return updated
"""
"""Move a signed amount into or out of the overage ledger and return the new balance.

Seeded from the caller's locked Postgres row when the key is cold, in the same atomic step
as the move — so a spend that seeds the key concurrently either runs first (and this adds
to what it seeded) or finds the key this wrote. Either order leaves Redis and the mirror
agreeing, which a Postgres-only write cannot: the next settle mirrors Redis back over it.
"""


def _bucket_key(user_id: uuid.UUID, pool: Pool, window: Window) -> str:
    return namespaced_key(KeyRole.CREDIT_BUCKET, str(user_id), pool.value, window.value)


def _overage_key(user_id: uuid.UUID) -> str:
    return namespaced_key(KeyRole.CREDIT_BUCKET, str(user_id), OVERAGE_SEGMENT)


@dataclass(frozen=True, slots=True)
class _Seed:
    """A pool's persisted state, read from Postgres when Redis has none."""

    balance: dict[Window, Decimal]
    instant: dict[Window, datetime]
    overage: Decimal


class BucketEngine:
    """The check-and-deduct path, over the process's shared Redis connection.

    Holds no per-user state. One instance per process, built beside the other runtime
    collaborators, so the Lua scripts are registered once rather than on every request.
    """

    def __init__(self, connection: RedisConnection) -> None:
        self._connection = connection
        self._spend_script: AsyncScript | None = None
        self._adjust_script: AsyncScript | None = None
        self._overage_script: AsyncScript | None = None

    @property
    def connection(self) -> RedisConnection:
        """The process's Redis connection, for the metering state that sits beside the
        buckets — the spend fuse (`eulen.accounts.fuse`)."""
        return self._connection

    def _spend_lua(self) -> AsyncScript:
        if self._spend_script is None:
            self._spend_script = self._connection.client.register_script(_SPEND)
        return self._spend_script

    def _adjust_lua(self) -> AsyncScript:
        if self._adjust_script is None:
            self._adjust_script = self._connection.client.register_script(_ADJUST)
        return self._adjust_script

    def _overage_lua(self) -> AsyncScript:
        if self._overage_script is None:
            self._overage_script = self._connection.client.register_script(_ADJUST_OVERAGE)
        return self._overage_script

    async def adjust_overage(
        self, session: AsyncSession, user_id: uuid.UUID, amount: Decimal
    ) -> Decimal:
        """Grant (positive) or claw back (negative) purchased credits; return the balance
        (§18.7).

        The one way a purchase moves the overage ledger, because the live balance is the
        Redis key and Postgres is its mirror (§4.4): a grant written to the mirror alone is
        invisible to enforcement while the key lives, and erased by the next settle's
        mirror. The mirror row is locked for the move and written with the balance Redis
        answered, in the caller's transaction.

        A clawback may take the balance below zero — credits a refunded or disputed payment
        bought and the student already spent. A negative balance simply cannot pay for
        anything (`spend` draws overage only where it covers the cost), so the debt is
        settled by the next purchase rather than forgiven.
        """
        await session.execute(
            insert(OverageBalance)
            .values(id=uuid.uuid4(), user_id=user_id, balance=Decimal(0))
            .on_conflict_do_nothing(index_elements=["user_id"])
        )
        row = (
            (
                await session.execute(
                    select(OverageBalance)
                    .where(OverageBalance.user_id == user_id)
                    .with_for_update()
                )
            )
            .scalars()
            .one()
        )
        if amount == 0:
            return row.balance
        updated = await self._overage_lua()(
            keys=[_overage_key(user_id)],
            args=[str(int(KEY_TTL.total_seconds() * 1000)), str(amount), str(row.balance)],
        )
        row.balance = Decimal(str(updated))
        await session.flush()
        return row.balance

    async def spend(
        self,
        session: AsyncSession,
        user_id: uuid.UUID,
        *,
        pool: Pool,
        cost: Decimal,
        capacities: Capacities,
        now: datetime,
        source: SpendSource = SpendSource.ANY,
    ) -> SpendResult:
        """Check `cost` against both of `pool`'s windows and deduct, or refuse (§18.4).

        Two phases, and only a cold key pays for the second: the script is attempted
        without seeds, and a missing key comes back as `UNINITIALISED` rather than as a
        full bucket. Only then is Postgres read — or the mirror rows created, for an
        account that has never spent anything — and the script attempted again.
        """
        result = await self._invoke(user_id, pool, cost, capacities, now, source, seed=None)
        if result.outcome is not Outcome.UNINITIALISED:
            return result

        seed = await self._load_seed(session, user_id, pool, capacities, now)
        result = await self._invoke(user_id, pool, cost, capacities, now, source, seed=seed)
        if result.outcome is Outcome.UNINITIALISED:  # pragma: no cover — seeded call
            raise RuntimeError("A seeded bucket call still reported uninitialised state.")
        return result

    async def _invoke(
        self,
        user_id: uuid.UUID,
        pool: Pool,
        cost: Decimal,
        capacities: Capacities,
        now: datetime,
        source: SpendSource,
        *,
        seed: _Seed | None,
    ) -> SpendResult:
        now_ms = int(now.timestamp() * 1000)
        arguments: list[str] = [
            str(now_ms),
            str(cost),
            "1" if seed is not None else "0",
            str(int(KEY_TTL.total_seconds() * 1000)),
        ]
        for window in (Window.FIVE_HOURS, Window.FIVE_DAYS):
            seed_balance = seed.balance[window] if seed is not None else Decimal(0)
            seed_instant = seed.instant[window] if seed is not None else now
            arguments.extend(
                [
                    str(capacities.capacity(window)),
                    str(capacities.refill_per_second(window)),
                    str(seed_balance),
                    str(int(seed_instant.timestamp() * 1000)),
                ]
            )
        arguments.append(str(seed.overage if seed is not None else Decimal(0)))
        arguments.append(_SOURCE_ARGUMENT[source])

        raw = await self._spend_lua()(
            keys=[
                _bucket_key(user_id, pool, Window.FIVE_HOURS),
                _bucket_key(user_id, pool, Window.FIVE_DAYS),
                _overage_key(user_id),
            ],
            args=arguments,
        )
        status, five_hour, five_day, overage, instant_a, instant_b = raw
        return SpendResult(
            outcome=_STATUS_TO_OUTCOME[int(status)],
            pool=pool,
            state=PoolState(
                pool=pool,
                remaining={
                    Window.FIVE_HOURS: Decimal(str(five_hour)),
                    Window.FIVE_DAYS: Decimal(str(five_day)),
                },
                capacity={
                    Window.FIVE_HOURS: capacities.five_hour,
                    Window.FIVE_DAYS: capacities.five_day,
                },
                refilled_to={
                    Window.FIVE_HOURS: datetime.fromtimestamp(int(instant_a) / 1000, tz=UTC),
                    Window.FIVE_DAYS: datetime.fromtimestamp(int(instant_b) / 1000, tz=UTC),
                },
            ),
            overage_remaining=Decimal(str(overage)),
        )

    async def adjust(
        self,
        session: AsyncSession,
        user_id: uuid.UUID,
        *,
        pool: Pool,
        amount: Decimal,
        capacities: Capacities,
        to_overage: bool,
        now: datetime,
    ) -> None:
        """Apply a signed `amount` to whichever ledger an action drew (§18.5, §18.6).

        Positive returns an unused hold; negative charges what an action cost beyond what
        it held. Zero is a no-op. Seeded from Postgres on a cold key, exactly as `spend` is.
        """
        if amount == 0:
            return
        if await self._invoke_adjust(user_id, pool, amount, capacities, to_overage, now, seed=None):
            return
        seed = await self._load_seed(session, user_id, pool, capacities, now)
        if not await self._invoke_adjust(
            user_id, pool, amount, capacities, to_overage, now, seed=seed
        ):
            raise RuntimeError(
                "A seeded adjustment still reported uninitialised state."
            )  # pragma: no cover

    async def _invoke_adjust(
        self,
        user_id: uuid.UUID,
        pool: Pool,
        amount: Decimal,
        capacities: Capacities,
        to_overage: bool,
        now: datetime,
        *,
        seed: _Seed | None,
    ) -> bool:
        windows = (Window.FIVE_HOURS, Window.FIVE_DAYS)
        arguments: list[str] = [
            str(int(KEY_TTL.total_seconds() * 1000)),
            str(amount),
            str(int(now.timestamp() * 1000)),
            str(capacities.five_hour),
            str(capacities.refill_per_second(Window.FIVE_HOURS)),
            str(capacities.five_day),
            str(capacities.refill_per_second(Window.FIVE_DAYS)),
            "1" if to_overage else "0",
            "1" if seed is not None else "0",
        ]
        for window in windows:
            arguments.extend(
                [
                    str(seed.balance[window] if seed is not None else Decimal(0)),
                    str(int(seed.instant[window].timestamp() * 1000)) if seed is not None else "0",
                ]
            )
        arguments.append(str(seed.overage if seed is not None else Decimal(0)))
        applied = await self._adjust_lua()(
            keys=[
                _bucket_key(user_id, pool, Window.FIVE_HOURS),
                _bucket_key(user_id, pool, Window.FIVE_DAYS),
                _overage_key(user_id),
            ],
            args=arguments,
        )
        return bool(int(applied))

    async def read(
        self,
        session: AsyncSession,
        user_id: uuid.UUID,
        *,
        pool: Pool,
        capacities: Capacities,
        now: datetime,
    ) -> SpendResult:
        """Current balances without spending anything (§18.8's first obligation).

        Implemented as a spend of zero rather than as a second code path. Remaining
        budget has to be queryable at any time and is returned on every generation
        response, so it is read constantly — and a separate read that computed refill
        its own way is a second answer to the same question, which would eventually
        disagree with the one enforcement uses.
        """
        return await self.spend(
            session, user_id, pool=pool, cost=Decimal(0), capacities=capacities, now=now
        )

    async def _load_seed(
        self,
        session: AsyncSession,
        user_id: uuid.UUID,
        pool: Pool,
        capacities: Capacities,
        now: datetime,
    ) -> _Seed:
        """Read the Postgres mirror, creating full buckets for an account with none."""
        stored, overage = await _ensure_stored(
            session, pool, user_id, capacities=capacities, now=now
        )
        windows = (Window.FIVE_HOURS, Window.FIVE_DAYS)
        return _Seed(
            balance={window: stored[window].balance for window in windows},
            instant={window: stored[window].last_refill_at for window in windows},
            overage=overage.balance,
        )

    async def mirror(
        self,
        session: AsyncSession,
        user_id: uuid.UUID,
        *,
        pool: Pool,
        state: PoolState,
        overage: Decimal,
        capacities: Capacities,
        now: datetime,
    ) -> None:
        """Write the current balances back to Postgres (§18.4, §4.4).

        Called on settle rather than on every check. §18.4 asks for the mirror so that a
        Redis flush "degrades to a Postgres re-read rather than granting unlimited
        usage", and settle-time is the point at which the number being mirrored is a
        real one — mirroring at reservation time would persist a balance that the very
        next operation is about to correct.
        """
        stored, balance_row = await _ensure_stored(
            session, pool, user_id, capacities=capacities, now=now
        )

        for window in (Window.FIVE_HOURS, Window.FIVE_DAYS):
            row = stored[window]
            row.balance = state.remaining[window]
            # The instant the bucket was really left at, not this call's wall clock: a
            # settle running under a stale clock must not rewind the row and make the
            # next re-seed mint refill that already happened.
            row.last_refill_at = state.refilled_to[window]
            row.capacity = capacities.capacity(window)
            row.refill_per_second = capacities.refill_per_second(window)

        balance_row.balance = overage
        await session.flush()
