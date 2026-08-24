"""Institutional licensing: seats, activation keys, and the volume-discount schedule
(§4.2, §19.6).

**Sales-assisted only, so no institutional checkout endpoint exists in this backend**
(§19.6). Nothing in this module is reachable from the product API. Seats are provisioned
through the machine-only administrative surface, and the only thing a student ever
touches is `redeem` below.

**A seat is a full annual Mach or Escape subscription, not a fourth tier** (§19.6).
Every entitlement in §18 applies to an institutional student exactly as it does to any
other student on that tier, which is why `entitlements.py` treats the `institutional`
status as fully entitled and has no institutional branch at all.

**Activation keys are hashed, single-use, and redeemed atomically** (§19.6) — a
guessable or replayable key is a free subscription. Three properties carry that, and
each fails silently if it is missing:

1. **The plaintext key is never stored, and is returned exactly once** — at
   provisioning, to the operator who will hand it to the institution. A key that can be
   read back out of the database is a key every future database dump contains.
2. **The redeem is one conditional `UPDATE ... RETURNING`.** Not a read followed by a
   write: two students racing the same leaked key must produce exactly one redemption,
   and only the database can promise that. `tests/eulen/accounts/test_institutions.py`
   fires concurrent redeems at one key to prove it.
3. **Rate-limited per IP**, because a key is a bearer credential and an unlimited redeem
   endpoint is an offline attack given an online oracle. The limit lives at the route
   (§6.4's Redis-backed limiter), not here.

**The discount schedule is positioning, not cost** (§19.6). The simulation shows Mach
clearing a 50%-true-margin floor up to a 90% discount and Escape at every level tested,
so nothing in this schedule is cost-constrained — recorded here so it is never later
defended as if it were, and so it is re-checked if the underlying cost basis moves,
since institutional seats are annual and a mid-contract change lands inside a committed
term.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Final

from sqlalchemy import Enum, ForeignKeyConstraint, Integer, Numeric, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from eulen.accounts.subscriptions import BillingInterval, Tier
from eulen.data.base import Base

logger = logging.getLogger(__name__)

_KEY_GROUP: Final = 5
_KEY_GROUPS: Final = 6
"""Shape of a printed key: six groups of five characters, `XXXXX-XXXXX-...`.

Thirty characters from a 32-symbol alphabet is **150 bits** of entropy. Well past the
point where guessing is the attack — at 150 bits an attacker with the entire redeem
endpoint to themselves and no rate limit still does not find a key. That is also why
`hash_key` below is a plain SHA-256 rather than a password KDF: a slow hash buys nothing
against a value with this much entropy, and would only slow the one path a student
waits on.
"""

_KEY_ALPHABET: Final = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
"""Crockford-style base32: no `I`, `O`, `0` or `1`.

Activation keys get read aloud on a phone call and typed off a printed sheet by a
student who has never seen one before. The characters that survive that are the ones
that cannot be confused with each other.
"""


class InstitutionStatus(StrEnum):
    """Whether the institution's licence is currently paid.

    Two states, because §19.6 gives the lapse exactly one path: try the affected
    student's own card if one is on file, and otherwise let the seat follow §19.5's
    ordinary pause. There is no bespoke institutional revocation mechanism to model.
    """

    ACTIVE = "active"
    LAPSED = "lapsed"


class SeatStatus(StrEnum):
    """§4.2's seat status. Two states, and single-use is the transition between them."""

    AVAILABLE = "available"
    REDEEMED = "redeemed"


def _enum(python_type: type[StrEnum], name: str) -> Enum:
    """A native Postgres enum storing the members' values, not their names."""
    return Enum(
        python_type,
        name=name,
        native_enum=True,
        values_callable=lambda enum_type: [member.value for member in enum_type],
    )


@dataclass(frozen=True, slots=True)
class VolumeBand:
    """One rung of §19.6's volume-discount schedule."""

    minimum_seats: int
    discount: Decimal
    negotiable: bool = False
    """Whether the rate is a floor rather than the rate. §19.6's top band is "up to
    35–40% negotiable", which is a negotiating position and not a computable number —
    so the schedule returns its floor and the actual figure is recorded per institution
    when the deal closes."""


VOLUME_SCHEDULE: Final[tuple[VolumeBand, ...]] = (
    VolumeBand(minimum_seats=500, discount=Decimal("0.35"), negotiable=True),
    VolumeBand(minimum_seats=200, discount=Decimal("0.30")),
    VolumeBand(minimum_seats=50, discount=Decimal("0.20")),
    VolumeBand(minimum_seats=10, discount=Decimal("0.10")),
    VolumeBand(minimum_seats=0, discount=Decimal("0")),
)
"""§19.6's schedule: 10% at 10–49 seats, 20% at 50–199, 30% at 200–499, and up to 35–40%
negotiable on 500+ flagship deals.

Ordered descending so `discount_for` returns on the first band a seat count reaches, and
the boundaries read as the document states them rather than as an off-by-one risk in a
range check.
"""


def discount_for(seats: int) -> VolumeBand:
    """The schedule's band for a seat count (§19.6)."""
    if seats < 0:
        raise ValueError("A seat count cannot be negative.")
    for band in VOLUME_SCHEDULE:
        if seats >= band.minimum_seats:
            return band
    raise AssertionError("The schedule's last band covers zero seats.")  # pragma: no cover


class Institution(Base):
    """§4.2's `institutions`.

    Not a user-scoped table: an institution is the counterparty to a contract, not a
    student's data. Its one designated admin is a link to a `users` row rather than a
    role system — §19.6 is explicit that there is **no multi-admin and no role-based
    permission system at MVP**, and modelling one "for later" is how a permission system
    arrives without anyone deciding to build it.
    """

    __tablename__ = "institutions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["admin_user_id"], ["users.id"], name="fk_institutions_admin_user_id_users"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    name: Mapped[str] = mapped_column(nullable=False)

    tier: Mapped[Tier] = mapped_column(_enum(Tier, "subscription_tier"), nullable=False)
    """Mach or Escape — **one tier per institution, not a mix** (§19.6). Idle is
    accepted by the type and refused by `create` below, because a free seat is not a
    licence and an institution that bought nothing has nothing to provision."""

    billing_interval: Mapped[BillingInterval] = mapped_column(
        _enum(BillingInterval, "billing_interval"), nullable=False
    )
    """Always annual (§19.6). Stored rather than assumed so the row states its own terms
    — an invoice reconciled against a column that is always the same value is still
    reconciled against something."""

    seat_count: Mapped[int] = mapped_column(Integer, nullable=False)
    """Seats purchased. The number the invoice was written against, and the number
    `discount_for` was applied to — kept even as seats are redeemed, because it is a
    contract term rather than a running total."""

    discount: Mapped[Decimal] = mapped_column(Numeric(5, 4), nullable=False)
    """The discount actually applied, as a fraction.

    Recorded per institution rather than recomputed from `seat_count`, because §19.6's
    top band is negotiable: a 500-seat deal that closed at 38% must reconcile against
    38%, not against the schedule's 35% floor.
    """

    status: Mapped[InstitutionStatus] = mapped_column(
        _enum(InstitutionStatus, "institution_status"), nullable=False
    )

    admin_user_id: Mapped[uuid.UUID | None] = mapped_column(default=None, index=True)
    """The one designated admin account (§19.6), or null until it is linked.

    Nullable because provisioning happens when the deal closes and the admin may not
    have signed in yet — an institution that could not exist until its admin had an
    account would make seat delivery wait on one person's inbox.
    """

    stripe_customer_id: Mapped[str | None] = mapped_column(default=None)
    """The Stripe customer the lump seat-pool invoice was raised against (§19.6).

    An identifier only. The invoice, its amount and its status live in Stripe, which is
    the sole source of truth for money (§19.2).
    """


class InstitutionSeat(Base):
    """§4.2's `institution_seats`: one purchased seat, and the key that redeems it."""

    __tablename__ = "institution_seats"
    __table_args__ = (
        ForeignKeyConstraint(
            ["institution_id"],
            ["institutions.id"],
            name="fk_institution_seats_institution_id_institutions",
        ),
        ForeignKeyConstraint(
            ["redeemed_by_user_id"],
            ["users.id"],
            name="fk_institution_seats_redeemed_by_user_id_users",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    institution_id: Mapped[uuid.UUID] = mapped_column(index=True, nullable=False)

    activation_key_hash: Mapped[str] = mapped_column(unique=True, nullable=False)
    """SHA-256 of the normalised key (§19.6).

    Unique, which is what makes the redeem below a single-row conditional update rather
    than a scan, and what makes a hash collision a write failure rather than two seats
    sharing a key. The plaintext exists only in the provisioning response.
    """

    status: Mapped[SeatStatus] = mapped_column(
        _enum(SeatStatus, "institution_seat_status"), nullable=False
    )

    redeemed_by_user_id: Mapped[uuid.UUID | None] = mapped_column(default=None, index=True)
    redeemed_at: Mapped[datetime | None] = mapped_column(default=None)


def mint_key() -> str:
    """A fresh activation key, formatted for a human to read and type.

    `secrets`, never `random`: this is a bearer credential, and the difference between
    the two modules is the difference between a key and a sequence anyone who has seen
    a few of them can continue.
    """
    characters = "".join(secrets.choice(_KEY_ALPHABET) for _ in range(_KEY_GROUP * _KEY_GROUPS))
    return "-".join(
        characters[index : index + _KEY_GROUP] for index in range(0, len(characters), _KEY_GROUP)
    )


def normalise_key(key: str) -> str:
    """The canonical form a key is hashed and compared in.

    Case and grouping are presentation. A student typing their key in lower case, or
    without the dashes, or with a trailing space copied out of an email, has typed the
    same key — and a redeem that failed on any of those would send them to support with
    a valid credential in their hand.
    """
    return "".join(character for character in key.upper() if character in _KEY_ALPHABET)


def hash_key(key: str) -> str:
    """SHA-256 of the normalised key. See `KEY_BYTES` for why a plain hash is correct
    here."""
    return hashlib.sha256(normalise_key(key).encode("ascii")).hexdigest()


@dataclass(frozen=True, slots=True)
class ProvisionedSeats:
    """The result of provisioning, carrying the plaintext keys exactly once."""

    institution: Institution
    keys: tuple[str, ...]
    """Returned to the operator and never stored. There is no second chance to read
    them; re-provisioning issues new seats rather than recovering old ones."""


async def provision(
    session: AsyncSession,
    *,
    name: str,
    tier: Tier,
    seats: int,
    discount: Decimal | None = None,
    admin_user_id: uuid.UUID | None = None,
    stripe_customer_id: str | None = None,
) -> ProvisionedSeats:
    """Create an institution and mint its seats (§19.6). Does not commit.

    `discount` overrides the schedule, which is what a negotiated 500+ deal needs; when
    it is absent the schedule's band applies. The override is validated against the
    band's floor so a typo cannot record a discount the schedule would not have offered
    — a deal can be better than the schedule, and recording one that is worse is almost
    always a mistake rather than a negotiation.
    """
    if tier is Tier.IDLE:
        raise ValueError("An institutional seat is a Mach or Escape subscription (§19.6).")
    if seats <= 0:
        raise ValueError("An institution must be provisioned at least one seat.")

    band = discount_for(seats)
    applied = band.discount if discount is None else discount
    if applied < band.discount:
        raise ValueError(
            f"A {seats}-seat institution qualifies for at least "
            f"{band.discount:.0%}; {applied:.0%} was supplied."
        )
    if applied >= 1:
        raise ValueError("A 100% discount is a free seat pool, not a licence.")

    institution = Institution(
        name=name,
        tier=tier,
        # §19.6: a seat is a full **annual** Mach or Escape subscription.
        billing_interval=BillingInterval.YEAR,
        seat_count=seats,
        discount=applied,
        status=InstitutionStatus.ACTIVE,
        admin_user_id=admin_user_id,
        stripe_customer_id=stripe_customer_id,
    )
    session.add(institution)
    await session.flush()

    keys: list[str] = []
    for _ in range(seats):
        key = mint_key()
        keys.append(key)
        session.add(
            InstitutionSeat(
                institution_id=institution.id,
                activation_key_hash=hash_key(key),
                status=SeatStatus.AVAILABLE,
            )
        )
    await session.flush()

    logger.info(
        "Institution provisioned",
        extra={
            "institution_id": str(institution.id),
            "seat_count": seats,
            "institution_tier": tier.value,
        },
    )
    return ProvisionedSeats(institution=institution, keys=tuple(keys))


async def redeem(
    session: AsyncSession,
    *,
    key: str,
    user_id: uuid.UUID,
    now: datetime,
) -> InstitutionSeat | None:
    """Claim a seat with an activation key. Atomic and single-use (§19.6).

    **One conditional `UPDATE ... RETURNING`, and that is the entire concurrency
    argument.** The `status = 'available'` predicate is evaluated by the database under
    its own row lock, so of two requests carrying the same key exactly one matches a row
    and the other matches none. A read-then-write here would let both pass the read and
    both write, which is a leaked key becoming two subscriptions.

    Returns `None` for a key that is unknown, already redeemed, or belongs to a lapsed
    institution. **One outcome for all three**, deliberately: distinguishing them would
    tell someone probing keys which of their guesses was closer (§21.2).
    """
    lapsed = (
        select(Institution.id)
        .where(Institution.status == InstitutionStatus.LAPSED)
        .scalar_subquery()
    )
    claimed = await session.execute(
        update(InstitutionSeat)
        .where(InstitutionSeat.activation_key_hash == hash_key(key))
        .where(InstitutionSeat.status == SeatStatus.AVAILABLE)
        .where(InstitutionSeat.institution_id.not_in(lapsed))
        .values(
            status=SeatStatus.REDEEMED,
            redeemed_by_user_id=user_id,
            redeemed_at=now,
        )
        .returning(InstitutionSeat)
    )
    seat = claimed.scalars().first()
    if seat is None:
        logger.info("Activation key refused", extra={"user_id": str(user_id)})
        return None

    logger.info(
        "Institutional seat redeemed",
        extra={
            "user_id": str(user_id),
            "institution_id": str(seat.institution_id),
            "seat_id": str(seat.id),
        },
    )
    return seat


async def institution_of(session: AsyncSession, seat: InstitutionSeat) -> Institution:
    """The institution a seat belongs to.

    A plain lookup rather than an ORM relationship, on the same reasoning
    `load_reference_names` records: a relationship emits this read on attribute access
    from anywhere, including inside a serializer.
    """
    found = await session.get(Institution, seat.institution_id)
    if found is None:  # pragma: no cover — the foreign key forbids it
        raise RuntimeError(f"Seat {seat.id} references a missing institution.")
    return found
