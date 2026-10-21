"""The token-bucket enforcement algorithm, against real Redis and real Postgres
(§18.4, §18.7, §18.8, §29.2).

**§29.2 lists the concurrency test as one that is not optional**, and it is the reason
this module needs a real broker rather than a fake: the property under test is that
refill, check and deduct happen atomically, and an in-memory double would be testing the
double's atomicity rather than the Lua script's. Two concurrent requests both reading a
balance of 5, both deciding 4 is affordable, and both deducting is the one real objection
to a token bucket — so it is asserted, not reasoned about.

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
    BucketEngine,
    Capacities,
    Outcome,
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


# ------------------------------------------------------------------- admission ---


async def test_a_fresh_account_starts_with_a_full_bucket(
    engine: BucketEngine, database: Database, account: uuid.UUID
) -> None:
    """A token bucket that started empty would refuse a student's first message for five
    hours."""
    now = datetime.now(UTC)
    async with database.session() as session:
        state = await engine.read(
            session, account, pool=Pool.GENERAL, capacities=capacities("100", "325"), now=now
        )
    assert state.state.remaining[Window.FIVE_HOURS] == Decimal("100")
    assert state.state.remaining[Window.FIVE_DAYS] == Decimal("325")


async def test_a_spend_debits_both_windows(
    engine: BucketEngine, database: Database, account: uuid.UUID
) -> None:
    """§18.4: a request's credit-weighted cost is checked against **both** windows and
    deducted from both on success."""
    now = datetime.now(UTC)
    async with database.session() as session:
        result = await engine.spend(
            session,
            account,
            pool=Pool.GENERAL,
            cost=Decimal("10"),
            capacities=capacities("100", "325"),
            now=now,
        )
    assert result.outcome is Outcome.ALLOWED_FROM_WINDOW
    assert result.state.remaining[Window.FIVE_HOURS] == Decimal("90")
    assert result.state.remaining[Window.FIVE_DAYS] == Decimal("315")


# --------------------------------------------------- §29.2's concurrency test ---


async def test_concurrent_requests_cannot_overdraw_a_bucket(
    engine: BucketEngine, database: Database, account: uuid.UUID
) -> None:
    """§29.2's non-optional test, and the whole reason the deduct is a Lua script.

    Twenty concurrent spends of 10 credits against a 100-credit window: exactly ten may
    be admitted, and the balance must land on exactly zero. A read-then-write
    implementation passes this intermittently and fails it under load, which is why it
    is asserted with genuine concurrency rather than in sequence.

    The bucket is warmed with a zero-cost read first, so the burst exercises the deduct
    rather than the cold seed. Cold seeds racing each other are a real path too — see
    `test_a_new_accounts_first_requests_arriving_together_both_succeed`.
    """
    limits = capacities("100", "100")
    now = datetime.now(UTC)
    async with database.session() as session:
        await engine.read(session, account, pool=Pool.GENERAL, capacities=limits, now=now)

    async def attempt() -> Outcome:
        async with database.session() as session:
            result = await engine.spend(
                session,
                account,
                pool=Pool.GENERAL,
                cost=Decimal("10"),
                capacities=limits,
                now=now,
            )
            return result.outcome

    outcomes = await asyncio.gather(*(attempt() for _ in range(20)))

    admitted = sum(1 for outcome in outcomes if outcome is Outcome.ALLOWED_FROM_WINDOW)
    blocked = sum(1 for outcome in outcomes if outcome is Outcome.BLOCKED)
    assert admitted == 10
    assert blocked == 10

    async with database.session() as session:
        final = await engine.read(session, account, pool=Pool.GENERAL, capacities=limits, now=now)
    assert final.state.remaining[Window.FIVE_HOURS] == Decimal("0")
    assert final.state.remaining[Window.FIVE_DAYS] == Decimal("0")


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

    async def second_request() -> Outcome:
        async with database.session() as session:
            result = await engine.spend(
                session,
                account,
                pool=Pool.GENERAL,
                cost=Decimal("10"),
                capacities=limits,
                now=now,
            )
            return result.outcome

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
        racing = asyncio.create_task(second_request())
        await until_waiting_on_a_lock(database)
    outcome = await racing

    assert outcome is Outcome.ALLOWED_FROM_WINDOW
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
    async with database.session() as session:
        result = await engine.spend(
            session,
            account,
            pool=Pool.GENERAL,
            cost=Decimal("50"),
            capacities=capacities("10", "1000"),
            now=now,
        )
    assert result.outcome is Outcome.BLOCKED
    assert result.state.binding_window is Window.FIVE_HOURS


async def test_the_five_day_window_can_bind_first(
    engine: BucketEngine, database: Database, account: uuid.UUID
) -> None:
    """The case an absolute comparison would miss: the 5-day bucket is 3.25x the 5-hour
    one, so "least remaining credits" is almost always the 5-hour window even when the
    5-day budget is the one about to run out. The comparison is by fraction of
    capacity."""
    now = datetime.now(UTC)
    limits = capacities("100", "325")
    async with database.session() as session:
        # Spend the 5-day budget down while the 5-hour window keeps refilling.
        for step in range(3):
            await engine.spend(
                session,
                account,
                pool=Pool.GENERAL,
                cost=Decimal("100"),
                capacities=limits,
                now=now + timedelta(hours=5 * (step + 1)),
            )
        later = now + timedelta(hours=20)
        result = await engine.spend(
            session, account, pool=Pool.GENERAL, cost=Decimal("100"), capacities=limits, now=later
        )

    assert result.outcome is Outcome.BLOCKED
    assert result.state.binding_window is Window.FIVE_DAYS


async def test_both_windows_must_afford_a_request(
    engine: BucketEngine, database: Database, account: uuid.UUID
) -> None:
    """§18.4: admitted only if both have sufficient balance."""
    now = datetime.now(UTC)
    async with database.session() as session:
        result = await engine.spend(
            session,
            account,
            pool=Pool.GENERAL,
            cost=Decimal("500"),
            capacities=capacities("1000", "100"),
            now=now,
        )
    assert result.outcome is Outcome.BLOCKED


# ----------------------------------------------------------------- two pools ---


async def test_the_pools_are_independent_budgets(
    engine: BucketEngine, database: Database, account: uuid.UUID
) -> None:
    """§18.2: two independent budgets, not one combined bar — so a student who is out of
    web search is never told they are out of messages."""
    now = datetime.now(UTC)
    general = capacities("100", "325")
    search = capacities("32", "104")

    async with database.session() as session:
        exhausted = await engine.spend(
            session, account, pool=Pool.WEB_SEARCH, cost=Decimal("32"), capacities=search, now=now
        )
        blocked = await engine.spend(
            session, account, pool=Pool.WEB_SEARCH, cost=Decimal("32"), capacities=search, now=now
        )
        unaffected = await engine.read(
            session, account, pool=Pool.GENERAL, capacities=general, now=now
        )

    assert exhausted.outcome is Outcome.ALLOWED_FROM_WINDOW
    assert blocked.outcome is Outcome.BLOCKED
    assert unaffected.state.remaining[Window.FIVE_HOURS] == Decimal("100")


async def test_spending_the_general_pool_leaves_the_search_quota_alone(
    engine: BucketEngine, database: Database, account: uuid.UUID
) -> None:
    now = datetime.now(UTC)
    async with database.session() as session:
        await engine.spend(
            session,
            account,
            pool=Pool.GENERAL,
            cost=Decimal("100"),
            capacities=capacities("100", "325"),
            now=now,
        )
        search = await engine.read(
            session, account, pool=Pool.WEB_SEARCH, capacities=capacities("32", "104"), now=now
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
    async with database.session() as session:
        await engine.spend(
            session, account, pool=Pool.GENERAL, cost=Decimal("100"), capacities=limits, now=now
        )
        halfway = await engine.read(
            session,
            account,
            pool=Pool.GENERAL,
            capacities=limits,
            now=now + timedelta(hours=2, minutes=30),
        )
        full = await engine.read(
            session, account, pool=Pool.GENERAL, capacities=limits, now=now + timedelta(hours=10)
        )

    assert Decimal("45") < halfway.state.remaining[Window.FIVE_HOURS] < Decimal("55")
    assert full.state.remaining[Window.FIVE_HOURS] == Decimal("100")


async def test_the_reset_instant_is_exact(
    engine: BucketEngine, database: Database, account: uuid.UUID
) -> None:
    """§18.8: the reset instant is computable exactly, because a token bucket's refill
    rate is known. This is what lets a block say *when* rather than "try again later" —
    the single sharpest complaint across the whole competitive research."""
    now = datetime.now(UTC)
    limits = capacities("100", "1000")
    async with database.session() as session:
        await engine.spend(
            session, account, pool=Pool.GENERAL, cost=Decimal("100"), capacities=limits, now=now
        )
        blocked = await engine.spend(
            session, account, pool=Pool.GENERAL, cost=Decimal("50"), capacities=limits, now=now
        )

    reset = blocked.state.reset_at(Decimal("50"), limits)
    assert reset is not None
    # Half the 5-hour capacity refills in half the window, to the second.
    assert abs((reset - (now + timedelta(hours=2, minutes=30))).total_seconds()) < 2


async def test_an_action_larger_than_the_window_has_no_reset_instant(
    engine: BucketEngine, database: Database, account: uuid.UUID
) -> None:
    """A Deep Research run against an Idle allowance never becomes affordable by waiting.
    Reporting a reset instant for it would be a promise the refill cannot keep — that
    case is a tier gate, not a usage block, and the caller says so."""
    now = datetime.now(UTC)
    limits = capacities("100", "1000")
    async with database.session() as session:
        blocked = await engine.spend(
            session, account, pool=Pool.GENERAL, cost=Decimal("5000"), capacities=limits, now=now
        )
    assert blocked.outcome is Outcome.BLOCKED
    assert blocked.state.reset_at(Decimal("5000"), limits) is None


# ------------------------------------------------------------------ overage ---


async def test_overage_is_drawn_only_after_both_windows_are_exhausted(
    engine: BucketEngine, database: Database, redis: RedisConnection, account: uuid.UUID
) -> None:
    """§18.7's check order: 5h bucket → 5d bucket → overage ledger."""
    now = datetime.now(UTC)
    limits = capacities("100", "100")

    async with database.session() as session:
        await engine.read(session, account, pool=Pool.GENERAL, capacities=limits, now=now)
        balance = (
            (await session.execute(select(OverageBalance).where(OverageBalance.user_id == account)))
            .scalars()
            .one()
        )
        balance.balance = Decimal("500")
    await _forget(redis, account)

    async with database.session() as session:
        from_window = await engine.spend(
            session, account, pool=Pool.GENERAL, cost=Decimal("100"), capacities=limits, now=now
        )
        from_overage = await engine.spend(
            session, account, pool=Pool.GENERAL, cost=Decimal("100"), capacities=limits, now=now
        )

    assert from_window.outcome is Outcome.ALLOWED_FROM_WINDOW
    assert from_overage.outcome is Outcome.ALLOWED_FROM_OVERAGE
    assert from_overage.overage_remaining == Decimal("400")
    # The exhausted window is left untouched: spending purchased credits must not push a
    # bucket negative and delay its own refill.
    assert from_overage.state.remaining[Window.FIVE_HOURS] == Decimal("0")


async def test_the_overage_ledger_is_shared_by_both_pools(
    engine: BucketEngine, database: Database, redis: RedisConnection, account: uuid.UUID
) -> None:
    """§18.7 describes one ledger and nothing splits it per pool: a student who has
    bought credits keeps searching against them exactly as they keep messaging."""
    now = datetime.now(UTC)
    search = capacities("0", "0")

    async with database.session() as session:
        await engine.read(session, account, pool=Pool.WEB_SEARCH, capacities=search, now=now)
        balance = (
            (await session.execute(select(OverageBalance).where(OverageBalance.user_id == account)))
            .scalars()
            .one()
        )
        balance.balance = Decimal("100")
    await _forget(redis, account)

    async with database.session() as session:
        result = await engine.spend(
            session, account, pool=Pool.WEB_SEARCH, cost=Decimal("32"), capacities=search, now=now
        )
    assert result.outcome is Outcome.ALLOWED_FROM_OVERAGE


async def _mirrored_overage(database: Database, user_id: uuid.UUID) -> Decimal:
    async with database.session() as session:
        found = await session.execute(
            select(OverageBalance.balance).where(OverageBalance.user_id == user_id)
        )
        return found.scalar_one()


async def _move(
    engine: BucketEngine,
    database: Database,
    account: uuid.UUID,
    limits: Capacities,
    amount: Decimal,
    *,
    to_overage: bool,
    at: datetime,
    op_id: str,
    pool: Pool = Pool.GENERAL,
) -> Decimal:
    """One signed move, landed and written back — the sequence `movements.apply` runs.

    `adjust` answers with the state the move left behind and changes nothing in Postgres;
    the mirror only learns about it when the caller writes back the rows it held across
    the script. Returns the purchased-credit balance the move left.
    """
    async with database.session() as session:
        rows = await engine.lock_mirror(session, account, pool=pool, capacities=limits, now=at)
        result = await engine.adjust(
            session,
            account,
            pool=pool,
            amount=amount,
            capacities=limits,
            to_overage=to_overage,
            now=at,
            op_id=op_id,
        )
        write_back(
            rows,
            to_overage=to_overage,
            state=result.state,
            overage=result.overage,
            capacities=limits,
        )
    return result.overage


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


async def test_a_grant_on_a_cold_key_seeds_from_the_mirror_and_writes_both(
    engine: BucketEngine, database: Database, redis: RedisConnection, account: uuid.UUID
) -> None:
    """A purchase for an account with no live key adds to the persisted balance, and the
    key and the mirror agree afterwards."""
    now = datetime.now(UTC)
    limits = capacities("100", "1000")
    granted = await _move(
        engine,
        database,
        account,
        limits,
        Decimal("300"),
        to_overage=True,
        at=now,
        op_id="grant:cs_cold",
    )
    assert granted == Decimal("300")

    # A second move of zero is not a read that could skip: zero is a real amount, the key
    # is warm now, and the balance a move leaves is the one the next move starts from.
    again = await _move(
        engine,
        database,
        account,
        limits,
        Decimal("0"),
        to_overage=True,
        at=now,
        op_id="grant:cs_cold_followup",
    )
    assert again == Decimal("300")

    assert await _mirrored_overage(database, account) == Decimal("300")
    live = await redis.client.get(namespaced_key(KeyRole.CREDIT_BUCKET, str(account), "overage"))
    assert live is not None
    assert Decimal(live.decode() if isinstance(live, bytes) else live) == Decimal("300")


async def test_a_grant_on_a_warm_key_adds_to_the_live_balance_not_the_mirror(
    engine: BucketEngine, database: Database, account: uuid.UUID
) -> None:
    """The defect this path exists for: spending moved the live key while the mirror lagged,
    so a grant computed from the mirror would resurrect credits already spent — and a grant
    written only to the mirror would be erased by the next settle."""
    now = datetime.now(UTC)
    limits = capacities("0", "0")
    await _move(
        engine,
        database,
        account,
        limits,
        Decimal("500"),
        to_overage=True,
        at=now,
        op_id="grant:cs_warm",
    )
    async with database.session() as session:
        spent = await engine.spend(
            session, account, pool=Pool.GENERAL, cost=Decimal("200"), capacities=limits, now=now
        )
    assert spent.overage_remaining == Decimal("300")
    # An admission spend writes nothing back yet, which is the direction §4.4 calls
    # dangerous and is closed by the spend-family movements. Until it is, the mirror is
    # behind the live key here — and the next move must still take the live number.
    assert await _mirrored_overage(database, account) == Decimal("500")  # not yet mirrored

    moved = await _move(
        engine,
        database,
        account,
        limits,
        Decimal("100"),
        to_overage=True,
        at=now,
        op_id="grant:cs_warm_2",
    )
    assert moved == Decimal("400")
    assert await _mirrored_overage(database, account) == Decimal("400")


async def test_a_clawback_may_go_negative_and_a_negative_balance_pays_for_nothing(
    engine: BucketEngine, database: Database, account: uuid.UUID
) -> None:
    """Credits a refunded payment bought and the student already spent are a debt the next
    purchase settles — never forgiven, never spendable."""
    now = datetime.now(UTC)
    limits = capacities("0", "0")
    assert await _move(
        engine,
        database,
        account,
        limits,
        Decimal("100"),
        to_overage=True,
        at=now,
        op_id="grant:cs_claw",
    ) == Decimal("100")
    async with database.session() as session:
        await engine.spend(
            session, account, pool=Pool.GENERAL, cost=Decimal("80"), capacities=limits, now=now
        )
    assert await _move(
        engine,
        database,
        account,
        limits,
        Decimal("-100"),
        to_overage=True,
        at=now,
        op_id="refund:pi_claw:100.000000",
    ) == Decimal("-80")

    async with database.session() as session:
        refused = await engine.spend(
            session, account, pool=Pool.GENERAL, cost=Decimal("1"), capacities=limits, now=now
        )
    assert refused.outcome not in (Outcome.ALLOWED_FROM_WINDOW, Outcome.ALLOWED_FROM_OVERAGE)

    assert await _move(
        engine,
        database,
        account,
        limits,
        Decimal("100"),
        to_overage=True,
        at=now,
        op_id="grant:cs_claw_2",
    ) == Decimal("20")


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


async def test_a_lost_redis_key_re_reads_from_postgres_rather_than_granting_usage(
    engine: BucketEngine, database: Database, redis: RedisConnection, account: uuid.UUID
) -> None:
    """§4.4's rule, and the direction that matters: **a Redis flush must degrade to a
    re-read, never to granted usage.**

    A bucket is spent to zero, mirrored, and its Redis keys are dropped. The re-seeded
    balance must come back from Postgres at zero — not full.
    """
    now = datetime.now(UTC)
    limits = capacities("100", "1000")
    async with database.session() as session:
        spent = await engine.spend(
            session, account, pool=Pool.GENERAL, cost=Decimal("100"), capacities=limits, now=now
        )
    await _persist(
        engine,
        database,
        account,
        Pool.GENERAL,
        limits,
        state=spent.state,
        overage=spent.overage_remaining,
        at=now,
    )

    await _forget(redis, account)

    async with database.session() as session:
        recovered = await engine.read(
            session, account, pool=Pool.GENERAL, capacities=limits, now=now
        )
    assert recovered.state.remaining[Window.FIVE_HOURS] == Decimal("0")


async def test_the_mirror_writes_both_pools_to_their_own_tables(
    engine: BucketEngine, database: Database, account: uuid.UUID
) -> None:
    """§4.2 gives the two pools two tables, which is what makes the budgets independent
    at the storage layer rather than by convention."""
    now = datetime.now(UTC)
    general = capacities("100", "325")
    search = capacities("32", "104")

    for pool, limits in ((Pool.GENERAL, general), (Pool.WEB_SEARCH, search)):
        async with database.session() as session:
            state = await engine.read(session, account, pool=pool, capacities=limits, now=now)
        await _persist(
            engine,
            database,
            account,
            pool,
            limits,
            state=state.state,
            overage=state.overage_remaining,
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
    async with database.session() as session:
        await engine.spend(
            session,
            account,
            pool=Pool.GENERAL,
            cost=Decimal("100"),
            capacities=capacities("1000", "3250"),
            now=now,
        )
        # Upgrading raises the ceiling; the balance carried forward is what was left.
        upgraded = await engine.read(
            session, account, pool=Pool.GENERAL, capacities=capacities("2000", "6500"), now=now
        )
        # Downgrading clamps it to the new, smaller ceiling.
        downgraded = await engine.read(
            session, account, pool=Pool.GENERAL, capacities=capacities("50", "160"), now=now
        )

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

    async with database.session() as session:
        seeded = await engine.spend(
            session, account, pool=Pool.GENERAL, cost=Decimal("10"), capacities=limits, now=future
        )
        rewound = await engine.spend(
            session, account, pool=Pool.GENERAL, cost=Decimal("10"), capacities=limits, now=stale
        )
        settled = await engine.read(
            session, account, pool=Pool.GENERAL, capacities=limits, now=future
        )

    assert seeded.state.refilled_to[Window.FIVE_HOURS] == future
    assert rewound.state.refilled_to[Window.FIVE_HOURS] == future
    assert rewound.state.remaining[Window.FIVE_HOURS] == Decimal("80")
    # The future-dated read finds no refill owed: the bucket was never rewound.
    assert settled.state.remaining[Window.FIVE_HOURS] == Decimal("80")
    assert settled.state.refilled_to[Window.FIVE_HOURS] == future


async def test_the_refusal_path_also_keeps_the_instant_monotone(
    engine: BucketEngine, database: Database, account: uuid.UUID
) -> None:
    """The write-back runs on the refusal too — a refused request still refilled the
    bucket — so a blocked call under a stale clock must not rewind it either."""
    base = datetime.now(UTC).replace(microsecond=0)
    future = base + timedelta(hours=1)
    limits = capacities("100", "100")

    async with database.session() as session:
        await engine.spend(
            session, account, pool=Pool.GENERAL, cost=Decimal("10"), capacities=limits, now=future
        )
        blocked = await engine.spend(
            session, account, pool=Pool.GENERAL, cost=Decimal("500"), capacities=limits, now=base
        )
        settled = await engine.read(
            session, account, pool=Pool.GENERAL, capacities=limits, now=future
        )

    assert blocked.outcome is Outcome.BLOCKED
    assert blocked.state.refilled_to[Window.FIVE_HOURS] == future
    assert settled.state.remaining[Window.FIVE_HOURS] == Decimal("90")


async def test_a_stale_seeded_call_refills_only_from_the_seed_instant(
    engine: BucketEngine, database: Database, account: uuid.UUID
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
        session.add(OverageBalance(user_id=account, balance=Decimal(0)))
        await session.flush()

    async with database.session() as session:
        seeded = await engine.spend(
            session, account, pool=Pool.GENERAL, cost=Decimal("10"), capacities=limits, now=base
        )

    assert seeded.state.remaining[Window.FIVE_HOURS] == Decimal("30")
    assert seeded.state.remaining[Window.FIVE_DAYS] == Decimal("190")
    assert seeded.state.refilled_to[Window.FIVE_HOURS] == seed_instant
    assert seeded.state.refilled_to[Window.FIVE_DAYS] == seed_instant


async def test_a_write_back_with_a_stale_instant_never_makes_the_row_lie(
    engine: BucketEngine, database: Database, account: uuid.UUID
) -> None:
    """`write_back` persists the instant the bucket was really left at. Persisting the
    write-back call's own wall clock instead lets a stale settle rewind the row, and the
    next re-seed would mint refill that already happened."""
    base = datetime.now(UTC).replace(microsecond=0)
    future = base + timedelta(hours=1)
    limits = capacities("100", "325")

    async with database.session() as session:
        spent = await engine.spend(
            session, account, pool=Pool.GENERAL, cost=Decimal("10"), capacities=limits, now=future
        )
    await _persist(
        engine,
        database,
        account,
        Pool.GENERAL,
        limits,
        state=spent.state,
        overage=spent.overage_remaining,
        at=base,
    )

    async with database.session() as session:
        rows = (
            (await session.execute(select(CreditBucket).where(CreditBucket.user_id == account)))
            .scalars()
            .all()
        )
    by_window = {row.window: row for row in rows}
    assert by_window[Window.FIVE_HOURS].last_refill_at == future
    assert by_window[Window.FIVE_DAYS].last_refill_at == future
    assert by_window[Window.FIVE_HOURS].balance == Decimal("90")


async def test_concurrent_spenders_with_skewed_clocks_mint_nothing(
    engine: BucketEngine, database: Database, account: uuid.UUID
) -> None:
    """Twenty concurrent spends of 10 against a 100-credit bucket, half of them under a
    clock an hour behind: whichever order they interleave, exactly ten fit and nothing
    is minted. A rewinding write-back lets a stale spend refill what an earlier one
    spent, and admits more than the bucket ever held."""
    base = datetime.now(UTC).replace(microsecond=0)
    future = base + timedelta(hours=1)
    limits = capacities("100", "100")

    async with database.session() as session:
        await engine.read(session, account, pool=Pool.GENERAL, capacities=limits, now=future)

    async def attempt(at: datetime) -> Outcome:
        async with database.session() as session:
            result = await engine.spend(
                session, account, pool=Pool.GENERAL, cost=Decimal("10"), capacities=limits, now=at
            )
            return result.outcome

    outcomes = await asyncio.gather(*(attempt(future if i % 2 else base) for i in range(20)))

    admitted = sum(1 for outcome in outcomes if outcome is Outcome.ALLOWED_FROM_WINDOW)
    assert admitted == 10

    async with database.session() as session:
        final = await engine.read(
            session, account, pool=Pool.GENERAL, capacities=limits, now=future
        )
    assert final.state.remaining[Window.FIVE_HOURS] == Decimal("0")
    assert final.state.refilled_to[Window.FIVE_HOURS] == future


async def test_adjust_never_rewinds_the_instant_it_found(
    engine: BucketEngine, database: Database, account: uuid.UUID
) -> None:
    """A signed move applied under a stale clock keeps the bucket's own instant. The
    amount lands at the instant it is applied to, and that instant only moves forward."""
    base = datetime.now(UTC).replace(microsecond=0)
    future = base + timedelta(hours=1)
    limits = capacities("100", "325")

    async with database.session() as session:
        await engine.read(session, account, pool=Pool.GENERAL, capacities=limits, now=future)
        await engine.adjust(
            session,
            account,
            pool=Pool.GENERAL,
            amount=Decimal("-30"),
            capacities=limits,
            to_overage=False,
            now=base,
            op_id="close:test_rewind",
        )
        settled = await engine.read(
            session, account, pool=Pool.GENERAL, capacities=limits, now=future
        )

    assert settled.state.remaining[Window.FIVE_HOURS] == Decimal("70")
    assert settled.state.refilled_to[Window.FIVE_HOURS] == future


async def test_an_overrun_debit_is_not_absorbed_by_the_capacity_clamp(
    engine: BucketEngine, database: Database, account: uuid.UUID
) -> None:
    """The reason `_ADJUST` refills before it applies: a debit taken near capacity at a
    later instant used to land at the stored instant, and the clamp then re-minted it as
    the bucket refilled — an action's overrun charge, or a post-turn debit, silently
    handed back to the student."""
    base = datetime.now(UTC).replace(microsecond=0)
    later = base + timedelta(hours=2, minutes=30)
    limits = capacities("10", "10")

    async with database.session() as session:
        await engine.spend(
            session, account, pool=Pool.GENERAL, cost=Decimal("2"), capacities=limits, now=base
        )
        # Half the 5-hour window later the accrual reaches capacity — and is capped
        # there, so the debit below cannot be re-minted by that clamp.
        await engine.adjust(
            session,
            account,
            pool=Pool.GENERAL,
            amount=Decimal("-3"),
            capacities=limits,
            to_overage=False,
            now=later,
            op_id="close:test_overrun",
        )
        settled = await engine.read(
            session, account, pool=Pool.GENERAL, capacities=limits, now=later
        )

    assert settled.state.remaining[Window.FIVE_HOURS] == Decimal("7")


async def test_the_read_path_still_answers_with_zero_cost_under_stale_clocks(
    engine: BucketEngine, database: Database, account: uuid.UUID
) -> None:
    """`read` is a spend of zero, so it shares the write-back: a zero-cost read under a
    stale clock still answers, and still does not rewind the bucket."""
    base = datetime.now(UTC).replace(microsecond=0)
    future = base + timedelta(hours=1)
    limits = capacities("100", "325")

    async with database.session() as session:
        await engine.spend(
            session, account, pool=Pool.GENERAL, cost=Decimal("10"), capacities=limits, now=future
        )
        read = await engine.read(session, account, pool=Pool.GENERAL, capacities=limits, now=base)

    assert read.outcome is Outcome.ALLOWED_FROM_WINDOW
    assert read.state.remaining[Window.FIVE_HOURS] == Decimal("90")
    assert read.state.refilled_to[Window.FIVE_HOURS] == future
