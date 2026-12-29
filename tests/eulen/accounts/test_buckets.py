"""The token buckets, against real Redis and real Postgres (§18.4, §18.7, §18.8, §29.2,
§32.155).

Two Lua scripts and nothing else touch a balance. `_READ` refills both windows of a pool to
the present and answers with them and the purchased-credit balance, taking nothing: it is
what an admission decides from and what a student is shown. `_ADJUST` moves one signed
amount, exactly once per named operation, with no floor. Both need a real broker rather
than a fake, because the properties under test are the scripts' own: that a read takes
nothing, that a move lands once however often and however concurrently it is delivered,
and that neither ever rewinds a bucket's clock.

**§29.2 lists the concurrency test as one that is not optional.** A read deducts nothing,
so what closes the read-then-write gap is no longer one script: admissions for a student
are taken one at a time and bounded in number (`test_admission.py`), and every charge that
follows lands exactly once (here).

The Postgres mirror is exercised for the property §4.4 actually asks of it: a Redis flush
must degrade to a re-read, **never** to granted usage.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from eulen.accounts.buckets import (
    AdjustResult,
    Balances,
    BucketEngine,
    Capacities,
    PoolState,
    ensure_overage,
    overage_purchases_blocked,
    write_back,
)
from eulen.accounts.metering import CreditBucket, OverageBalance, Pool, WebSearchQuota, Window
from eulen.accounts.models import User
from eulen.data.engine import Database
from eulen.data.redis import KeyRole, RedisConnection, namespaced_key
from tests.conftest import until_waiting_on_a_lock

pytestmark = pytest.mark.usefixtures("database", "redis")


@pytest.fixture
def engine(redis: RedisConnection) -> BucketEngine:
    return BucketEngine(redis)


@pytest.fixture
async def account(database: Database) -> uuid.UUID:
    """A fresh account, so every test owns its own Redis keys.

    Keys are namespaced by user id, so distinct accounts cannot collide — which is what
    lets this suite run against the shared development Redis without flushing it. Nothing
    here issues `FLUSHDB`; the instance is shared with Track A.
    """
    async with database.session() as session:
        user = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
        session.add(user)
        await session.flush()
        return user.id


def capacities(five_hour: str, five_day: str) -> Capacities:
    return Capacities(five_hour=Decimal(five_hour), five_day=Decimal(five_day))


async def _forget(redis: RedisConnection, user_id: uuid.UUID) -> None:
    """Drop this account's Redis keys — a targeted stand-in for a flush."""
    keys = [
        namespaced_key(KeyRole.CREDIT_BUCKET, str(user_id), pool.value, window.value)
        for pool in Pool
        for window in Window
    ]
    keys.append(namespaced_key(KeyRole.CREDIT_BUCKET, str(user_id), "overage"))
    await redis.client.delete(*keys)


async def _read(
    engine: BucketEngine,
    database: Database,
    account: uuid.UUID,
    limits: Capacities,
    *,
    at: datetime,
    pool: Pool = Pool.GENERAL,
) -> Balances:
    async with database.session() as session:
        return await engine.read(session, account, pool=pool, capacities=limits, now=at)


async def _land(
    engine: BucketEngine,
    database: Database,
    account: uuid.UUID,
    limits: Capacities,
    amount: str,
    *,
    at: datetime,
    to_overage: bool = False,
    pool: Pool = Pool.GENERAL,
    op_id: str | None = None,
    mirrored: bool = True,
) -> AdjustResult:
    """One signed move, landed and written back — the sequence `movements.apply` runs.

    `adjust` answers with the state the move left behind and changes nothing in Postgres;
    the mirror only learns about it when the caller writes back the rows it held across
    the script. `mirrored=False` leaves that write out, which is what a process that died
    between the script and its commit leaves behind.
    """
    async with database.session() as session:
        rows = (
            await engine.lock_mirror(session, account, pool=pool, capacities=limits, now=at)
            if mirrored
            else None
        )
        result = await engine.adjust(
            session,
            account,
            pool=pool,
            amount=Decimal(amount),
            capacities=limits,
            to_overage=to_overage,
            now=at,
            op_id=op_id or f"test:{uuid.uuid4()}",
        )
        if rows is not None:
            write_back(
                rows,
                to_overage=to_overage,
                state=result.state,
                overage=result.overage,
                capacities=limits,
            )
    return result


async def _persist(
    engine: BucketEngine,
    database: Database,
    account: uuid.UUID,
    pool: Pool,
    limits: Capacities,
    *,
    state: PoolState,
    overage: Decimal,
    at: datetime,
) -> None:
    """Write a state a call left behind into the mirror, as that call's write-back does."""
    async with database.session() as session:
        rows = await engine.lock_mirror(session, account, pool=pool, capacities=limits, now=at)
        write_back(rows, to_overage=False, state=state, overage=overage, capacities=limits)


async def _mirrored_overage(database: Database, user_id: uuid.UUID) -> Decimal:
    async with database.session() as session:
        found = await session.execute(
            select(OverageBalance.balance).where(OverageBalance.user_id == user_id)
        )
        return found.scalar_one()


async def _mirrored_windows(database: Database, user_id: uuid.UUID) -> dict[Window, CreditBucket]:
    async with database.session() as session:
        rows = (
            (await session.execute(select(CreditBucket).where(CreditBucket.user_id == user_id)))
            .scalars()
            .all()
        )
        session.expunge_all()
    return {row.window: row for row in rows}


# ------------------------------------------------------------------- the read ---


async def test_a_fresh_account_starts_with_a_full_bucket(
    engine: BucketEngine, database: Database, account: uuid.UUID
) -> None:
    """A token bucket that started empty would refuse a student's first message for five
    hours."""
    now = datetime.now(UTC)
    read = await _read(engine, database, account, capacities("100", "325"), at=now)

    assert read.state.pool is Pool.GENERAL
    assert read.state.remaining == {
        Window.FIVE_HOURS: Decimal("100"),
        Window.FIVE_DAYS: Decimal("325"),
    }
    assert read.state.capacity == {
        Window.FIVE_HOURS: Decimal("100"),
        Window.FIVE_DAYS: Decimal("325"),
    }
    assert read.overage_remaining == Decimal("0")
    assert not read.state.exhausted


async def test_a_read_takes_nothing_however_often_it_is_asked(
    engine: BucketEngine, database: Database, account: uuid.UUID
) -> None:
    """§32.155: the read an admission decides from deducts nothing, so asking is free and the
    number a student is shown is the number that is checked."""
    now = datetime.now(UTC).replace(microsecond=0)
    limits = capacities("100", "325")
    await _land(engine, database, account, limits, "-40", at=now)
    await _land(engine, database, account, limits, "25", at=now, to_overage=True)

    reads = [await _read(engine, database, account, limits, at=now) for _ in range(5)]

    assert {read.state.remaining[Window.FIVE_HOURS] for read in reads} == {Decimal("60")}
    assert {read.state.remaining[Window.FIVE_DAYS] for read in reads} == {Decimal("285")}
    assert {read.overage_remaining for read in reads} == {Decimal("25")}
    assert {read.state.refilled_to[Window.FIVE_HOURS] for read in reads} == {now}


async def test_a_charge_debits_both_windows(
    engine: BucketEngine, database: Database, account: uuid.UUID
) -> None:
    """§18.4: an action's cost is deducted from **both** windows once it has finished."""
    now = datetime.now(UTC)
    result = await _land(engine, database, account, capacities("100", "325"), "-10", at=now)

    assert result.already_applied is False
    assert result.state.remaining[Window.FIVE_HOURS] == Decimal("90")
    assert result.state.remaining[Window.FIVE_DAYS] == Decimal("315")


async def test_a_charge_has_no_floor_and_the_deficit_is_repaid_by_refill(
    engine: BucketEngine, database: Database, account: uuid.UUID
) -> None:
    """§18.5: an action that cost more than a window had left takes it below zero, and a read
    reports the deficit as it is — never floored, never forgiven — while the ordinary refill
    brings it back through zero. `resets` names the first instant something is left again,
    and a read at that instant finds it."""
    base = datetime.now(UTC).replace(microsecond=0)
    limits = capacities("100", "1000")
    charged = await _land(engine, database, account, limits, "-150", at=base)

    at_once = await _read(engine, database, account, limits, at=base)
    an_hour_on = await _read(engine, database, account, limits, at=base + timedelta(hours=1))
    resets = an_hour_on.state.resets(limits)
    # Fifty credits and the smallest amount there is, at a hundred credits per five hours,
    # counted from the instant the balance is accurate at; up to the millisecond, and one more.
    expected = base + timedelta(hours=2, minutes=30, milliseconds=2)
    just_before = await _read(engine, database, account, limits, at=expected - timedelta(seconds=1))
    at_the_reset = await _read(engine, database, account, limits, at=expected)

    assert charged.state.remaining[Window.FIVE_HOURS] == Decimal("-50")
    assert at_once.state.remaining[Window.FIVE_HOURS] == Decimal("-50")
    assert at_once.state.remaining[Window.FIVE_DAYS] == Decimal("850")
    assert at_once.state.exhausted
    assert at_once.state.resets(limits) == {Window.FIVE_HOURS: expected}
    assert an_hour_on.state.remaining[Window.FIVE_HOURS] == Decimal("-30")
    assert resets == {Window.FIVE_HOURS: expected}
    assert just_before.state.exhausted
    assert not at_the_reset.state.exhausted
    assert at_the_reset.state.resets(limits) == {}


# --------------------------------------------------- §29.2's concurrency test ---


async def test_concurrent_charges_each_land_exactly_once(
    engine: BucketEngine, database: Database, account: uuid.UUID
) -> None:
    """Twenty concurrent charges of 10 against a 100-credit window: every one lands, none
    twice and none lost, so the balance is exactly minus one hundred. A read-then-write
    implementation loses updates under load, which is why the move is one script and why
    this is asserted with genuine concurrency rather than in sequence.

    The bucket is warmed with a read first, so the burst exercises the move rather than
    the cold seed. Cold seeds racing each other are a real path too — see
    `test_a_new_accounts_first_requests_arriving_together_both_succeed`.
    """
    limits = capacities("100", "100")
    now = datetime.now(UTC)
    await _read(engine, database, account, limits, at=now)

    results = await asyncio.gather(
        *(_land(engine, database, account, limits, "-10", at=now) for _ in range(20))
    )

    assert not any(result.already_applied for result in results)
    final = await _read(engine, database, account, limits, at=now)
    assert final.state.remaining[Window.FIVE_HOURS] == Decimal("-100")
    assert final.state.remaining[Window.FIVE_DAYS] == Decimal("-100")
    mirror = await _mirrored_windows(database, account)
    assert mirror[Window.FIVE_HOURS].balance == Decimal("-100")
    assert mirror[Window.FIVE_DAYS].balance == Decimal("-100")


async def test_one_operation_delivered_many_times_at_once_moves_its_amount_once(
    engine: BucketEngine, database: Database, account: uuid.UUID
) -> None:
    """The operation's name is what makes a move exactly-once: twenty concurrent deliveries
    of one charge take it once, and the other nineteen are told it had already landed."""
    limits = capacities("100", "100")
    now = datetime.now(UTC)
    await _read(engine, database, account, limits, at=now)

    results = await asyncio.gather(
        *(
            _land(engine, database, account, limits, "-10", at=now, op_id="settle:delivered-often")
            for _ in range(20)
        )
    )

    assert sum(1 for result in results if not result.already_applied) == 1
    assert {result.state.remaining[Window.FIVE_HOURS] for result in results} == {Decimal("90")}
    final = await _read(engine, database, account, limits, at=now)
    assert final.state.remaining[Window.FIVE_HOURS] == Decimal("90")
    assert final.state.remaining[Window.FIVE_DAYS] == Decimal("90")


async def test_a_new_accounts_first_requests_arriving_together_both_succeed(
    engine: BucketEngine, database: Database, account: uuid.UUID
) -> None:
    """**The cold seed's race, which §33.1 item 2's measurement hit** (2026-09-11:
    `uq_credit_buckets_user_id_window`, and a student's turn failed with it).

    A new account's first requests arrive together — the client reads the budget as the
    student sends — and every one of them finds Redis cold and Postgres empty. Here one
    request has created its rows and not yet committed; the other must wait for it, then
    use those rows, rather than fail on the unique key.
    """
    limits = capacities("100", "325")
    now = datetime.now(UTC)

    async with database.session() as first:
        first.add(
            CreditBucket(
                user_id=account,
                window=Window.FIVE_HOURS,
                balance=Decimal("100"),
                last_refill_at=now,
                capacity=Decimal("100"),
                refill_per_second=limits.refill_per_second(Window.FIVE_HOURS),
            )
        )
        first.add(OverageBalance(user_id=account, balance=Decimal(0)))
        await first.flush()
        racing = asyncio.create_task(_read(engine, database, account, limits, at=now))
        await until_waiting_on_a_lock(database)
    read = await racing

    assert read.state.remaining[Window.FIVE_HOURS] == Decimal("100")
    assert read.state.remaining[Window.FIVE_DAYS] == Decimal("325")
    async with database.session() as session:
        buckets = (
            (await session.execute(select(CreditBucket).where(CreditBucket.user_id == account)))
            .scalars()
            .all()
        )
        overage = (
            (await session.execute(select(OverageBalance).where(OverageBalance.user_id == account)))
            .scalars()
            .all()
        )
    assert {row.window for row in buckets} == set(Window)
    assert len(buckets) == 2
    assert len(overage) == 1


# ------------------------------------------------------- most-restrictive-wins ---


async def test_the_five_hour_window_can_bind_first(
    engine: BucketEngine, database: Database, account: uuid.UUID
) -> None:
    now = datetime.now(UTC)
    limits = capacities("10", "1000")
    result = await _land(engine, database, account, limits, "-10", at=now)

    assert result.state.binding_window is Window.FIVE_HOURS
    assert result.state.exhausted
    assert set(result.state.resets(limits)) == {Window.FIVE_HOURS}


async def test_the_five_day_window_can_bind_first(
    engine: BucketEngine, database: Database, account: uuid.UUID
) -> None:
    """The case an absolute comparison would miss: the 5-day bucket is 3.25x the 5-hour
    one, so "least remaining credits" is almost always the 5-hour window even when the
    5-day budget is the one that has run out. The comparison is by fraction of capacity,
    and a spent 5-day window stops the pool while the 5-hour one is full."""
    now = datetime.now(UTC)
    limits = capacities("100", "325")
    # Spend the 5-day budget down while the 5-hour window keeps refilling.
    for step in range(4):
        await _land(
            engine, database, account, limits, "-100", at=now + timedelta(hours=5 * (step + 1))
        )
    later = await _read(engine, database, account, limits, at=now + timedelta(hours=25))

    assert later.state.remaining[Window.FIVE_HOURS] == Decimal("100")
    assert later.state.remaining[Window.FIVE_DAYS] < 0
    assert later.state.binding_window is Window.FIVE_DAYS
    assert later.state.exhausted
    assert set(later.state.resets(limits)) == {Window.FIVE_DAYS}


# ----------------------------------------------------------------- two pools ---


async def test_the_pools_are_independent_budgets(
    engine: BucketEngine, database: Database, account: uuid.UUID
) -> None:
    """§18.2: two independent budgets, not one combined bar — so a student who is out of
    web search is never told they are out of messages."""
    now = datetime.now(UTC)
    general = capacities("100", "325")
    search = capacities("32", "104")

    spent = await _land(engine, database, account, search, "-32", at=now, pool=Pool.WEB_SEARCH)
    unaffected = await _read(engine, database, account, general, at=now)

    assert spent.state.pool is Pool.WEB_SEARCH
    assert spent.state.exhausted
    assert not unaffected.state.exhausted
    assert unaffected.state.remaining[Window.FIVE_HOURS] == Decimal("100")


async def test_spending_the_general_pool_leaves_the_search_quota_alone(
    engine: BucketEngine, database: Database, account: uuid.UUID
) -> None:
    now = datetime.now(UTC)
    await _land(engine, database, account, capacities("100", "325"), "-100", at=now)
    search = await _read(
        engine, database, account, capacities("32", "104"), at=now, pool=Pool.WEB_SEARCH
    )

    assert search.state.remaining[Window.FIVE_HOURS] == Decimal("32")


# ------------------------------------------------------------------ refill ---


async def test_refill_is_continuous_rather_than_a_reset(
    engine: BucketEngine, database: Database, account: uuid.UUID
) -> None:
    """§18.4: capacity regenerates continuously, not in a lump at a reset instant. That
    is what "rolling window" actually means, and what gives the structure zero boundary
    effect by construction."""
    now = datetime.now(UTC)
    limits = capacities("100", "1000")
    await _land(engine, database, account, limits, "-100", at=now)
    halfway = await _read(
        engine, database, account, limits, at=now + timedelta(hours=2, minutes=30)
    )
    full = await _read(engine, database, account, limits, at=now + timedelta(hours=10))

    assert Decimal("45") < halfway.state.remaining[Window.FIVE_HOURS] < Decimal("55")
    assert full.state.remaining[Window.FIVE_HOURS] == Decimal("100")


async def test_a_window_spent_to_exactly_zero_has_something_again_within_milliseconds(
    engine: BucketEngine, database: Database, account: uuid.UUID
) -> None:
    """§18.8: the reset instant is computable exactly, because a token bucket's refill
    rate is known. This is what lets a block say *when* rather than "try again later" —
    the single sharpest complaint across the whole competitive research. A window taken to
    exactly zero owes only the smallest amount there is."""
    base = datetime.now(UTC).replace(microsecond=0)
    limits = capacities("100", "1000")
    spent = await _land(engine, database, account, limits, "-100", at=base)

    resets = spent.state.resets(limits)
    reopened = await _read(engine, database, account, limits, at=resets[Window.FIVE_HOURS] or base)

    assert spent.state.exhausted
    assert resets == {Window.FIVE_HOURS: base + timedelta(milliseconds=2)}
    assert not reopened.state.exhausted


# ------------------------------------------------------------------ overage ---


async def test_a_move_lands_on_the_ledger_it_names_and_on_no_other(
    engine: BucketEngine, database: Database, account: uuid.UUID
) -> None:
    """§18.7: which ledger pays is decided as an action is admitted, and its charge then
    lands there whole. A charge to purchased credits leaves both windows as they were, so
    spending them never delays a window's own refill; a charge to the windows leaves the
    purchased credits alone."""
    now = datetime.now(UTC).replace(microsecond=0)
    limits = capacities("100", "100")
    await _land(engine, database, account, limits, "500", at=now, to_overage=True)
    await _land(engine, database, account, limits, "-100", at=now)

    from_overage = await _land(engine, database, account, limits, "-100", at=now, to_overage=True)
    after = await _read(engine, database, account, limits, at=now)

    assert from_overage.overage == Decimal("400")
    assert after.overage_remaining == Decimal("400")
    assert after.state.remaining[Window.FIVE_HOURS] == Decimal("0")
    assert after.state.remaining[Window.FIVE_DAYS] == Decimal("0")
    mirror = await _mirrored_windows(database, account)
    assert mirror[Window.FIVE_HOURS].balance == Decimal("0")
    assert await _mirrored_overage(database, account) == Decimal("400")


async def test_the_overage_ledger_is_shared_by_both_pools(
    engine: BucketEngine, database: Database, account: uuid.UUID
) -> None:
    """§18.7 describes one ledger and nothing splits it per pool: a student who has
    bought credits keeps searching against them exactly as they keep messaging."""
    now = datetime.now(UTC)
    general = capacities("100", "325")
    search = capacities("0", "0")
    await _land(engine, database, account, general, "100", at=now, to_overage=True)

    seen_by_search = await _read(engine, database, account, search, at=now, pool=Pool.WEB_SEARCH)
    charged = await _land(
        engine, database, account, search, "-32", at=now, to_overage=True, pool=Pool.WEB_SEARCH
    )
    seen_by_general = await _read(engine, database, account, general, at=now)

    assert seen_by_search.overage_remaining == Decimal("100")
    assert seen_by_search.state.exhausted
    assert seen_by_search.state.resets(search) == {
        Window.FIVE_HOURS: None,
        Window.FIVE_DAYS: None,
    }
    assert charged.overage == Decimal("68")
    assert seen_by_general.overage_remaining == Decimal("68")


async def test_a_grant_on_a_cold_key_seeds_from_the_mirror_and_writes_both(
    engine: BucketEngine, database: Database, redis: RedisConnection, account: uuid.UUID
) -> None:
    """A purchase for an account with no live key adds to the persisted balance, and the
    key and the mirror agree afterwards."""
    now = datetime.now(UTC)
    limits = capacities("100", "1000")
    granted = await _land(
        engine, database, account, limits, "300", at=now, to_overage=True, op_id="grant:cs_cold"
    )
    assert granted.overage == Decimal("300")

    # A second move of zero is not a read that could skip: zero is a real amount, the key
    # is warm now, and the balance a move leaves is the one the next move starts from.
    again = await _land(
        engine,
        database,
        account,
        limits,
        "0",
        at=now,
        to_overage=True,
        op_id="grant:cs_cold_followup",
    )
    assert again.overage == Decimal("300")

    assert await _mirrored_overage(database, account) == Decimal("300")
    live = await redis.client.get(namespaced_key(KeyRole.CREDIT_BUCKET, str(account), "overage"))
    assert live is not None
    assert Decimal(live.decode() if isinstance(live, bytes) else live) == Decimal("300")


async def test_a_grant_on_a_warm_key_adds_to_the_live_balance_not_the_mirror(
    engine: BucketEngine, database: Database, account: uuid.UUID
) -> None:
    """The defect this path exists for: a move reached the live key and its mirror write
    did not happen, so a grant computed from the mirror would resurrect credits already
    spent — and a grant written only to the mirror would be erased by the next charge."""
    now = datetime.now(UTC)
    limits = capacities("0", "0")
    await _land(
        engine, database, account, limits, "500", at=now, to_overage=True, op_id="grant:cs_warm"
    )
    # As a process that died between the script and its commit leaves things: the live
    # key moved, the mirror behind it.
    spent = await _land(
        engine, database, account, limits, "-200", at=now, to_overage=True, mirrored=False
    )
    assert spent.overage == Decimal("300")
    assert await _mirrored_overage(database, account) == Decimal("500")

    moved = await _land(
        engine, database, account, limits, "100", at=now, to_overage=True, op_id="grant:cs_warm_2"
    )
    assert moved.overage == Decimal("400")
    assert await _mirrored_overage(database, account) == Decimal("400")


async def test_purchased_credits_may_go_negative_and_the_next_purchase_settles_it(
    engine: BucketEngine, database: Database, account: uuid.UUID
) -> None:
    """Credits a refunded payment bought and the student already spent, and a charge that
    cost more than was left, are a debt the next purchase settles — never forgiven. The read
    reports the debt as it is, and what a negative balance may start is the admission's to
    refuse (`test_admission.py`)."""
    now = datetime.now(UTC)
    limits = capacities("0", "0")
    granted = await _land(
        engine, database, account, limits, "100", at=now, to_overage=True, op_id="grant:cs_claw"
    )
    await _land(engine, database, account, limits, "-80", at=now, to_overage=True)
    clawed = await _land(
        engine,
        database,
        account,
        limits,
        "-100",
        at=now,
        to_overage=True,
        op_id="refund:pi_claw:100.000000",
    )
    read = await _read(engine, database, account, limits, at=now)
    repaid = await _land(
        engine, database, account, limits, "100", at=now, to_overage=True, op_id="grant:cs_claw_2"
    )

    assert granted.overage == Decimal("100")
    assert clawed.overage == Decimal("-80")
    assert read.overage_remaining == Decimal("-80")
    assert repaid.overage == Decimal("20")


async def test_only_a_lost_dispute_blocks_purchases(database: Database, account: uuid.UUID) -> None:
    async with database.session() as session:
        assert not await overage_purchases_blocked(session, account)
        await ensure_overage(session, account, for_update=True)
        assert not await overage_purchases_blocked(session, account)
        row = (
            (await session.execute(select(OverageBalance).where(OverageBalance.user_id == account)))
            .scalars()
            .one()
        )
        row.purchases_blocked_at = datetime.now(UTC)
    async with database.session() as session:
        assert await overage_purchases_blocked(session, account)


# ------------------------------------------------------- the Postgres mirror ---


@pytest.mark.parametrize(("charge", "left"), [("-100", "0"), ("-150", "-50")])
async def test_a_lost_redis_key_re_reads_from_postgres_rather_than_granting_usage(
    engine: BucketEngine,
    database: Database,
    redis: RedisConnection,
    account: uuid.UUID,
    charge: str,
    left: str,
) -> None:
    """§4.4's rule, and the direction that matters: **a Redis flush must degrade to a
    re-read, never to granted usage.**

    A bucket is spent to zero, or below it, and its Redis keys are dropped. The re-seeded
    balance must come back from Postgres as it was left — not full, and a deficit not
    forgiven.
    """
    now = datetime.now(UTC).replace(microsecond=0)
    limits = capacities("100", "1000")
    await _land(engine, database, account, limits, charge, at=now)

    await _forget(redis, account)

    recovered = await _read(engine, database, account, limits, at=now)
    assert recovered.state.remaining[Window.FIVE_HOURS] == Decimal(left)
    assert recovered.state.exhausted


async def test_the_mirror_writes_both_pools_to_their_own_tables(
    engine: BucketEngine, database: Database, account: uuid.UUID
) -> None:
    """§4.2 gives the two pools two tables, which is what makes the budgets independent
    at the storage layer rather than by convention."""
    now = datetime.now(UTC)
    general = capacities("100", "325")
    search = capacities("32", "104")

    for pool, limits in ((Pool.GENERAL, general), (Pool.WEB_SEARCH, search)):
        read = await _read(engine, database, account, limits, at=now, pool=pool)
        await _persist(
            engine,
            database,
            account,
            pool,
            limits,
            state=read.state,
            overage=read.overage_remaining,
            at=now,
        )

    async with database.session() as session:
        buckets = (
            (await session.execute(select(CreditBucket).where(CreditBucket.user_id == account)))
            .scalars()
            .all()
        )
        quota = (
            (await session.execute(select(WebSearchQuota).where(WebSearchQuota.user_id == account)))
            .scalars()
            .all()
        )

    assert {row.window for row in buckets} == set(Window)
    assert {row.window for row in quota} == set(Window)
    assert {row.capacity for row in buckets} == {Decimal("100"), Decimal("325")}
    assert {row.capacity for row in quota} == {Decimal("32"), Decimal("104")}


async def test_a_tier_change_clamps_the_balance_rather_than_re_granting_it(
    engine: BucketEngine, database: Database, account: uuid.UUID
) -> None:
    """Granting a fresh full bucket on every upgrade would make upgrade-then-downgrade a
    way to mint credits. Clamping means an upgrade gives a higher ceiling and a faster
    refill, which is what a higher tier actually is."""
    now = datetime.now(UTC)
    await _land(engine, database, account, capacities("1000", "3250"), "-100", at=now)
    # Upgrading raises the ceiling; the balance carried forward is what was left.
    upgraded = await _read(engine, database, account, capacities("2000", "6500"), at=now)
    # Downgrading clamps it to the new, smaller ceiling.
    downgraded = await _read(engine, database, account, capacities("50", "160"), at=now)

    assert upgraded.state.remaining[Window.FIVE_HOURS] == Decimal("900")
    assert downgraded.state.remaining[Window.FIVE_HOURS] == Decimal("50")


# ------------------------------------------------------- the refill clock ---


async def test_a_stale_clock_never_rewinds_the_refill_instant(
    engine: BucketEngine, database: Database, account: uuid.UUID
) -> None:
    """A clock behind the bucket's own must leave the instant alone. Writing a bare
    `now` there would rewind the bucket, and every later call would then re-mint the
    refill between the two instants — the balance grows with no spend and no purchase."""
    base = datetime.now(UTC).replace(microsecond=0)
    future = base + timedelta(hours=1)
    stale = base - timedelta(minutes=30)
    limits = capacities("100", "100")

    seeded = await _land(engine, database, account, limits, "-10", at=future)
    rewound = await _land(engine, database, account, limits, "-10", at=stale)
    settled = await _read(engine, database, account, limits, at=future)

    assert seeded.state.refilled_to[Window.FIVE_HOURS] == future
    assert rewound.state.refilled_to[Window.FIVE_HOURS] == future
    assert rewound.state.remaining[Window.FIVE_HOURS] == Decimal("80")
    # The future-dated read finds no refill owed: the bucket was never rewound.
    assert settled.state.remaining[Window.FIVE_HOURS] == Decimal("80")
    assert settled.state.refilled_to[Window.FIVE_HOURS] == future


async def test_a_read_under_a_stale_clock_still_answers_and_rewinds_nothing(
    engine: BucketEngine, database: Database, account: uuid.UUID
) -> None:
    """A read writes both buckets back, so it is held to the rule a move is: a read under
    a clock behind the bucket's own refills nothing, answers with the instant the balance
    is really accurate at, and leaves that instant where it was."""
    base = datetime.now(UTC).replace(microsecond=0)
    future = base + timedelta(hours=1)
    limits = capacities("100", "325")

    await _land(engine, database, account, limits, "-10", at=future)
    stale = await _read(engine, database, account, limits, at=base)
    settled = await _read(engine, database, account, limits, at=future)

    assert stale.state.remaining[Window.FIVE_HOURS] == Decimal("90")
    assert stale.state.refilled_to[Window.FIVE_HOURS] == future
    assert stale.state.refilled_to[Window.FIVE_DAYS] == future
    assert settled.state.remaining[Window.FIVE_HOURS] == Decimal("90")
    assert settled.state.refilled_to[Window.FIVE_HOURS] == future


@pytest.mark.parametrize("call", ["read", "charge"])
async def test_a_stale_seeded_call_refills_only_from_the_seed_instant(
    engine: BucketEngine, database: Database, account: uuid.UUID, call: str
) -> None:
    """A cold key seeded from a mirror row whose instant leads a stale clock: the seed's
    instant is the one that counts — no negative refill, and no rewind."""
    base = datetime.now(UTC).replace(microsecond=0)
    seed_instant = base + timedelta(hours=2)
    limits = capacities("100", "325")

    async with database.session() as session:
        session.add(
            CreditBucket(
                user_id=account,
                window=Window.FIVE_HOURS,
                balance=Decimal("40"),
                last_refill_at=seed_instant,
                capacity=Decimal("100"),
                refill_per_second=limits.refill_per_second(Window.FIVE_HOURS),
            )
        )
        session.add(
            CreditBucket(
                user_id=account,
                window=Window.FIVE_DAYS,
                balance=Decimal("200"),
                last_refill_at=seed_instant,
                capacity=Decimal("325"),
                refill_per_second=limits.refill_per_second(Window.FIVE_DAYS),
            )
        )
        session.add(OverageBalance(user_id=account, balance=Decimal("7")))
        await session.flush()

    if call == "read":
        read = await _read(engine, database, account, limits, at=base)
        state, overage, taken = read.state, read.overage_remaining, Decimal(0)
    else:
        charged = await _land(engine, database, account, limits, "-10", at=base)
        state, overage, taken = charged.state, charged.overage, Decimal(10)

    assert state.remaining[Window.FIVE_HOURS] == Decimal("40") - taken
    assert state.remaining[Window.FIVE_DAYS] == Decimal("200") - taken
    assert state.refilled_to[Window.FIVE_HOURS] == seed_instant
    assert state.refilled_to[Window.FIVE_DAYS] == seed_instant
    assert overage == Decimal("7")


async def test_a_write_back_with_a_stale_instant_never_makes_the_row_lie(
    engine: BucketEngine, database: Database, account: uuid.UUID
) -> None:
    """`write_back` persists the instant the bucket was really left at. Persisting the
    write-back call's own wall clock instead lets a stale settle rewind the row, and the
    next re-seed would mint refill that already happened."""
    base = datetime.now(UTC).replace(microsecond=0)
    future = base + timedelta(hours=1)
    limits = capacities("100", "325")

    charged = await _land(engine, database, account, limits, "-10", at=future, mirrored=False)
    await _persist(
        engine,
        database,
        account,
        Pool.GENERAL,
        limits,
        state=charged.state,
        overage=charged.overage,
        at=base,
    )

    by_window = await _mirrored_windows(database, account)
    assert by_window[Window.FIVE_HOURS].last_refill_at == future
    assert by_window[Window.FIVE_DAYS].last_refill_at == future
    assert by_window[Window.FIVE_HOURS].balance == Decimal("90")


async def test_concurrent_charges_with_skewed_clocks_mint_nothing(
    engine: BucketEngine, database: Database, account: uuid.UUID
) -> None:
    """Twenty concurrent charges of 10 against a 100-credit bucket, half of them under a
    clock an hour behind: whichever order they interleave, all two hundred credits are
    taken and nothing is minted. A rewinding write-back lets a stale charge refill what an
    earlier one took."""
    base = datetime.now(UTC).replace(microsecond=0)
    future = base + timedelta(hours=1)
    limits = capacities("100", "100")
    await _read(engine, database, account, limits, at=future)

    await asyncio.gather(
        *(
            _land(engine, database, account, limits, "-10", at=future if i % 2 else base)
            for i in range(20)
        )
    )

    final = await _read(engine, database, account, limits, at=future)
    assert final.state.remaining[Window.FIVE_HOURS] == Decimal("-100")
    assert final.state.refilled_to[Window.FIVE_HOURS] == future


async def test_adjust_never_rewinds_the_instant_it_found(
    engine: BucketEngine, database: Database, account: uuid.UUID
) -> None:
    """A signed move applied under a stale clock keeps the bucket's own instant. The
    amount lands at the instant it is applied to, and that instant only moves forward."""
    base = datetime.now(UTC).replace(microsecond=0)
    future = base + timedelta(hours=1)
    limits = capacities("100", "325")

    await _read(engine, database, account, limits, at=future)
    await _land(engine, database, account, limits, "-30", at=base, op_id="late:test_rewind:0")
    settled = await _read(engine, database, account, limits, at=future)

    assert settled.state.remaining[Window.FIVE_HOURS] == Decimal("70")
    assert settled.state.refilled_to[Window.FIVE_HOURS] == future


async def test_a_charge_is_not_absorbed_by_the_capacity_clamp(
    engine: BucketEngine, database: Database, account: uuid.UUID
) -> None:
    """The reason `_ADJUST` refills before it applies: a debit taken near capacity at a
    later instant used to land at the stored instant, and the clamp then re-minted it as
    the bucket refilled — an action's charge, or a post-turn debit, silently handed back
    to the student."""
    base = datetime.now(UTC).replace(microsecond=0)
    later = base + timedelta(hours=2, minutes=30)
    limits = capacities("10", "10")

    await _land(engine, database, account, limits, "-2", at=base)
    # Half the 5-hour window later the accrual reaches capacity — and is capped there, so
    # the debit below cannot be re-minted by that clamp.
    await _land(engine, database, account, limits, "-3", at=later, op_id="settle:test_clamp")
    settled = await _read(engine, database, account, limits, at=later)

    assert settled.state.remaining[Window.FIVE_HOURS] == Decimal("7")


async def test_a_return_is_capped_at_the_windows_capacity(
    engine: BucketEngine, database: Database, account: uuid.UUID
) -> None:
    """Only a positive move is capped: what an older release held and hands back
    (`CreditService.return_legacy_holds`) never leaves a window above what the plan gives."""
    now = datetime.now(UTC).replace(microsecond=0)
    limits = capacities("100", "325")
    await _land(engine, database, account, limits, "-10", at=now)

    returned = await _land(engine, database, account, limits, "25", at=now)

    assert returned.state.remaining[Window.FIVE_HOURS] == Decimal("100")
    assert returned.state.remaining[Window.FIVE_DAYS] == Decimal("325")
