"""Activation keys, the volume schedule, and the atomic single-use redeem (§19.6).

The redeem is the security-critical half: a guessable or replayable key is a free
subscription, and two students racing one leaked key must produce exactly one
redemption. That property is asserted against real Postgres with genuinely concurrent
sessions, because it is the database's promise and nothing else can make it.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.institutions import (
    VOLUME_SCHEDULE,
    Institution,
    InstitutionSeat,
    InstitutionStatus,
    SeatStatus,
    discount_for,
    hash_key,
    mint_key,
    normalise_key,
    provision,
    redeem,
)
from eulen.accounts.models import User
from eulen.accounts.subscriptions import BillingInterval, Tier
from eulen.data.engine import Database
from tests.eulen.accounts.institution_terms import contract

# ----------------------------------------------------------------- key mechanics ---


def test_a_minted_key_is_readable_and_high_entropy() -> None:
    """Six groups of five characters from a 32-symbol alphabet: 150 bits.

    The shape matters because a key gets read aloud on a phone call and typed off a
    printed sheet; the entropy matters because the redeem endpoint is an online oracle.
    """
    key = mint_key()
    assert len(key.split("-")) == 6
    assert all(len(group) == 5 for group in key.split("-"))
    assert len(normalise_key(key)) == 30


def test_the_alphabet_excludes_the_confusable_characters() -> None:
    """No `I`, `O`, `0` or `1` — the characters a student mistypes off a printed sheet."""
    keys = "".join(normalise_key(mint_key()) for _ in range(200))
    assert not (set(keys) & set("IO01"))


def test_two_minted_keys_are_never_the_same() -> None:
    assert len({mint_key() for _ in range(1000)}) == 1000


def test_normalisation_accepts_what_a_student_would_actually_type() -> None:
    """Case and grouping are presentation. A key copied out of an email with a trailing
    space, in lower case, without the dashes, is the same key — and a redeem that failed
    on any of those would send a student to support holding a valid credential."""
    key = mint_key()
    assert hash_key(key) == hash_key(key.lower())
    assert hash_key(key) == hash_key(key.replace("-", ""))
    assert hash_key(key) == hash_key(f"  {key.lower().replace('-', ' ')}  ")


def test_the_hash_is_stable_and_distinguishing() -> None:
    first, second = mint_key(), mint_key()
    assert hash_key(first) == hash_key(first)
    assert hash_key(first) != hash_key(second)
    assert len(hash_key(first)) == 64


# -------------------------------------------------------------- volume schedule ---


def test_the_schedule_matches_the_founder_decision() -> None:
    """§19.6: 10% at 10–49 seats, 20% at 50–199, 30% at 200–499, up to 35–40% negotiable
    on 500+."""
    assert discount_for(0).discount == Decimal("0")
    assert discount_for(9).discount == Decimal("0")
    assert discount_for(10).discount == Decimal("0.10")
    assert discount_for(49).discount == Decimal("0.10")
    assert discount_for(50).discount == Decimal("0.20")
    assert discount_for(199).discount == Decimal("0.20")
    assert discount_for(200).discount == Decimal("0.30")
    assert discount_for(499).discount == Decimal("0.30")
    assert discount_for(500).discount == Decimal("0.35")


def test_only_the_top_band_is_negotiable() -> None:
    """§19.6 puts the 500+ figure in a negotiation ("up to 35–40%") rather than in a
    table, so the schedule returns its floor and the real number is recorded per
    institution when the deal closes."""
    assert discount_for(500).negotiable is True
    for seats in (0, 10, 50, 200, 499):
        assert discount_for(seats).negotiable is False


def test_the_schedule_is_monotonic() -> None:
    """More seats never buys a worse rate — the property a band table can break by
    being reordered."""
    rates = [discount_for(seats).discount for seats in range(0, 600, 7)]
    assert rates == sorted(rates)


def test_a_negative_seat_count_is_refused() -> None:
    with pytest.raises(ValueError, match="cannot be negative"):
        discount_for(-1)


def test_the_bands_are_ordered_descending() -> None:
    """`discount_for` returns on the first band a count reaches, so the ordering is
    load-bearing rather than cosmetic."""
    minimums = [band.minimum_seats for band in VOLUME_SCHEDULE]
    assert minimums == sorted(minimums, reverse=True)


# ------------------------------------------------------------------- provisioning ---


async def test_provisioning_creates_an_institution_and_its_keys(database: Database) -> None:
    async with database.session() as session:
        provisioned = await provision(
            session, **contract(), name="University of Jordan", tier=Tier.PLUS, seats=25
        )

    assert len(provisioned.keys) == 25
    assert len(set(provisioned.keys)) == 25
    assert provisioned.institution.seat_count == 25
    assert provisioned.institution.discount == Decimal("0.10")
    assert provisioned.institution.status is InstitutionStatus.ACTIVE
    # §19.6: a seat is a full **annual** Plus, Pro or Max subscription.
    assert provisioned.institution.billing_interval is BillingInterval.YEAR

    async with database.session() as session:
        seats = (
            (
                await session.execute(
                    select(InstitutionSeat).where(
                        InstitutionSeat.institution_id == provisioned.institution.id
                    )
                )
            )
            .scalars()
            .all()
        )
    assert len(seats) == 25
    assert all(seat.status is SeatStatus.AVAILABLE for seat in seats)


async def test_only_the_hash_is_stored(database: Database) -> None:
    """§19.6: keys are stored hashed. A key that can be read back out of the database is
    a key every future database dump contains."""
    async with database.session() as session:
        provisioned = await provision(session, **contract(), name="Yarmouk", tier=Tier.MAX, seats=3)

    async with database.session() as session:
        stored = (
            (await session.execute(select(InstitutionSeat.activation_key_hash))).scalars().all()
        )
    assert set(stored) == {hash_key(key) for key in provisioned.keys}
    for key in provisioned.keys:
        assert key not in stored
        assert normalise_key(key) not in stored


async def test_an_idle_institution_is_refused(database: Database) -> None:
    """§19.6: a seat is a Plus, Pro or Max subscription. A free seat is not a licence."""
    async with database.session() as session:
        with pytest.raises(ValueError, match="Plus, Pro or Max"):
            await provision(session, **contract(), name="Free U", tier=Tier.IDLE, seats=5)


@pytest.mark.parametrize(("limit", "floor"), [(None, "30.00%"), (Decimal("0.0987"), "9.87%")])
async def test_a_discount_below_the_floor_is_refused_with_the_floor(
    limit: Decimal | None, floor: str
) -> None:
    """A deal can be better than the schedule; recording one that is worse is almost
    always a typo, and it lands in a column an annual invoice reconciles against. The operator
    is told the figure they were held to: the band's, or the ceiling's where that is lower.

    The session is never used: the terms are checked before anything is read."""
    with pytest.raises(ValueError, match=f"at least {floor}; 9.50% was supplied"):
        await provision(
            AsyncSession(),
            **contract(),
            name="Hashemite",
            tier=Tier.PLUS,
            seats=250,
            discount=Decimal("0.095"),
            discount_limit=limit,
        )


async def test_a_repeated_provisioning_sells_no_second_pool(database: Database) -> None:
    """An operator whose answer never arrived asks again. The id they chose finds the
    institution the first request made, so nothing more is minted."""
    chosen = uuid.uuid4()
    terms = {**contract(), "institution_id": chosen, "name": "Test U", "tier": Tier.PLUS}
    async with database.session() as session:
        first = await provision(session, **terms, seats=3)
    assert first.institution.id == chosen

    with pytest.raises(ValueError, match="already provisioned"):
        async with database.session() as session:
            await provision(session, **terms, seats=3)

    async with database.session() as session:
        assert await session.scalar(select(func.count()).select_from(Institution)) == 1
        assert await session.scalar(select(func.count()).select_from(InstitutionSeat)) == 3


async def test_a_repeat_sent_while_the_first_still_runs_is_refused_like_any_other(
    database: Database,
) -> None:
    terms = {**contract(), "institution_id": uuid.uuid4(), "name": "Test U", "tier": Tier.PLUS}

    async def again() -> None:
        async with database.session() as session:
            await provision(session, **terms, seats=3)

    async with database.session() as session:
        await provision(session, **terms, seats=3)
        repeat = asyncio.create_task(again())
        await asyncio.wait((repeat,), timeout=0.3)
        assert not repeat.done()

    with pytest.raises(ValueError, match="already provisioned"):
        await repeat


async def test_a_negotiated_discount_above_the_floor_is_recorded(database: Database) -> None:
    """§19.6's 500+ band is "up to 35–40% negotiable", so a deal that closed at 38% has
    to reconcile against 38% rather than against the schedule's floor."""
    async with database.session() as session:
        provisioned = await provision(
            session,
            **contract(),
            name="Anchor",
            tier=Tier.MAX,
            seats=600,
            discount=Decimal("0.38"),
        )
    assert provisioned.institution.discount == Decimal("0.38")


# ------------------------------------------------------------------------ redeem ---


async def _seed(database: Database, *, seats: int = 1, tier: Tier = Tier.PLUS) -> tuple[str, ...]:
    async with database.session() as session:
        provisioned = await provision(session, **contract(), name="Test U", tier=tier, seats=seats)
    return provisioned.keys


async def _account(database: Database, email: str = "s@example.edu.jo") -> uuid.UUID:
    async with database.session() as session:
        user = User(email=email)
        session.add(user)
        await session.flush()
        return user.id


async def test_a_valid_key_claims_a_seat(database: Database) -> None:
    keys = await _seed(database)
    user_id = await _account(database)

    async with database.session() as session:
        seat = await redeem(session, key=keys[0], user_id=user_id, now=datetime.now(UTC))

    assert seat is not None
    assert seat.status is SeatStatus.REDEEMED
    assert seat.redeemed_by_user_id == user_id


async def test_a_key_is_single_use(database: Database) -> None:
    keys = await _seed(database)
    first = await _account(database, "first@example.edu.jo")
    second = await _account(database, "second@example.edu.jo")

    async with database.session() as session:
        assert await redeem(session, key=keys[0], user_id=first, now=datetime.now(UTC))
    async with database.session() as session:
        assert await redeem(session, key=keys[0], user_id=second, now=datetime.now(UTC)) is None


async def test_an_unknown_key_is_refused(database: Database) -> None:
    user_id = await _account(database)
    async with database.session() as session:
        assert await redeem(session, key=mint_key(), user_id=user_id, now=datetime.now(UTC)) is None


async def test_a_lapsed_institutions_keys_stop_working(database: Database) -> None:
    """§19.6's lapse path: an unredeemed seat on a lapsed licence is not claimable."""
    keys = await _seed(database, seats=2)
    user_id = await _account(database)

    async with database.session() as session:
        institution = (await session.execute(select(Institution))).scalars().one()
        institution.status = InstitutionStatus.LAPSED

    async with database.session() as session:
        assert await redeem(session, key=keys[0], user_id=user_id, now=datetime.now(UTC)) is None


async def test_concurrent_redeems_of_one_key_produce_exactly_one_seat(
    database: Database,
) -> None:
    """§19.6's atomic redeem, under genuine concurrency.

    Eight independent sessions race one key. The conditional `UPDATE ... RETURNING` is
    evaluated by the database under its own row lock, so exactly one matches a row and
    the rest match none — a read-then-write here would let several pass the read and
    several write, which is a leaked key becoming several free subscriptions.
    """
    keys = await _seed(database)
    accounts = [await _account(database, f"racer{index}@example.edu.jo") for index in range(8)]

    async def attempt(user_id: uuid.UUID) -> bool:
        async with database.session() as session:
            seat = await redeem(session, key=keys[0], user_id=user_id, now=datetime.now(UTC))
            return seat is not None

    outcomes = await asyncio.gather(*(attempt(user_id) for user_id in accounts))
    assert sum(outcomes) == 1

    async with database.session() as session:
        redeemed = (
            (
                await session.execute(
                    select(InstitutionSeat).where(InstitutionSeat.status == SeatStatus.REDEEMED)
                )
            )
            .scalars()
            .all()
        )
    assert len(redeemed) == 1
