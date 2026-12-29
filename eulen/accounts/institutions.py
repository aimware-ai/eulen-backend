"""Institutional licensing: seats, activation keys, and the volume-discount schedule
(§4.2, §19.6).

**Sales-assisted only, so no institutional checkout endpoint exists in this backend**
(§19.6). Nothing in this module is reachable from the product API. Seats are provisioned
through the machine-only administrative surface, and the only thing a student ever
touches is `redeem` below.

**A seat is a full annual Plus, Pro or Max subscription, not a tier of its own** (§19.6).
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

**The discount schedule is positioning, and the plan's cost ceiling holds it down**
(§19.6, §32.107). Its bands were chosen, never derived from cost. A seat keeps its plan's
windows whatever it sold for, so none is sold past the discount the ceiling leaves room
for (`cost_ceiling.maximum_seat_discount`). Re-check it if the underlying cost basis
moves: institutional seats are annual, and a mid-contract change lands inside a
committed term.

**The lifecycle after provisioning (§32.100, §32.101).** Every seat carries its own
`paid_through`, and that date — not the institution's status — is when a redeemed seat
stops: the seat sweep (`eulen.billing.seats`) moves an account whose seat has run out to
§19.5's pause, or to the student's own card where they consented. An operator moves the
institution, never Eulen on its own: `lapse` stops new redemptions at once, and `renew`
extends every seat, returns a lapsed institution to `active`, and resumes the holders the
end of their seat had paused. `add_seats` grows the pool during a term, on the same end date
(founders, 2026-12-21), and `replace_keys` issues new keys for seats nobody has redeemed when an
institution has lost its list; a redeemed seat stays its student's until the term ends, so
nothing here takes one back. Institutional money may arrive by invoice, transfer or cash,
so what the processor reports about the institution's own invoice is recorded for the
operator (`record_signal`) and moves nothing. Every one of these changes writes an
append-only `institution_events` row in the same transaction, naming who acted and on what
evidence.

**A seat and a personal plan are two payers, and neither moves the other's plan.** One
`subscriptions` row describes the plan in force. Everything here acts only on an account
whose row is on the seat (`institutional`) or was paused by the seat's end; an account on a
personal plan (`subscriptions.personal_plan_in_force`) is never paused, resumed or re-dated
by a seat, and a seat it holds behind that plan takes over when the plan ends.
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

from sqlalchemy import (
    CheckConstraint,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    Select,
    UniqueConstraint,
    func,
    literal,
    or_,
    select,
    tuple_,
    update,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from eulen.accounts.ledger import lock_account
from eulen.accounts.models import User
from eulen.accounts.subscriptions import (
    BillingInterval,
    Subscription,
    SubscriptionStatus,
    Tier,
    TransitionReason,
    pause,
    personal_plan_in_force,
    resolve,
    transition,
)
from eulen.data.base import Base, UnknownEnumValue, native_enum, read_tolerant_enum
from eulen.data.locks import lock_content_address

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
    """Whether the institution's licence is in good standing (§19.6, §32.101).

    **Only an operator moves it** (§32.100's decision): institutional payment may be manual,
    local or in cash, so nothing the processor sends is the whole evidence of non-payment.
    `lapsed` stops new redemptions at once and nothing else — a seat already redeemed runs
    to its own `paid_through`, which is where §19.6's personal-card fallback or §19.5's pause
    takes over. **Reversible**: a renewal returns the institution to `active` without
    re-provisioning a single seat.
    """

    ACTIVE = "active"
    LAPSED = "lapsed"


class InstitutionEventKind(StrEnum):
    """What one `institution_events` row records (§32.101).

    Two sources in one table, because an operator deciding whether to lapse or renew reads
    them together: what an operator did through the signed surface, and what Stripe
    reported about the institution's own invoice. A closed enum rather than free text, for
    the reason `TransitionReason` gives — these rows are what a support conversation and an
    audit both group by.
    """

    PROVISIONED = "provisioned"
    LAPSED = "lapsed"
    RENEWED = "renewed"
    """The term was extended — and, where the institution had lapsed, reinstated; the row's
    `from_status` says which."""

    ADMIN_DESIGNATED = "admin_designated"
    """The institution's one admin account was designated, or moved to another account
    (`designate_admin`). An operator's kind: it names who acted and on what evidence, because
    it grants an account sight of every seat holder's address and usage (§19.6)."""

    SEATS_ADDED = "seats_added"
    """The pool grew during a term (`add_seats`); the row's `seats` says by how many."""

    KEYS_REPLACED = "keys_replaced"
    """Unredeemed seats were given new keys and their old ones stopped working
    (`replace_keys`); the row's `seats` says how many."""

    INVOICE_PAID = "invoice_paid"
    INVOICE_PAYMENT_FAILED = "invoice_payment_failed"
    """Stripe's report on the institution's lump invoice (§19.6). Recorded for the operator,
    and deliberately moving nothing: a failed card is not proof the institution will not
    pay, and a paid invoice does not say which term it paid for."""


STRIPE_SIGNALS: Final[frozenset[InstitutionEventKind]] = frozenset(
    {InstitutionEventKind.INVOICE_PAID, InstitutionEventKind.INVOICE_PAYMENT_FAILED}
)
"""The kinds that come from Stripe rather than from an operator, and so carry a Stripe
event id instead of an actor and their evidence."""


class SeatStatus(StrEnum):
    """§4.2's seat status. Two states, and single-use is the transition between them."""

    AVAILABLE = "available"
    REDEEMED = "redeemed"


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
        # One institution per Stripe customer, which is what lets a webhook about that
        # customer name exactly one institution (`institution_for_customer`). Null — a deal
        # paid by transfer or in cash — is not a customer, and Postgres does not compare it.
        UniqueConstraint("stripe_customer_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    name: Mapped[str] = mapped_column(nullable=False)

    tier: Mapped[Tier] = mapped_column(native_enum(Tier, "subscription_tier"), nullable=False)
    """Plus, Pro or Max — **one tier per institution, not a mix** (§19.6). Idle is
    accepted by the type and refused by `create` below, because a free seat is not a
    licence and an institution that bought nothing has nothing to provision."""

    billing_interval: Mapped[BillingInterval] = mapped_column(
        native_enum(BillingInterval, "billing_interval"), nullable=False
    )
    """Always annual (§19.6). Stored rather than assumed so the row states its own terms
    — an invoice reconciled against a column that is always the same value is still
    reconciled against something."""

    seat_count: Mapped[int] = mapped_column(Integer, nullable=False)
    """Seats purchased: the provisioning's count and every addition since (`add_seats`), each
    recorded with its own count and discount in `institution_events`. Kept even as seats are
    redeemed, because it is a contract term rather than a count of what is left."""

    discount: Mapped[Decimal] = mapped_column(Numeric(5, 4), nullable=False)
    """The discount the first seats were sold at, as a fraction. Seats added later carry their
    own, on their `institution_events` row.

    Recorded per institution rather than recomputed from `seat_count`, because §19.6's
    top band is negotiable: a 500-seat deal that closed at 38% must reconcile against
    38%, not against the schedule's 35% floor.
    """

    status: Mapped[InstitutionStatus] = mapped_column(
        native_enum(InstitutionStatus, "institution_status"), nullable=False
    )

    admin_user_id: Mapped[uuid.UUID | None] = mapped_column(default=None, index=True)
    """The one designated admin account (§19.6), or null until it is linked.

    Nullable because provisioning happens when the deal closes and the admin may not
    have signed in yet — an institution that could not exist until its admin had an
    account would make seat delivery wait on one person's inbox. Linked later, or moved to
    another account, by an operator (`designate_admin`). One account administers at most
    one institution.
    """

    stripe_customer_id: Mapped[str | None] = mapped_column(default=None)
    """The Stripe customer the lump seat-pool invoice was raised against (§19.6), or null for
    a deal paid outside Stripe.

    An identifier only. The invoice, its amount and its status live in Stripe, which is
    the sole source of truth for money (§19.2). It is also how the webhook path tells an
    event about the institution from one about a student (`eulen.billing.service`): an
    event for this customer is recorded against the institution and never reaches a
    student's plan.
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
        native_enum(SeatStatus, "institution_seat_status"), nullable=False
    )

    redeemed_by_user_id: Mapped[uuid.UUID | None] = mapped_column(default=None, index=True)
    redeemed_at: Mapped[datetime | None] = mapped_column(default=None)

    paid_through: Mapped[datetime] = mapped_column(nullable=False)
    """The instant the institution has paid for this seat until (§32.100, §32.101).

    **The seat's own date, and the one that governs it** — the founder's decision of
    2026-10-22 is that a redeemed seat stops at its own paid-through date, not when an
    operator lapses the institution. Set at provisioning from the contract's term and moved
    only forward, by a renewal. Past it, a key cannot be redeemed and a holder is moved by
    the seat sweep to §19.6's personal-card fallback or §19.5's pause.
    """

    notice_raised_for: Mapped[datetime | None] = mapped_column(default=None)
    """The `paid_through` whose advance notice the holder has been sent, or null.

    A value rather than a flag, so a renewal re-arms the notice without anything clearing
    it: the new date differs from the one recorded here, and the sweep raises the next
    notice seven days before it (§32.101, CLAUDE.md §6's "no unexplained cliffs").
    """


class InstitutionEvent(Base):
    """`institution_events`: one append-only row per change to an institution's lifecycle,
    and per Stripe report on its invoice (§32.101).

    **Written in the transaction of the change it records**, for the reason
    `entitlement_snapshots` is: an audit trail written by a separate step has holes in it
    exactly where something went wrong. Nothing updates or deletes a row here.

    **An operator's row names who acted and what they relied on.** Institutional payment
    may be manual, local or in cash, so the evidence behind a lapse or a renewal is a human
    record — a transfer reference, a receipt, an email — and it is the part a later reader
    most needs. The check constraints make both mandatory for every operator kind, and a
    Stripe event id mandatory for every Stripe one.

    **A designation also names the two accounts** (migration 0085, the founders' decision of
    2026-12-12): the one it made the admin and the one it replaced, because "who could see the
    seat list, and since when" is the question that row exists to answer. A provisioning that
    names the admin is the institution's first designation, so its row names that account and no
    previous one. No other kind may name either (`admins_only_on_designation`).

    **Readable after a rollback.** `kind`, `from_status` and `to_status` are read through
    `read_tolerant_enum`, so a row of a kind or status a later release added surfaces as an
    `UnknownEnumValue` instead of failing every read of the institution's history. Nothing
    decides anything from a stored row's values; `Institution.status`, which the lifecycle does
    branch on, stays strict (`tests/eulen/data/test_enum_tolerance.py`).
    """

    __tablename__ = "institution_events"
    __table_args__ = (
        ForeignKeyConstraint(
            ["institution_id"],
            ["institutions.id"],
            name="fk_institution_events_institution_id_institutions",
        ),
        # The one read: an institution's history, in order (`GET .../institutions/{id}`).
        Index("ix_institution_events_institution_id_at", "institution_id", "at"),
        CheckConstraint(
            "kind IN ('invoice_paid', 'invoice_payment_failed') "
            "OR (actor IS NOT NULL AND evidence IS NOT NULL)",
            name="operator_attributed",
        ),
        CheckConstraint(
            "kind NOT IN ('invoice_paid', 'invoice_payment_failed') OR stripe_event_id IS NOT NULL",
            name="stripe_attributed",
        ),
        ForeignKeyConstraint(
            ["admin_user_id"],
            ["users.id"],
            name="fk_institution_events_admin_user_id_users",
            ondelete="SET NULL",
        ),
        ForeignKeyConstraint(
            ["previous_admin_user_id"],
            ["users.id"],
            name="fk_institution_events_previous_admin_user_id_users",
            ondelete="SET NULL",
        ),
        CheckConstraint(
            "kind = 'admin_designated' "
            "OR (kind = 'provisioned' AND previous_admin_user_id IS NULL) "
            "OR (admin_user_id IS NULL AND previous_admin_user_id IS NULL)",
            name="admins_only_on_designation",
        ),
        CheckConstraint(
            "(seats IS NULL OR seats > 0) AND (seats IS NULL OR kind NOT IN ('lapsed', 'renewed', "
            "'admin_designated', 'invoice_paid', 'invoice_payment_failed'))",
            name="seats_only_where_keys_were_issued",
        ),
        CheckConstraint("discount IS NULL OR seats IS NOT NULL", name="discount_is_of_seats"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    institution_id: Mapped[uuid.UUID] = mapped_column(nullable=False)

    kind: Mapped[InstitutionEventKind | UnknownEnumValue] = mapped_column(
        read_tolerant_enum(InstitutionEventKind, "institution_event_kind"), nullable=False
    )
    """What the row records. **An `UnknownEnumValue` for a kind this release does not know** —
    a row a later release wrote, read after a rollback to this one — rather than an error that
    would take the institution's whole history with it (the founders' decision of 2026-12-12,
    `ReadTolerantEnum`). Writes accept only an `InstitutionEventKind`."""

    from_status: Mapped[InstitutionStatus | UnknownEnumValue | None] = mapped_column(
        read_tolerant_enum(InstitutionStatus, "institution_status"), default=None
    )
    """The status before the event, or null on provisioning, which has no before."""

    to_status: Mapped[InstitutionStatus | UnknownEnumValue] = mapped_column(
        read_tolerant_enum(InstitutionStatus, "institution_status"), nullable=False
    )
    """The status once the event applied. Equal to `from_status` on a Stripe report, which
    moves nothing, and on a renewal of an institution that had not lapsed."""

    paid_through: Mapped[datetime | None] = mapped_column(default=None)
    """The term end a provisioning or a renewal set every seat to; null otherwise."""

    seats: Mapped[int | None] = mapped_column(Integer, default=None)
    """How many seats the event issued keys for: the seats a provisioning or an addition minted,
    or the unredeemed ones a replacement gave new keys. Null on every other kind, and on a
    provisioning recorded before migration 0104, which was not backfilled."""

    discount: Mapped[Decimal | None] = mapped_column(Numeric(5, 4), default=None)
    """The discount the seats a provisioning or an addition minted were sold at, so each part of
    a pool reconciles against its own invoice. Null otherwise."""

    actor: Mapped[str | None] = mapped_column(default=None)
    """The operator the signed request named, or null on a Stripe report.

    The administrative surface authenticates the operator's *tooling* by signature (§23.2),
    not a person, so this is what that tooling attested — recorded as given, because the
    signature is what makes it more than a claim anyone could have typed."""

    evidence: Mapped[str | None] = mapped_column(default=None)
    """What the operator relied on — the invoice, transfer or receipt, and why. Bounded at
    the request (`billing.admin`), required for every operator kind."""

    stripe_event_id: Mapped[str | None] = mapped_column(unique=True, default=None)
    """The Stripe event a report came from. Unique, so a report is recorded once however
    often Stripe delivers it."""

    stripe_invoice_id: Mapped[str | None] = mapped_column(default=None)
    """The institution's invoice a Stripe report is about, so an operator can find it
    without reading the stored envelope."""

    admin_user_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """On a designation, the account it made the admin; on a provisioning, the admin it named, if
    any; null on every other kind (the `admins_only_on_designation` check). Also null on a row
    recorded before migration 0085, which was not backfilled, and once that account's row is gone
    (`ON DELETE SET NULL`: an audit row must never be what stops an account being removed)."""

    previous_admin_user_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """On a designation, the account that stopped being the admin by it — null when the
    institution had none. Always null on a provisioning, which has no previous admin, and on
    every other kind; null too on a row recorded before migration 0085, and once that account's
    row is gone, as `admin_user_id` is."""

    at: Mapped[datetime] = mapped_column(nullable=False)
    """When it happened: the operator's request, or the event's creation at Stripe — not
    when this row was written, for the reason `EntitlementSnapshot.at` gives."""


class InstitutionExport(Base):
    """`institution_exports`: one append-only row per download of an institution's student
    list (`GET /v1/institution/usage/export`, §19.6).

    **The export is a copy of student data leaving Eulen**, every holder's address and usage in
    a file nobody here can see again, so who took it, for which institution, how many students
    it named and when is recorded — in the transaction that read the rows, so a file that was
    produced always has its row. Nothing updates or deletes a row here.

    **Its own table, not an `institution_events` kind** (the founders' decision of 2026-12-12).
    A new value on `institution_event_kind` is a value the previous release's ORM cannot read
    back, so a rollback past it would fail on the institution's history page; a new table is
    invisible to that release. (Releases from migration 0085's on read an unknown kind
    tolerantly — `InstitutionEvent.kind` — but the one this table shipped beside did not.) It
    is also a different kind of fact: an event is an operator changing the licence, while this
    is the institution's own admin reading it.

    **The admin is a nullable reference that clears itself** (`ON DELETE SET NULL`). Account
    deletion is soft today (§4.6), but an audit row must never be the thing that stops an
    account being removed; the institution, the count and the instant outlive it.
    """

    __tablename__ = "institution_exports"
    __table_args__ = (
        ForeignKeyConstraint(
            ["institution_id"],
            ["institutions.id"],
            name="fk_institution_exports_institution_id_institutions",
        ),
        ForeignKeyConstraint(
            ["admin_user_id"],
            ["users.id"],
            name="fk_institution_exports_admin_user_id_users",
            ondelete="SET NULL",
        ),
        # The one read: an institution's exports, in order.
        Index("ix_institution_exports_institution_id_at", "institution_id", "at"),
        CheckConstraint("row_count >= 0", name="row_count_not_negative"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    institution_id: Mapped[uuid.UUID] = mapped_column(nullable=False)

    admin_user_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The admin account that downloaded the file, or null once that account's row is gone."""

    row_count: Mapped[int] = mapped_column(Integer, nullable=False)
    """How many students the file named: one row per seat in use."""

    at: Mapped[datetime] = mapped_column(nullable=False)
    """When the file was produced — the instant its rows were read, and the date in its name."""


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
    """SHA-256 of the normalised key. See `_KEY_GROUPS` for why a plain hash is correct
    here."""
    return hashlib.sha256(normalise_key(key).encode("ascii")).hexdigest()


@dataclass(frozen=True, slots=True)
class ProvisionedSeats:
    """The result of provisioning, carrying the plaintext keys exactly once."""

    institution: Institution
    keys: tuple[str, ...]
    """Returned to the operator and never stored. There is no second chance to read them; a
    lost list is answered with new keys (`replace_keys`), never with the old ones."""


def _discount_applied(
    tier: Tier, seats: int, *, discount: Decimal | None, discount_limit: Decimal | None
) -> Decimal:
    """The discount seats are sold at in a pool of `seats`: the one agreed, or the schedule's band.

    An agreed rate is validated against the band's floor, so a typo cannot record a discount the
    schedule would not have offered — a deal can be better than the schedule, and recording one
    that is worse is almost always a mistake rather than a negotiation — and against the plan's
    cost ceiling (`discount_limit`, §32.107), which holds the band itself down too.
    """
    band = discount_for(seats)
    floor = band.discount if discount_limit is None else min(band.discount, discount_limit)
    applied = floor if discount is None else discount
    if discount_limit is not None and applied > discount_limit:
        raise ValueError(
            f"A {tier.value} seat can be discounted by at most {discount_limit:.2%}: it keeps "
            "its plan's windows whatever it sold for (§32.107)."
        )
    if applied < floor:
        raise ValueError(
            f"A {seats}-seat institution qualifies for at least {floor:.2%}; "
            f"{applied:.2%} was supplied."
        )
    if applied >= 1:
        raise ValueError("A 100% discount is a free seat pool, not a licence.")
    return applied


async def _mint(
    session: AsyncSession, institution: Institution, count: int, *, paid_through: datetime
) -> tuple[str, ...]:
    """`count` new unredeemed seats of the institution, and their keys in plaintext."""
    keys = tuple(mint_key() for _ in range(count))
    session.add_all(
        InstitutionSeat(
            institution_id=institution.id,
            activation_key_hash=hash_key(key),
            status=SeatStatus.AVAILABLE,
            paid_through=paid_through,
        )
        for key in keys
    )
    await session.flush()
    return keys


async def provision(
    session: AsyncSession,
    *,
    name: str,
    tier: Tier,
    seats: int,
    paid_through: datetime,
    actor: str,
    evidence: str,
    at: datetime,
    discount: Decimal | None = None,
    discount_limit: Decimal | None = None,
    institution_id: uuid.UUID | None = None,
    admin_user_id: uuid.UUID | None = None,
    stripe_customer_id: str | None = None,
) -> ProvisionedSeats:
    """Create an institution and mint its seats (§19.6). Does not commit.

    `discount` overrides the schedule, which is what a negotiated 500+ deal needs; when
    it is absent the schedule's band applies (`_discount_applied` bounds both).

    **`paid_through` is the contract's term end, stated rather than assumed** (§32.101).
    Every seat carries it, and it is the date a redeemed seat stops; an institutional term
    can start on an academic calendar rather than on the day the deal closed, so a year
    from now would be a guess about money. It must lie in the future — a seat pool born
    expired could not be redeemed at all.

    **`institution_id` is the operator's to choose**, because the answer that would tell them
    it can be lost on the way. A repeat under the same id is refused rather than sold as a
    second pool, and the institution can then be read by it and its keys replaced.

    **A Stripe customer names one institution, and never a student.** An event for an
    institution's customer is recorded against the institution and never reaches a plan,
    so a customer id already on a student's account would make that student's own
    subscription events vanish into the institution's history.

    **The admin it names is a live account** (`AccountNotFoundError` otherwise), and no
    other institution's admin.
    """
    if tier is Tier.IDLE:
        raise ValueError("An institutional seat is a Plus, Pro or Max subscription (§19.6).")
    if seats <= 0:
        raise ValueError("An institution must be provisioned at least one seat.")
    if paid_through <= at:
        raise ValueError("A seat must be paid through a date that has not yet passed.")

    applied = _discount_applied(tier, seats, discount=discount, discount_limit=discount_limit)

    if institution_id is not None:
        # A repeat sent while the first is still minting waits for it here.
        await lock_content_address(session, "institution", str(institution_id))
        if await session.get(Institution, institution_id) is not None:
            raise ValueError(
                "An institution with that id is already provisioned, and nothing was provisioned "
                "again. If its keys never reached you, replace them."
            )

    if stripe_customer_id is not None:
        if await institution_for_customer(session, stripe_customer_id) is not None:
            raise ValueError("That Stripe customer is already another institution's.")
        held_by_student = await session.scalar(
            select(Subscription.id).where(Subscription.stripe_customer_id == stripe_customer_id)
        )
        if held_by_student is not None:
            raise ValueError("That Stripe customer is a student's, not an institution's.")

    if admin_user_id is not None and await _administering(session, admin_user_id) is not None:
        raise ValueError(ADMINISTERS_ANOTHER)

    institution = Institution(
        id=institution_id or uuid.uuid4(),
        name=name,
        tier=tier,
        # §19.6: a seat is a full **annual** Plus, Pro or Max subscription.
        billing_interval=BillingInterval.YEAR,
        seat_count=seats,
        discount=applied,
        status=InstitutionStatus.ACTIVE,
        admin_user_id=admin_user_id,
        stripe_customer_id=stripe_customer_id,
    )
    session.add(institution)
    await session.flush()

    keys = await _mint(session, institution, seats, paid_through=paid_through)
    await _record(
        session,
        institution,
        InstitutionEventKind.PROVISIONED,
        from_status=None,
        paid_through=paid_through,
        actor=actor,
        evidence=evidence,
        seats=seats,
        discount=applied,
        # Naming the admin here is the institution's first designation; there is no previous one.
        admin_user_id=admin_user_id,
        at=at,
    )

    logger.info(
        "Institution provisioned",
        extra={
            "institution_id": str(institution.id),
            "seat_count": seats,
            "institution_tier": tier.value,
        },
    )
    return ProvisionedSeats(institution=institution, keys=keys)


async def _term_end(session: AsyncSession, institution: Institution) -> datetime | None:
    """The latest `paid_through` of the institution's seats — the end of its term."""
    latest: datetime | None = await session.scalar(
        select(func.max(InstitutionSeat.paid_through)).where(
            InstitutionSeat.institution_id == institution.id
        )
    )
    return latest


@dataclass(frozen=True, slots=True)
class IssuedKeys:
    """What an addition or a replacement did, carrying the new plaintext keys exactly once."""

    institution: Institution
    keys: tuple[str, ...]
    """Empty when there was nothing to do, which records nothing either."""


async def add_seats(
    session: AsyncSession,
    institution_id: uuid.UUID,
    *,
    seats: int,
    actor: str,
    evidence: str,
    at: datetime,
    discount: Decimal | None = None,
    discount_limit: Decimal | None = None,
) -> IssuedKeys | None:
    """Grow the institution's pool to `seats` in all, on an operator's word. Does not commit.

    **New keys, ending on the same date as the rest** (founders, 2026-12-21). Every seat of an
    institution shares one term end — the seat sweep, the renewal and the usage view all rest on
    it — so an added seat takes the term in force rather than a date of its own.

    **The new total, never the number to add.** A request repeated after a timeout, or replayed,
    finds the pool already that size and mints nothing, where "add twenty" twice would be forty
    paid seats. The keys of a first answer that never arrived are then replaced, by its event
    (`replace_keys`).

    **Priced for the pool it makes**: `discount` is what the added seats were sold at, or the
    schedule's band for the new total, inside the same bounds as a provisioning's. It is recorded
    with the addition; the seats already sold keep the discount they were sold at.

    **Refused, as a `ValueError`**, for a smaller pool (a seat sold is not taken back), and for an
    institution that has lapsed or whose term has ended, where a new key could not be redeemed:
    it is renewed first. `None` for an institution that does not exist.

    Locks the institution, as a renewal does, so the two cannot leave seats on two dates.
    """
    institution = await session.get(Institution, institution_id, with_for_update=True)
    if institution is None:
        return None
    if seats < institution.seat_count:
        raise ValueError(
            f"This institution has {institution.seat_count} seats, and a pool only grows. "
            "Send the new total, not the number to add."
        )
    if seats == institution.seat_count:
        return IssuedKeys(institution=institution, keys=())
    paid_through = await _term_end(session, institution)
    if institution.status is InstitutionStatus.LAPSED or paid_through is None or paid_through <= at:
        raise ValueError("This institution's term is not in force. Renew it before adding seats.")
    applied = _discount_applied(
        institution.tier, seats, discount=discount, discount_limit=discount_limit
    )

    added = seats - institution.seat_count
    keys = await _mint(session, institution, added, paid_through=paid_through)
    institution.seat_count = seats
    await _record(
        session,
        institution,
        InstitutionEventKind.SEATS_ADDED,
        from_status=institution.status,
        seats=added,
        discount=applied,
        actor=actor,
        evidence=evidence,
        at=at,
    )
    logger.info(
        "Institution seats added",
        extra={
            "institution_id": str(institution.id),
            "seats_added": added,
            "seat_count": seats,
        },
    )
    return IssuedKeys(institution=institution, keys=keys)


async def replace_keys(
    session: AsyncSession,
    institution_id: uuid.UUID,
    *,
    issued_by: uuid.UUID | None,
    actor: str,
    evidence: str,
    at: datetime,
) -> IssuedKeys | None:
    """Give unredeemed seats new keys, for an institution that lost its list. Does not commit.

    **The old keys stop working in the same write**, which is what makes this safe to do on a
    lost list: whoever finds it holds nothing, and the pool is the size it was. No key is ever
    read back — only its hash was kept (§19.6).

    **Every unredeemed seat, or only those one event minted** (`issued_by`, the `id` of a
    provisioning or an addition). The second is for a list that never arrived: replacing every
    key would also stop the ones the institution has already given to students. The seats an event
    minted are the ones created in its transaction, which Postgres gives one `created_at`.

    **A redeemed seat is never touched**: it stays its student's to the term's end (founders,
    2026-12-21). A redemption under way either finishes first, and its seat is skipped, or waits
    on the row and is refused as any key that is no longer valid.

    **Refused, as a `ValueError`**, for an event that is not this institution's or minted no
    seats. `None` for an institution that does not exist.
    """
    institution = await session.get(Institution, institution_id, with_for_update=True)
    if institution is None:
        return None
    unredeemed = (
        select(InstitutionSeat)
        .where(InstitutionSeat.institution_id == institution.id)
        .where(InstitutionSeat.status == SeatStatus.AVAILABLE)
        .order_by(InstitutionSeat.id)
        .with_for_update()
    )
    if issued_by is not None:
        minted_at = await session.scalar(
            select(InstitutionEvent.created_at)
            .where(InstitutionEvent.id == issued_by)
            .where(InstitutionEvent.institution_id == institution.id)
            .where(
                InstitutionEvent.kind.in_(
                    (InstitutionEventKind.PROVISIONED, InstitutionEventKind.SEATS_ADDED)
                )
            )
        )
        if minted_at is None:
            raise ValueError("That event did not add seats to this institution.")
        unredeemed = unredeemed.where(InstitutionSeat.created_at == minted_at)

    keys: list[str] = []
    for seat in (await session.scalars(unredeemed)).all():
        key = mint_key()
        seat.activation_key_hash = hash_key(key)
        keys.append(key)
    if not keys:
        return IssuedKeys(institution=institution, keys=())
    await _record(
        session,
        institution,
        InstitutionEventKind.KEYS_REPLACED,
        from_status=institution.status,
        seats=len(keys),
        actor=actor,
        evidence=evidence,
        at=at,
    )
    logger.info(
        "Institution keys replaced",
        extra={"institution_id": str(institution.id), "keys_replaced": len(keys)},
    )
    return IssuedKeys(institution=institution, keys=tuple(keys))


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

    Returns `None` for a key that is unknown, already redeemed, past its seat's
    `paid_through`, or belongs to a lapsed institution. **One outcome for all four**,
    deliberately: distinguishing them would tell someone probing keys which of their
    guesses was closer (§21.2). A seat past its term is refused because a student who
    claimed one would be on a plan nobody is paying for, ended by the next sweep.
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
        .where(InstitutionSeat.paid_through > now)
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


async def institution_for_customer(session: AsyncSession, customer_id: str) -> Institution | None:
    """The institution whose lump invoice is raised against this Stripe customer, or `None`.

    At most one, by the unique constraint on the column — which is what lets the webhook
    path attribute an event to an institution at all (§32.101).
    """
    found = await session.execute(
        select(Institution).where(Institution.stripe_customer_id == customer_id)
    )
    return found.scalars().first()


@dataclass(frozen=True, slots=True)
class HeldSeat:
    """A seat an account holds that is still paid for, and the institution it is from."""

    seat: InstitutionSeat
    institution: Institution


async def held_seat(
    session: AsyncSession, subscription: Subscription, *, now: datetime
) -> HeldSeat | None:
    """The seat this account redeemed, if it is still paid for, or `None` (§19.6, §32.101).

    "Held" means the seat the row names, redeemed by this same account, before its own
    `paid_through` — and nothing about the institution's status, because a lapse stops new
    redemptions and leaves a redeemed seat running to its date. Three decisions read it: a
    second key is refused while one is held, a personal plan that ends falls back to it, and
    a renewal's resumed holders are the ones it would still cover.
    """
    seat = await _redeemed_seat(session, subscription)
    if seat is None or seat.paid_through <= now:
        return None
    return HeldSeat(seat=seat, institution=await institution_of(session, seat))


async def lapsed_seat(
    session: AsyncSession, subscription: Subscription, *, now: datetime
) -> HeldSeat | None:
    """The seat this account redeemed, if its term has passed, or `None`: `held_seat`'s other
    half.

    A renewal resumes the holders it finds paused on such a seat (`renew`), so a plan that ends
    over one (§19.7) leaves the account paused on it, as the seat sweep does (`pause_ended`).
    """
    seat = await _redeemed_seat(session, subscription)
    if seat is None or seat.paid_through > now:
        return None
    return HeldSeat(seat=seat, institution=await institution_of(session, seat))


async def _redeemed_seat(
    session: AsyncSession, subscription: Subscription
) -> InstitutionSeat | None:
    """The seat the plan's row names, where this same account redeemed it."""
    seat_id = subscription.institution_seat_id
    if seat_id is None:
        return None
    seat = await session.get(InstitutionSeat, seat_id)
    if seat is None or seat.redeemed_by_user_id != subscription.user_id:
        return None
    return seat


async def covered_otherwise(
    session: AsyncSession,
    subscription: Subscription,
    *,
    besides: str | None,
    now: datetime,
) -> bool:
    """Whether the account is covered by something §19.6's fallback must never replace: a plan
    the student pays for other than the subscription `besides`, a seat still paid for, or a
    plan staff gave free (§19.7).

    Asked by both authors of a fallback's outcome — the sweep, from Stripe's answer, and the
    webhook for the subscription it created — before either moves the plan. Moving it
    anyway is how a fallback started in the seconds before a student bought their own plan,
    or redeemed another institution's key, or had their seat renewed, became the plan in force
    while the other kept billing (§32.101). Such a fallback is left where it is, and the seat
    sweep ends it at its period end.
    """
    if personal_plan_in_force(subscription) and subscription.stripe_subscription_id != besides:
        return True
    if subscription.status is SubscriptionStatus.GRANTED:
        # Granted in the seconds the charge was in flight, after the seat's term had passed.
        return True
    return (
        subscription.status is SubscriptionStatus.INSTITUTIONAL
        and await held_seat(session, subscription, now=now) is not None
    )


async def cover(
    session: AsyncSession,
    user_id: uuid.UUID,
    held: HeldSeat,
    *,
    reason: TransitionReason,
    at: datetime,
) -> Subscription:
    """Put the account on the seat it holds: the institution's tier, annual, `institutional`,
    and dated to the seat's own paid-through (§19.6, §32.101).

    The date is **set, not passed**: `transition` clears the period of the plan the account
    left along with its subscription, and the seat's own term takes its place.

    **The Stripe subscription id is cleared** (`transition`'s `clear_stripe_subscription`):
    the column is null on a seat, and a paused plan's or an ended fallback's id left on the
    row would let a later event about that subscription match it and move the seat's plan.
    A fallback that is still running is found through its charge row, not this column.
    """
    subscription = await transition(
        session,
        user_id,
        tier=held.institution.tier,
        status=SubscriptionStatus.INSTITUTIONAL,
        reason=reason,
        at=at,
        billing_interval=held.institution.billing_interval,
        institution_seat_id=held.seat.id,
        clear_stripe_subscription=True,
    )
    subscription.current_period_end = held.seat.paid_through
    await session.flush()
    return subscription


@dataclass(frozen=True, slots=True)
class Lapse:
    """What a lapse did. `changed` is false for an institution that had already lapsed."""

    institution: Institution
    changed: bool


async def lapse(
    session: AsyncSession,
    institution_id: uuid.UUID,
    *,
    actor: str,
    evidence: str,
    at: datetime,
) -> Lapse | None:
    """Mark an institution lapsed, on an operator's word (§32.100, §32.101). Does not commit.

    **New redemptions stop at once, and nothing else changes.** A seat already redeemed runs
    to its own `paid_through` — the founder's decision of 2026-10-22 — so a lapse on the
    morning a renewal is late cuts nobody off mid-term, and a student whose seat has a month
    left keeps that month.

    **Idempotent**: lapsing a lapsed institution changes nothing and records nothing, so an
    operator's retry after a timeout cannot write a second row claiming a second lapse.
    `None` for an institution that does not exist.
    """
    institution = await session.get(Institution, institution_id, with_for_update=True)
    if institution is None:
        return None
    if institution.status is InstitutionStatus.LAPSED:
        return Lapse(institution=institution, changed=False)

    previous = institution.status
    institution.status = InstitutionStatus.LAPSED
    await session.flush()
    await _record(
        session,
        institution,
        InstitutionEventKind.LAPSED,
        from_status=previous,
        actor=actor,
        evidence=evidence,
        at=at,
    )
    logger.info("Institution lapsed", extra={"institution_id": str(institution.id)})
    return Lapse(institution=institution, changed=True)


@dataclass(frozen=True, slots=True)
class Renewal:
    """What a renewal did."""

    institution: Institution
    changed: bool
    """False for a repeated renewal: an active institution already paid through this date."""

    reinstated: bool
    """Whether the institution had lapsed and is now active again."""

    holders_resumed: int
    """Holders whose seat had paused them and now covers them again."""


async def renew(
    session: AsyncSession,
    institution_id: uuid.UUID,
    *,
    paid_through: datetime,
    actor: str,
    evidence: str,
    at: datetime,
) -> Renewal | None:
    """Extend an institution's term to `paid_through`, on an operator's word. Does not commit.

    **Every seat is extended**, redeemed or not — a renewal is of the licence, and a seat
    nobody has claimed yet stays claimable for the new term. A lapsed institution returns to
    `active`: §32.100's lapse is reversible, and a returning customer is not re-provisioned.

    **What it does to students** is exactly what the seat already covers, and nothing a
    personal plan pays for:

    - an account on the seat has its displayed term moved to the new date;
    - an account the seat's end had paused is put back on it (`SEAT_RESUMED`) — §19.5's
      resume, so everything it had picks up exactly where it was;
    - an account on a personal plan is left alone. If that plan is the fallback that took
      over when the seat ran out, the seat sweep sets it to end at its period end, after
      which the seat takes over again (`eulen.billing.seats`).

    **Refused, as a `ValueError`, if the date has passed or would shorten the term** — a
    renewal that ended a running seat early would cut its holder off on a typo. Repeating a
    renewal an active institution already holds changes nothing and records nothing, so a
    retried request is safe. `None` for an institution that does not exist.

    Locks the institution, then its seats, then each holder's plan — the order the seat
    sweep and the redeem take the same rows in, so the three cannot deadlock.
    """
    if paid_through <= at:
        raise ValueError("A renewal must run to a date that has not yet passed.")
    institution = await session.get(Institution, institution_id, with_for_update=True)
    if institution is None:
        return None

    latest = await _term_end(session, institution)
    if latest is not None and paid_through < latest:
        raise ValueError(
            f"A renewal extends the term; this one would end it before {latest.isoformat()}."
        )
    previous = institution.status
    if previous is InstitutionStatus.ACTIVE and latest == paid_through:
        return Renewal(institution=institution, changed=False, reinstated=False, holders_resumed=0)

    institution.status = InstitutionStatus.ACTIVE
    await session.execute(
        update(InstitutionSeat)
        .where(InstitutionSeat.institution_id == institution.id)
        .values(paid_through=paid_through)
    )
    await session.execute(
        update(Subscription)
        .where(Subscription.institution_seat_id == InstitutionSeat.id)
        .where(Subscription.user_id == InstitutionSeat.redeemed_by_user_id)
        .where(InstitutionSeat.institution_id == institution.id)
        .where(Subscription.status == SubscriptionStatus.INSTITUTIONAL)
        .values(current_period_end=paid_through)
        .execution_options(synchronize_session="fetch")
    )
    paused = (
        (
            await session.execute(
                select(InstitutionSeat)
                .join(
                    Subscription,
                    (Subscription.institution_seat_id == InstitutionSeat.id)
                    & (Subscription.user_id == InstitutionSeat.redeemed_by_user_id),
                )
                .where(InstitutionSeat.institution_id == institution.id)
                .where(Subscription.status == SubscriptionStatus.PAUSED)
                # Locked as they are found, so a purchase being recorded for a holder
                # right now is waited for, and the plan they bought is left alone.
                .with_for_update(of=Subscription)
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    for seat in paused:
        holder = seat.redeemed_by_user_id
        if holder is None:  # pragma: no cover — the join requires it
            continue
        await cover(
            session,
            holder,
            HeldSeat(seat=seat, institution=institution),
            reason=TransitionReason.SEAT_RESUMED,
            at=at,
        )

    await _record(
        session,
        institution,
        InstitutionEventKind.RENEWED,
        from_status=previous,
        paid_through=paid_through,
        actor=actor,
        evidence=evidence,
        at=at,
    )
    logger.info(
        "Institution renewed",
        extra={
            "institution_id": str(institution.id),
            "reinstated": previous is InstitutionStatus.LAPSED,
            "holders_resumed": len(paused),
        },
    )
    return Renewal(
        institution=institution,
        changed=True,
        reinstated=previous is InstitutionStatus.LAPSED,
        holders_resumed=len(paused),
    )


ADMINISTERS_ANOTHER: Final = (
    "That account already administers another institution. One account administers at most "
    "one (§19.6); designate a different account, or move this one's institution to someone "
    "else first."
)
"""What an operator is told when the account they named is another institution's admin."""


class AccountNotFoundError(LookupError):
    """No live account is the one an operator named, by its address or by its id."""


class DesignationConflictError(Exception):
    """The address names more than one live account, or an account that already administers
    another institution. The message is for the operator."""


async def administered_by(session: AsyncSession, user_id: uuid.UUID) -> Institution | None:
    """The institution this account administers, or `None` (§19.6).

    One row at most: `admin_user_id` is the entire authorization model, and `designate_admin`
    and `provision` refuse to make an account the admin of a second institution.
    """
    found = await session.execute(
        select(Institution).where(Institution.admin_user_id == user_id).limit(1)
    )
    return found.scalars().first()


async def _administering(session: AsyncSession, user_id: uuid.UUID) -> Institution | None:
    """`administered_by`, read under a lock on the account's row; `AccountNotFoundError` when
    no live account has that id.

    The lock is what makes "at most one institution" hold under concurrency: two operators
    designating one account to two institutions at once would each lock only their own
    institution, find the account free, and both write. Locking the account serialises
    them, and the second reads the first's committed designation and is refused.
    """
    if not await lock_account(session, user_id):
        raise AccountNotFoundError
    return await administered_by(session, user_id)


async def _account_for(session: AsyncSession, email: str) -> uuid.UUID:
    """The one live account that signs in with `email`, compared case-insensitively.

    Case-insensitively because an operator types the address from a contract or an email
    thread, and the identity provider stores whatever case the person signed up with; both
    sides are lowered by Postgres, so the comparison is one function rather than Python's
    and the database's two. A deleted account is not a candidate — it cannot sign in, so it
    could never reach the page it would be given.

    `users.email` is not unique (`User.email` says why), so two live accounts can share an
    address. That is refused rather than resolved: picking one would hand a university's
    seat list to whichever account the database happened to return first.
    """
    found = (
        (
            await session.execute(
                select(User.id)
                .where(func.lower(User.email) == func.lower(email))
                .where(User.deleted_at.is_(None))
                .limit(2)
            )
        )
        .scalars()
        .all()
    )
    if not found:
        raise AccountNotFoundError
    if len(found) > 1:
        raise DesignationConflictError(
            "More than one account signs in with that address, so it does not name one "
            "account. Nothing was changed."
        )
    return found[0]


@dataclass(frozen=True, slots=True)
class Designation:
    """What a designation did. `changed` is false when the account was already the admin."""

    institution: Institution
    changed: bool


async def designate_admin(
    session: AsyncSession,
    institution_id: uuid.UUID,
    *,
    email: str,
    actor: str,
    evidence: str,
    at: datetime,
) -> Designation | None:
    """Make the account that signs in with `email` the institution's one admin, on an
    operator's word (§19.6). Does not commit.

    **Why it exists.** `provision` can name the admin only if the account already exists, and
    a deal usually closes before the person who will run the page has signed up — without
    this, such an institution could never reach its own dashboard. It also moves the role
    when the person changes: the new account becomes the admin and the old one stops being
    one in the same write, because there is one `admin_user_id` and no list (§19.6: no
    multi-admin, no roles).

    **Refused** with `AccountNotFoundError` when no live account uses the address, and with
    `DesignationConflictError` when the address names two accounts or the account already
    administers another institution. **Idempotent**: designating the current admin changes
    and records nothing. `None` for an institution that does not exist.

    Locks the institution, then the account — and nothing else locks the two in the other
    order.
    """
    institution = await session.get(Institution, institution_id, with_for_update=True)
    if institution is None:
        return None
    user_id = await _account_for(session, email)
    administered = await _administering(session, user_id)
    if administered is not None and administered.id != institution.id:
        raise DesignationConflictError(ADMINISTERS_ANOTHER)
    if institution.admin_user_id == user_id:
        return Designation(institution=institution, changed=False)

    previous = institution.admin_user_id
    institution.admin_user_id = user_id
    await session.flush()
    await _record(
        session,
        institution,
        InstitutionEventKind.ADMIN_DESIGNATED,
        from_status=institution.status,
        actor=actor,
        evidence=evidence,
        admin_user_id=user_id,
        previous_admin_user_id=previous,
        at=at,
    )
    logger.info(
        "Institution admin designated",
        extra={
            "institution_id": str(institution.id),
            "user_id": str(user_id),
            "previous_user_id": None if previous is None else str(previous),
        },
    )
    return Designation(institution=institution, changed=True)


async def record_signal(
    session: AsyncSession,
    institution: Institution,
    kind: InstitutionEventKind,
    *,
    stripe_event_id: str,
    stripe_invoice_id: str | None,
    at: datetime,
) -> None:
    """Record what Stripe reported about the institution's own invoice (§32.101).

    **Recorded, never acted on.** Lapse and renewal are an operator's (§32.100), and the
    processor is not the whole of institutional money: a failed card may be followed by a
    bank transfer, and a paid invoice does not say which term it bought. What this gives the
    operator is the signal, in the institution's history, beside their own actions.
    """
    if kind not in STRIPE_SIGNALS:
        raise ValueError(f"{kind.value} is an operator's action, not a Stripe report.")
    await _record(
        session,
        institution,
        kind,
        from_status=institution.status,
        stripe_event_id=stripe_event_id,
        stripe_invoice_id=stripe_invoice_id,
        at=at,
    )


async def _record(
    session: AsyncSession,
    institution: Institution,
    kind: InstitutionEventKind,
    *,
    from_status: InstitutionStatus | None,
    at: datetime,
    paid_through: datetime | None = None,
    seats: int | None = None,
    discount: Decimal | None = None,
    actor: str | None = None,
    evidence: str | None = None,
    stripe_event_id: str | None = None,
    stripe_invoice_id: str | None = None,
    admin_user_id: uuid.UUID | None = None,
    previous_admin_user_id: uuid.UUID | None = None,
) -> None:
    """Append one `institution_events` row in the caller's transaction."""
    session.add(
        InstitutionEvent(
            institution_id=institution.id,
            kind=kind,
            from_status=from_status,
            to_status=institution.status,
            paid_through=paid_through,
            seats=seats,
            discount=discount,
            actor=actor,
            evidence=evidence,
            stripe_event_id=stripe_event_id,
            stripe_invoice_id=stripe_invoice_id,
            admin_user_id=admin_user_id,
            previous_admin_user_id=previous_admin_user_id,
            at=at,
        )
    )
    await session.flush()


@dataclass(frozen=True, slots=True)
class SeatTerm:
    """One account on a seat, and when its term ends — what the seat sweep acts on."""

    user_id: uuid.UUID
    seat_id: uuid.UUID
    institution_name: str
    tier: Tier
    paid_through: datetime
    noticed: bool
    """Whether the holder was told this term ends (`mark_notice_raised`)."""


type Cursor = tuple[datetime, uuid.UUID]
"""Where a page of seats resumes: the last `(paid_through, seat_id)` the previous page held."""


def _on_a_seat(
    after: Cursor | None,
) -> Select[tuple[uuid.UUID, uuid.UUID, str, Tier, datetime, bool]]:
    """Every account whose plan is a seat, with that seat's institution and term, in
    `(paid_through, seat id)` order and after `after`.

    Driven from `subscriptions`, through the partial index on its institutional rows, so the
    sweep reads the seats in force rather than every seat that has ever expired. Paged by the
    key rather than by `LIMIT` alone: every seat of one institution shares its `paid_through`,
    so a first page of seats the sweep could not finish — Stripe unreachable — would otherwise
    be the only page it ever read, and every other seat behind it would wait.
    """
    statement = (
        select(
            Subscription.user_id,
            InstitutionSeat.id,
            Institution.name,
            Institution.tier,
            InstitutionSeat.paid_through,
            InstitutionSeat.notice_raised_for.is_not_distinct_from(InstitutionSeat.paid_through),
        )
        .join(InstitutionSeat, InstitutionSeat.id == Subscription.institution_seat_id)
        .join(Institution, Institution.id == InstitutionSeat.institution_id)
        .where(Subscription.status == SubscriptionStatus.INSTITUTIONAL)
        .order_by(InstitutionSeat.paid_through, InstitutionSeat.id)
    )
    if after is not None:
        statement = statement.where(
            tuple_(InstitutionSeat.paid_through, InstitutionSeat.id)
            > tuple_(literal(after[0]), literal(after[1]))
        )
    return statement


async def seats_ending(
    session: AsyncSession,
    *,
    now: datetime,
    until: datetime,
    limit: int,
    after: Cursor | None = None,
) -> tuple[SeatTerm, ...]:
    """Accounts on a seat that ends after `now` and by `until`, not yet told it will."""
    rows = await session.execute(
        _on_a_seat(after)
        .where(InstitutionSeat.paid_through > now)
        .where(InstitutionSeat.paid_through <= until)
        .where(
            or_(
                InstitutionSeat.notice_raised_for.is_(None),
                InstitutionSeat.notice_raised_for != InstitutionSeat.paid_through,
            )
        )
        .limit(limit)
    )
    return tuple(SeatTerm(*row) for row in rows.tuples())


async def seats_ended(
    session: AsyncSession, *, now: datetime, limit: int, after: Cursor | None = None
) -> tuple[SeatTerm, ...]:
    """Accounts still on a seat whose `paid_through` has passed, oldest first."""
    rows = await session.execute(
        _on_a_seat(after).where(InstitutionSeat.paid_through <= now).limit(limit)
    )
    return tuple(SeatTerm(*row) for row in rows.tuples())


async def mark_notice_raised(session: AsyncSession, term: SeatTerm) -> None:
    """Record that the holder was told about this term's end.

    Conditional on the term being unchanged, so a renewal that landed meanwhile keeps its
    own notice due rather than inheriting one sent about the date it replaced.
    """
    await session.execute(
        update(InstitutionSeat)
        .where(InstitutionSeat.id == term.seat_id)
        .where(InstitutionSeat.paid_through == term.paid_through)
        .values(notice_raised_for=term.paid_through)
    )


@dataclass(frozen=True, slots=True)
class EndedSeat:
    """A seat whose term has passed and the account still on it, both locked."""

    seat: InstitutionSeat
    institution: Institution
    subscription: Subscription


async def lock_ended(session: AsyncSession, term: SeatTerm, *, now: datetime) -> EndedSeat | None:
    """The seat and the account `term` names, locked, if both still say the seat has ended.

    Re-read under the locks because the sweep's listing was not: a renewal may have
    extended the seat since, or the account moved to a personal plan, and either one means
    there is nothing left for the sweep to end. Seat first, then plan — the order a renewal
    and a redeem take them in.
    """
    seat = await session.get(
        InstitutionSeat, term.seat_id, with_for_update=True, populate_existing=True
    )
    if seat is None or seat.paid_through > now:
        return None
    subscription = await resolve(session, term.user_id, for_update=True)
    if (
        subscription.status is not SubscriptionStatus.INSTITUTIONAL
        or subscription.institution_seat_id != seat.id
    ):
        return None
    return EndedSeat(
        seat=seat, institution=await institution_of(session, seat), subscription=subscription
    )


async def pause_ended(session: AsyncSession, ended: EndedSeat) -> Subscription:
    """§19.5's pause for an account whose seat ran out (`SEAT_LAPSED`), dated to the seat's
    own `paid_through` — the instant the plan actually stopped being paid for."""
    return await pause(
        session,
        ended.subscription.user_id,
        reason=TransitionReason.SEAT_LAPSED,
        at=ended.seat.paid_through,
    )
