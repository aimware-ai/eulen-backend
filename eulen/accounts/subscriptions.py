"""Plan state: `subscriptions`, `entitlement_snapshots`, and the pause that is not a
delete (§4.2, §19.2, §19.5, §32.58).

**Nothing here records money.** The payment processor in use is the sole source of
truth for money (§19.1, §19.2), so these tables carry *entitlement* state and the two
identifiers needed to talk to it — never a price, never an amount, never a
revenue figure. The columns are named for Stripe and hold the ids of whichever processor
wrote them (§32.165). A parallel revenue number in this schema would be a second source of
truth that can disagree with the first, and §23.2 deliberately gives the Track A event
vocabulary no revenue type for exactly the same reason.

**Downgrade and payment failure are the same thing, on purpose** (§19.5). A lapsed card
and a deliberate downgrade both produce `status = 'paused'`, because the same graceful
pause serves both and the product does not need to distinguish them. Re-upgrading picks
everything back up exactly where it was.

**Dormancy is computed at use time, never materialised** (§32.58). No job here deletes
or rewrites a student's scheduled tasks, skills or Council access on downgrade. A paused
Max subscriber's agent tasks stay in the database untouched; what changes is that
`entitlements.py` resolves them as dormant when something asks. That is what makes a
resume exact rather than approximately restored, and it is why `pause` below writes one
column and one append-only row and nothing else.

**Every transition writes an `entitlement_snapshots` row in the same transaction.**
§19.5 makes the pause/resume auditable, and an audit trail written by a separate step is
an audit trail with holes in it exactly where something went wrong.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Final, Protocol

from sqlalchemy import (
    Boolean,
    ForeignKeyConstraint,
    Index,
    Text,
    UniqueConstraint,
    inspect,
    select,
    text,
    update,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from config.base import AppSettings
from eulen.accounts.events.outbox import EventType, Outbox
from eulen.data.base import Base, UnknownEnumValue, UserScopedMixin, native_enum, read_tolerant_enum

logger = logging.getLogger(__name__)


class Tier(StrEnum):
    """§19.2's four plans, the free one included.

    **Compare tiers with `rank`, never with `<` and `>`.** This is a
    `StrEnum`, so the inherited comparison operators compare the *strings*, and those
    put `max` below `plus`. The operators are
    deliberately not overridden: overriding `__lt__` alone leaves `>` inherited and
    wrong, and a comparison that is correct in one direction is worse than one that is
    obviously absent in both.
    """

    IDLE = "idle"
    PLUS = "plus"
    PRO = "pro"
    MAX = "max"

    @property
    def rank(self) -> int:
        """Position in the tier ladder, least entitled first."""
        return _TIER_ORDER.index(self)


_TIER_ORDER: tuple[Tier, ...] = (Tier.IDLE, Tier.PLUS, Tier.PRO, Tier.MAX)
"""The ladder, least entitled first. Declared after the enum because `rank` reads it."""

DEFAULT_TIER = Tier.IDLE
"""The tier of an account that has never paid.

Idle is a real tier with real entitlements, not an absence of one (§3.2 of
`EULEN_UX_BLUEPRINT.md`): baseline grounded retrieval is universal across every tier
including this one (§10.1). A student with no `subscriptions` row is on Idle, which is
why `resolve` below returns a synthetic Idle subscription rather than `None` — a caller
that had to handle "no plan" would be a caller that can forget to.
"""


class BillingInterval(StrEnum):
    """§19.2's two billing periods. Annual ships at launch and is the default toggle
    position; monthly is demoted to secondary (`EULEN_UX_BLUEPRINT.md` §10.1)."""

    MONTH = "month"
    YEAR = "year"


def plan_price_usd(settings: AppSettings, tier: Tier, interval: BillingInterval) -> Decimal:
    """What `tier` costs per billing `interval`, in dollars."""
    prices = {
        (Tier.PLUS, BillingInterval.MONTH): settings.plan_price_plus_month_usd,
        (Tier.PLUS, BillingInterval.YEAR): settings.plan_price_plus_year_usd,
        (Tier.PRO, BillingInterval.MONTH): settings.plan_price_pro_month_usd,
        (Tier.PRO, BillingInterval.YEAR): settings.plan_price_pro_year_usd,
        (Tier.MAX, BillingInterval.MONTH): settings.plan_price_max_month_usd,
        (Tier.MAX, BillingInterval.YEAR): settings.plan_price_max_year_usd,
    }
    return Decimal(str(prices[(tier, interval)]))


def annual_discount(settings: AppSettings, tier: Tier) -> Decimal:
    """What paying yearly saves against twelve monthly payments, as a fraction of those."""
    twelve_months = plan_price_usd(settings, tier, BillingInterval.MONTH) * 12
    return (twelve_months - plan_price_usd(settings, tier, BillingInterval.YEAR)) / twelve_months


class SubscriptionStatus(StrEnum):
    """§4.2's five statuses.

    `paused` is §19.5's single answer to both a deliberate downgrade and a failed
    payment. `institutional` marks a seat covered by an institution's invoice rather
    than by the student's own card (§19.6) — the entitlement is identical to any other
    student's on that tier, and the status exists only so the billing surface knows who
    is paying. `granted` marks a plan staff gave the account free (§19.7): the same
    entitlement again, with nobody paying, and an open `plan_grants` row beside it for as
    long as the status holds.
    """

    ACTIVE = "active"
    PAST_DUE = "past_due"
    PAUSED = "paused"
    INSTITUTIONAL = "institutional"
    GRANTED = "granted"


PAYING_STATUSES: Final[frozenset[SubscriptionStatus]] = frozenset(
    {SubscriptionStatus.ACTIVE, SubscriptionStatus.PAST_DUE}
)
"""The statuses whose plan a card is paying for.

`active` is paid, and `past_due` is a card Stripe is still retrying — a payment in
progress rather than one that failed, which §19.5 keeps entitled. Every other status belongs
to a plan no card of the student's is being charged for: a paused plan has stopped, §19.6
bills an institutional seat to the institution, and a granted plan is free (§19.7).

Every caller asks this one question and must answer it identically — whether an invoice's
outcome may move a plan (`billing.service`), and whether a personal plan is in force
(`personal_plan_in_force` below), which a second checkout and a seat redemption both ask
(`billing.router`, §19.6). All of them are §4.2's one-plan-per-account rule arriving by a
different door. Declared once here, beside the statuses it describes, rather than as a
private copy in each.
"""


class TransitionReason(StrEnum):
    """Why a tier moved, recorded on the audit row (§19.5).

    A closed enum rather than free text: these rows are what a support conversation and
    a margin investigation both read, and a free-text reason is a column nobody can
    group by.
    """

    CHECKOUT = "checkout"
    """A completed Stripe Checkout raised the tier (§19.2).

    Recorded by the **subscription** event that follows the checkout, never by the checkout
    session itself: `checkout.session.completed` says a payment was started, and the
    subscription's own status is what says whether the plan is live. It is the reason for
    a first activation — the account had no Stripe subscription and now has one — which is
    precisely the transition a completed checkout caused."""

    RENEWAL = "renewal"
    """A subscription renewed at the same tier."""

    UPGRADE = "upgrade"
    """A plan change through the Stripe billing portal, upward."""

    DOWNGRADE = "downgrade"
    """A plan change through the portal, downward — §19.5's graceful pause."""

    PAYMENT_FAILED = "payment_failed"
    """A payment failed. Deliberately not distinguished from a downgrade in *effect*
    (§19.5); it is distinguished here only so the audit trail says what happened."""

    CANCELLED = "cancelled"
    """The subscription ended, at Stripe or at the end of its period."""

    SEAT_REDEEMED = "seat_redeemed"
    """An institutional activation key was redeemed (§19.6)."""

    SEAT_LAPSED = "seat_lapsed"
    """A seat reached its own paid-through date unrenewed, and §19.6's personal-card fallback
    did not take over — no consent, no card, a refused charge, or the fallback switched off
    (§32.101). §19.5's pause: the tier is kept and everything resumes on renewal."""

    SEAT_RESUMED = "seat_resumed"
    """A seat the account holds covers it again (§19.6, §32.101): its institution renewed
    after the seat had paused, or the personal plan that had taken the seat's place ended
    while the seat was still paid for."""

    SEAT_FALLBACK = "seat_fallback"
    """The seat ended and the student's own card took over at the seat's tier, monthly, on
    the consent they gave (§19.6's personal-card fallback, §32.101)."""

    GRANTED = "granted"
    """Staff gave the account the plan free (§19.7)."""

    GRANT_REVOKED = "grant_revoked"
    """A granted plan was ended before its time: by staff, or by the account's deletion."""

    GRANT_EXPIRED = "grant_expired"
    """A granted plan reached the date it was given until."""


class Subscription(Base, UserScopedMixin):
    """§4.2's `subscriptions`: one row per account, holding current plan state.

    Created on the first transition, not at signup. An account with no row is on
    `DEFAULT_TIER`, which is what `resolve` below returns — so a free student who never
    opens the billing page costs one row less and the read path has one shape.
    """

    __tablename__ = "subscriptions"
    __table_args__ = (
        # One plan per account. §19.6's institutional seat is a plan like any other, not
        # a second concurrent subscription, so there is no case where a student holds
        # two — and a unique constraint is what stops a duplicated webhook from
        # inventing one.
        UniqueConstraint("user_id"),
        ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_subscriptions_user_id_users"),
        # The seat sweep's read (`accounts.institutions.seats_ended`): the accounts whose plan
        # is a seat, by the seat. Partial, because nearly every row is a card or Idle, and an
        # index over them would cost a write on every webhook to serve a predicate nothing
        # else asks.
        Index(
            "ix_subscriptions_institution_seat_id",
            "institution_seat_id",
            postgresql_where=text("status = 'institutional'"),
        ),
        # Whose customer this is: asked for every payment event that names an account and a
        # customer (`billing.service`, which refuses one on file for another account, §32.165)
        # and when an institution is given one, which must not be a student's. Not partial:
        # nearly every row has one. It is written once, so the index costs a write at the
        # first purchase and none at a renewal.
        Index("ix_subscriptions_stripe_customer_id", "stripe_customer_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    tier: Mapped[Tier] = mapped_column(native_enum(Tier, "subscription_tier"), nullable=False)
    """The plan this account is on."""

    billing_interval: Mapped[BillingInterval | None] = mapped_column(
        native_enum(BillingInterval, "billing_interval"), default=None
    )
    """Monthly or annual, or null on a plan that is not billed (§4.2)."""

    status: Mapped[SubscriptionStatus] = mapped_column(
        native_enum(SubscriptionStatus, "subscription_status"), nullable=False
    )

    stripe_customer_id: Mapped[str | None] = mapped_column(default=None)
    """Stripe's customer identifier, or null before the student has ever transacted.

    Retained across a downgrade to Idle. Clearing it would mean a returning student
    becomes a second Stripe customer, and their payment history would split across two
    records that nothing in Stripe rejoins.
    """

    stripe_subscription_id: Mapped[str | None] = mapped_column(default=None)
    """Stripe's subscription identifier, or null on Idle and on an institutional seat —
    an institutional seat is covered by the institution's invoice, so no per-student
    Stripe subscription exists for it (§19.6)."""

    institution_seat_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The seat this subscription came from, or null (§4.2, §19.6).

    Deliberately **not** a foreign key, and this is the one place in this schema where
    that is a decision rather than an oversight: `institution_seats` also references the
    redeeming user, so a foreign key in both directions makes the two tables mutually
    dependent — an insert order problem at creation and a delete order problem at
    teardown, for a link `institution_seats.redeemed_by_user_id` already carries
    authoritatively. This column is the convenience direction of that same link.
    """

    current_period_end: Mapped[datetime | None] = mapped_column(default=None)
    """When the paid period ends, as Stripe reports it (§4.2) — or, on an institutional seat,
    the seat's own paid-through date (§19.6, §32.101).

    Read for display. It is **not** an enforcement input: entitlement follows `status`, which
    Stripe's webhooks move for a card and the seat sweep moves for a seat
    (`eulen.billing.seats`, from `institution_seats.paid_through`), so a clock skew or a
    missed webhook can never silently un-entitle a paying student.
    """

    ends_at_period_end: Mapped[bool] = mapped_column(
        Boolean, server_default=text("false"), default=False, nullable=False
    )
    """Whether the card plan on file is set to end at `current_period_end` rather than renew —
    a cancellation in the billing portal, which Stripe reports as `cancel_at_period_end` or a
    `cancel_at` date while the plan stays `active` until then.

    Read for display, like the period it qualifies: without it "Renews on 5 March" would be
    shown for a plan that ends on 5 March. Written from each subscription event that moves the
    plan, and false on every plan that is not a card plan (`transition`)."""

    subscription_event_at: Mapped[datetime | None] = mapped_column(default=None)
    """When the newest Stripe event applied to the subscription on file happened, as Stripe
    reports it (the event's `created`), or null.

    Stripe delivers at least once and in no particular order, so an update written before a
    newer one can arrive after it. Each subscription event is judged against this: one that
    happened earlier than what was already applied is ignored, rather than walking the plan's
    tier, status or set-to-end state back to what it was (`billing.service`). Cleared whenever
    the subscription on file changes, because it describes that subscription alone."""

    pending_stripe_subscription_id: Mapped[str | None] = mapped_column(default=None)
    """A Stripe subscription whose first payment had not completed when it was created, or
    null.

    Stripe creates a subscription before its first invoice is paid (`incomplete`). Such a
    subscription entitles nothing yet, so it must not move the plan — recording it as the plan
    would leave an account "paused" on a plan it never had, or put a seat holder back on the
    seat they were buying their way off. It is named here instead, and the first event that
    reports it entitled is applied as its creation would have been (`billing.service`).
    """

    departure_end_requested_for: Mapped[str | None] = mapped_column(default=None)
    """The Stripe subscription Stripe has confirmed it will end at its period end because the
    account was deleted (`eulen.billing.departures`), or null.

    An identifier rather than a flag, so that a subscription the account comes to be on after
    the deletion — a checkout opened before it and completed after — is a different one, and
    is ended in its turn: a deleted account whose plan in force is not the one named here is
    what the departure sweep looks for.
    """


class EntitlementSnapshot(Base, UserScopedMixin):
    """§4.2's `entitlement_snapshots`: append-only, one row per tier transition.

    §19.5 requires the pause and the resume to be auditable, which means the record has
    to survive the thing it records. Nothing updates or deletes a row here.
    """

    __tablename__ = "entitlement_snapshots"
    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_entitlement_snapshots_user_id_users"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    from_tier: Mapped[Tier | UnknownEnumValue] = mapped_column(
        read_tolerant_enum(Tier, "subscription_tier"), nullable=False
    )
    to_tier: Mapped[Tier | UnknownEnumValue] = mapped_column(
        read_tolerant_enum(Tier, "subscription_tier"), nullable=False
    )

    from_status: Mapped[SubscriptionStatus | UnknownEnumValue] = mapped_column(
        read_tolerant_enum(SubscriptionStatus, "subscription_status"), nullable=False
    )
    to_status: Mapped[SubscriptionStatus | UnknownEnumValue] = mapped_column(
        read_tolerant_enum(SubscriptionStatus, "subscription_status"), nullable=False
    )
    """Not in §4.2's column list, and not an addition to the model either: §19.5's pause
    is a *status* change that frequently leaves the tier alone — a past-due Plus
    subscriber is still on Plus — so a snapshot recording only tiers would show nothing
    happened on the transition the section is actually about."""

    reason: Mapped[TransitionReason | UnknownEnumValue] = mapped_column(
        read_tolerant_enum(TransitionReason, "entitlement_transition_reason"), nullable=False
    )

    at: Mapped[datetime] = mapped_column(nullable=False)
    """When the transition happened at Stripe — not when this row was written.

    Distinct from `created_at` because webhook delivery is at-least-once and can be
    delayed: a row written five minutes late must still say when the plan actually
    changed, or the audit trail is a record of Eulen's processing rather than of the
    student's account.
    """


class GrantEndCause(StrEnum):
    """How a granted plan ended (`plan_grants.end_cause`)."""

    REVOKED = "revoked"
    """Staff ended it, or the account was deleted (`ended_by` is then null)."""

    EXPIRED = "expired"
    """It reached `expires_at`."""

    REPLACED = "replaced"
    """Another plan took its place: a later grant (`ended_by` names who gave it), a plan the
    person bought, or an institution's key."""


class PlanGrant(Base, UserScopedMixin):
    """`plan_grants`: a plan staff gave an account free, and how it ended (§19.7).

    **An account has an open row (`ended_at` null) exactly while `subscriptions.status` is
    `granted`.** `eulen.accounts.grants` opens one and ends one; `transition` below closes it
    as replaced when the plan moves off `granted` any other way. A row is closed once and
    never reopened or deleted. In the account's export, and erased with it.
    """

    __tablename__ = "plan_grants"
    __table_args__ = (
        ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_plan_grants_user_id_users"),
        # One open grant per account: a second concurrent grant is refused by the database.
        Index(
            "uq_plan_grants_user_id",
            "user_id",
            unique=True,
            postgresql_where=text("ended_at IS NULL"),
        ),
        # The expiry sweep's read (`grants.sweep`): the open grants that have a date.
        Index(
            "ix_plan_grants_expires_at",
            "expires_at",
            postgresql_where=text("ended_at IS NULL AND expires_at IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    tier: Mapped[Tier] = mapped_column(native_enum(Tier, "subscription_tier"), nullable=False)
    """The plan given: Plus, Pro or Max."""

    expires_at: Mapped[datetime | None] = mapped_column(default=None)
    """When the grant ends by itself, or null for one that lasts until it is revoked."""

    granted_by: Mapped[str] = mapped_column(Text(), nullable=False)
    """The staff member who gave it, as the signed request named them."""

    reason: Mapped[str] = mapped_column(Text(), nullable=False)
    """Why, in their words."""

    ended_at: Mapped[datetime | None] = mapped_column(default=None)

    end_cause: Mapped[str | None] = mapped_column(Text(), default=None)
    """One of `GrantEndCause`, or null while open. Text, so one a later release adds is readable
    after a rollback."""

    ended_by: Mapped[str | None] = mapped_column(Text(), default=None)
    """The staff member who revoked it or gave the grant that replaced it. Null where nobody on
    staff ended it: an expiry, a purchase, a key, the account's deletion."""

    end_reason: Mapped[str | None] = mapped_column(Text(), default=None)
    """That staff member's reason, or a fixed phrase saying what ended it."""


async def close_grant(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    cause: GrantEndCause,
    at: datetime,
    by: str | None,
    reason: str | None,
) -> bool:
    """End the account's open grant, if it has one. Whether it had.

    Only the record: the caller moves the plan in the same transaction (`grants`, `transition`).
    """
    closed = await session.execute(
        update(PlanGrant)
        .where(PlanGrant.user_id == user_id, PlanGrant.ended_at.is_(None))
        .values(ended_at=at, end_cause=cause.value, ended_by=by, end_reason=reason)
        .returning(PlanGrant.id)
    )
    return closed.first() is not None


def personal_plan_in_force(subscription: Subscription) -> bool:
    """Whether a plan the student pays for with their own card is what the account is on.

    A Stripe subscription on file *and* a paying status: a paused account's subscription id
    names a plan that has ended, and an institutional seat names none of the student's
    (§19.6). Three decisions read it and must agree — a second checkout is refused while it
    holds, so is a key unless the plan is a fallback Eulen started (`billing.router`,
    founder 2026-10-23), and a seat's expiry or renewal never touches an account it holds for
    (§32.101). A seat and a personal plan are two different payers, and this is the line
    between them.
    """
    return (
        subscription.stripe_subscription_id is not None and subscription.status in PAYING_STATUSES
    )


async def resolve(
    session: AsyncSession, user_id: uuid.UUID, *, for_update: bool = False
) -> Subscription:
    """The account's current plan, or a synthetic Idle one if it has never had a row.

    Returns a *transient* `Subscription` for an account with no row rather than `None`.
    An optional return here would push "what does no plan mean" to every caller, and the
    answer is the same everywhere and already decided: no plan is Idle (§19.2). The
    synthetic instance is deliberately never added to the session — a `GET /v1/me` must
    not create a billing row as a side effect of being read.

    `for_update` takes the row for the rest of the transaction, and every caller that
    *writes* plan state passes it. A webhook's read-then-write — compare the stored tier to
    decide the reason, then store the new one — is the shape a second delivery of the same
    account's event interleaves with, and two transitions under one lock are the only way
    the snapshot they append is a record of what happened rather than of an interleaving.
    """
    statement = select(Subscription).where(Subscription.user_id == user_id)
    if for_update:
        statement = statement.with_for_update()
    found = await session.execute(statement)
    existing = found.scalars().first()
    if existing is not None:
        return existing
    return Subscription(
        user_id=user_id,
        tier=DEFAULT_TIER,
        status=SubscriptionStatus.ACTIVE,
        ends_at_period_end=False,
    )


class Identity(StrEnum):
    """What a Stripe event's identifiers say about the account it was attributed to.

    The customer id, the subscription id, and whether the event creates a subscription are
    the three facts that decide whether an event may touch plan state at all (§19.2). The
    answer is recorded rather than re-derived at each handler, because the same decision —
    is this event about *this* account's subscription — has to be made identically by a
    renewal, a failed charge and a cancellation, and a handler that decided it for itself
    could disagree with its neighbours.
    """

    ADOPTED = "adopted"
    """Nothing was on file, so the event's identifiers are now the account's."""

    MATCHED = "matched"
    """The event names the subscription already on file, or contradicts nothing."""

    SUPERSEDED = "superseded"
    """The event creates a subscription where a different one was already recorded.

    A second checkout, which Stripe's own flow allows when a student pays twice — the new
    subscription is the live one, so the dead one's identifiers are replaced rather than
    merged. Recorded with a warning, because it is a support conversation waiting to
    happen, not a routine transition."""

    FOREIGN = "foreign"
    """The event names a different subscription than the one on file, and is not a creation.

    Ignored by every caller. A student's old subscription being cancelled after they have
    moved to a new one must not pause the plan they are on, and the same holds for an
    invoice or a deletion that belongs to somebody else's subscription."""


async def record_identity(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    customer_id: str | None,
    subscription_id: str | None,
    creation: bool,
) -> Identity:
    """Record a Stripe event's identifiers on the account, and say whether it may apply.

    **The matrix, and why each row is a decision:**

    - Nothing stored, and the event names a subscription: adopted. A first checkout has no
      row yet, and the identifiers have to land somewhere before a transition can name them.
    - Equal: matched.
    - Differs, and this is `customer.subscription.created`: superseded. Two live
      subscriptions for one account is a state a second checkout produces and that §4.2's
      one-plan-per-account model cannot represent; the newest one is what the student is
      paying for, so it wins, and the warning is what makes the duplicate visible.
    - Differs otherwise: foreign, and every caller ignores the event. This is the row that
      stops a cancellation of a dead subscription from pausing a live one.

    **An account with no row adopts without writing anything**, and that is not a gap: the
    transition this event causes is the call that creates the row, and it carries the same
    identifiers. Identity recording must never create plan state — a `GET /v1/me` and a
    webhook would then disagree about who created a plan the student never bought.

    Absent identifiers never contradict. An event that names no customer addresses the
    account by its metadata alone, which `_user_id` in `billing.service` has already
    checked; treating silence as a mismatch would refuse every event Stripe sends without
    the field.
    """
    subscription = await resolve(session, user_id, for_update=True)
    if inspect(subscription).transient:
        return Identity.ADOPTED

    stored_customer = subscription.stripe_customer_id
    stored_subscription = subscription.stripe_subscription_id
    differs = (
        customer_id is not None and stored_customer is not None and customer_id != stored_customer
    ) or (
        subscription_id is not None
        and stored_subscription is not None
        and subscription_id != stored_subscription
    )
    if differs and not creation:
        return Identity.FOREIGN

    if differs:
        subscription.stripe_customer_id = customer_id or stored_customer
        subscription.stripe_subscription_id = subscription_id
        # The period named the subscription that has just been replaced; leaving it would
        # show the student a term ending on a plan they are no longer on, and the new
        # subscription's own event is what sets the new one. Whether it was set to end is a
        # fact about the replaced subscription too.
        subscription.current_period_end = None
        subscription.ends_at_period_end = False
        subscription.subscription_event_at = None
        await session.flush()
        logger.warning(
            "A second subscription replaced the one on file",
            extra={"user_id": str(user_id)},
        )
        return Identity.SUPERSEDED

    adopted = False
    if customer_id is not None and stored_customer is None:
        subscription.stripe_customer_id = customer_id
        adopted = True
    if subscription_id is not None and stored_subscription is None:
        subscription.stripe_subscription_id = subscription_id
        adopted = True
    if adopted:
        await session.flush()
        return Identity.ADOPTED
    return Identity.MATCHED


async def stored_row(session: AsyncSession, user_id: uuid.UUID) -> tuple[Subscription, bool]:
    """The account's row, locked, inserting the default one if it has none — and whether this
    call inserted it.

    `resolve` returns a transient instance for an account that has never had a row, so this
    is the one question that decides whether to INSERT. Asked of the mapper rather than of the
    primary key, because the key's Python-side default is applied at flush and a `None` id
    would be indistinguishable from a bug.
    """
    subscription = await resolve(session, user_id, for_update=True)
    is_new = inspect(subscription).transient
    if is_new:
        try:
            # A SAVEPOINT, so the lost insert is the only thing the conflict takes with it.
            # The unique constraint is what decides; a re-read returns the committed row.
            async with session.begin_nested():
                session.add(subscription)
                await session.flush()
        except IntegrityError:
            subscription = await resolve(session, user_id, for_update=True)
            is_new = inspect(subscription).transient
            if is_new:  # pragma: no cover — the insert that refused ours is committed
                raise
    return subscription, is_new


async def record_pending(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    customer_id: str | None,
    subscription_id: str,
) -> None:
    """Note a subscription whose first payment has not completed, without moving the plan.

    The customer is recorded where none is on file, as a completed checkout's is: Stripe has
    created one for the student, and the billing portal is theirs to open. The plan — tier,
    status, the subscription in force, its period — is left exactly as it was, and no snapshot
    is written, because nothing transitioned.

    **An account with no row gets one**, on the default plan it already resolves to: the
    pending subscription has to be named somewhere for its first entitled event to find it,
    and a row reading Idle and active is the plan `resolve` reports for no row at all.
    """
    subscription, _ = await stored_row(session, user_id)
    if customer_id is not None and subscription.stripe_customer_id is None:
        subscription.stripe_customer_id = customer_id
    subscription.pending_stripe_subscription_id = subscription_id
    await session.flush()


async def transition(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    tier: Tier,
    status: SubscriptionStatus,
    reason: TransitionReason,
    at: datetime,
    billing_interval: BillingInterval | None = None,
    stripe_customer_id: str | None = None,
    stripe_subscription_id: str | None = None,
    institution_seat_id: uuid.UUID | None = None,
    current_period_end: datetime | None = None,
    ends_at_period_end: bool | None = None,
    clear_stripe_subscription: bool = False,
) -> Subscription:
    """Move an account to `(tier, status)`, recording the snapshot and the Track A event.

    One transaction, caller-owned. The snapshot row and the outbox event are written
    beside the state change because §19.5 makes the transition auditable and §23.3
    requires the event to be written in the transaction that caused it — an event that
    survived a rolled-back plan change would tell Track A about a plan the student is
    not on.

    **Idempotent on the resulting state.** A webhook delivered twice arrives here twice
    (§19.2 assumes at-least-once), and the second call must not write a second snapshot
    saying the plan changed from Plus to Plus. The comparison is on the pair, not on the
    tier alone, so a status-only move — which is exactly what §19.5's pause is — still
    records.

    **Identifiers are carried forward, never cleared by omission.** A `None` argument
    means "this call knows nothing about that field", not "unset it": a downgrade
    webhook that omitted the customer id would otherwise orphan the student's Stripe
    history on the way to Idle.

    **The row is locked for the transition, and the first one is inserted tolerantly.** Two
    deliveries of one account's first subscription event can reach here at the same moment;
    `subscriptions.user_id` refuses the second insert, and the loser re-reads the row the
    winner committed instead of failing the delivery. Two transitions that then run one
    after the other under the same lock append two snapshots that describe what actually
    happened, rather than one snapshot of an interleaving.

    **The period is the one the call names, sooner or later than the one on file.** A yearly
    plan changed to monthly ends sooner, and so does a plan bought while on a seat. Stripe
    delivers in no particular order, so a webhook asks whether its event is the newest
    before it comes here (`subscription_event_at`).

    **`clear_stripe_subscription` is the one exception to carrying identifiers forward**, and
    it is a caller's *assertion*, never a webhook's. A seat redemption moves an account onto
    a plan no Stripe subscription pays for, and `stripe_subscription_id`'s own contract says
    it is null on an institutional seat (§19.6). Leaving a lapsed subscription's id there
    would be a row that disagrees with its schema, and — worse than cosmetic — a later event
    about that dead subscription would still match the id and could move the seat's plan.
    The period goes with it: it named the term of a plan the account has left.

    **`ends_at_period_end` is carried forward like an identifier, and is false off a card
    plan.** A subscription event states it; anything else (an invoice, a pause, a seat) leaves
    it as it was — except that a plan no card is paying for has no period end to be set to,
    so it is cleared on every status outside `PAYING_STATUSES`.

    **A plan that leaves `granted` closes its grant** (§19.7). `grants` ends a grant itself,
    with its own cause, before it comes here; any other way off the status is a plan that took
    the grant's place — a purchase, an institution's key — and the open `plan_grants` row is
    closed as replaced in this transaction, so no path can leave one open behind a plan that is
    no longer granted.
    """
    subscription, is_new = await stored_row(session, user_id)

    previous_tier = subscription.tier
    previous_status = subscription.status
    unchanged = not is_new and previous_tier is tier and previous_status is status

    if previous_status is SubscriptionStatus.GRANTED and status is not SubscriptionStatus.GRANTED:
        await close_grant(
            session,
            user_id,
            cause=GrantEndCause.REPLACED,
            at=at,
            by=None,
            reason=f"Replaced by another plan ({reason.value}).",
        )

    subscription.tier = tier
    subscription.status = status
    if billing_interval is not None:
        subscription.billing_interval = billing_interval
    if stripe_customer_id is not None:
        subscription.stripe_customer_id = stripe_customer_id
    if stripe_subscription_id is not None:
        subscription.stripe_subscription_id = stripe_subscription_id
    if institution_seat_id is not None:
        subscription.institution_seat_id = institution_seat_id
    if current_period_end is not None:
        subscription.current_period_end = current_period_end
    if ends_at_period_end is not None:
        subscription.ends_at_period_end = ends_at_period_end
    if status not in PAYING_STATUSES:
        subscription.ends_at_period_end = False
    if clear_stripe_subscription:
        # Applied after the `None`-means-carry-forward assignments above, so the assertion
        # wins over a redelivered event that arrived carrying the old identifiers.
        subscription.stripe_subscription_id = None
        subscription.current_period_end = None
        subscription.subscription_event_at = None

    await session.flush()

    if unchanged:
        # A redelivered webhook. The identifiers above are still carried forward — a
        # retry may legitimately be the delivery that first names the subscription id —
        # but the account did not transition, so nothing is appended and nothing is
        # announced.
        return subscription

    session.add(
        EntitlementSnapshot(
            user_id=user_id,
            from_tier=previous_tier,
            to_tier=tier,
            from_status=previous_status,
            to_status=status,
            reason=reason,
            at=at,
        )
    )
    await session.flush()

    await Outbox(session).record(
        EventType.USER_PLAN_CHANGED,
        at,
        {
            "user_id": str(user_id),
            # The published `user.plan_changed` shape (§4 of the pinned
            # `docs/integration-eulen.md`): `previous_plan`/`new_plan`, not the snapshot
            # columns' `from_tier`/`to_tier`. The extra fields are Eulen's own and
            # additive; the contract names the two above.
            "previous_plan": previous_tier.value,
            "new_plan": tier.value,
            "from_status": previous_status.value,
            "to_status": status.value,
            "reason": reason.value,
        },
    )
    logger.info(
        "Plan changed",
        extra={
            "user_id": str(user_id),
            "from_tier": previous_tier.value,
            "to_tier": tier.value,
            "transition_reason": reason.value,
        },
    )
    return subscription


async def pause(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    reason: TransitionReason,
    at: datetime,
) -> Subscription:
    """§19.5's graceful pause: everything goes dormant, nothing is lost.

    The tier is **kept**, not reset to Idle. That is the whole mechanism behind "resume
    picks everything back up exactly where it was": the row still says which plan the
    student had, so re-activating is a status change rather than a reconstruction from
    an audit log. What a paused subscriber may actually do is resolved from the status
    at use time (§32.58), never by rewriting their data.
    """
    current = await resolve(session, user_id, for_update=True)
    return await transition(
        session,
        user_id,
        tier=current.tier,
        status=SubscriptionStatus.PAUSED,
        reason=reason,
        at=at,
    )


@dataclass(frozen=True, slots=True)
class PlanOffer:
    """One purchasable plan, priced (§19.3)."""

    tier: Tier
    interval: BillingInterval
    amount_usd: Decimal
    currency: str
    daily_equivalent_usd: Decimal
    """The sticker price restated per day — **an honest unit conversion, not a discount
    framing** (`EULEN_UX_BLUEPRINT.md` §10.1). Computed from the amount Stripe reports,
    so it cannot drift from the price it describes."""

    monthly_equivalent_usd: Decimal
    """The sticker price restated per month — a yearly price over twelve months, a monthly
    price as itself. Like `daily_equivalent_usd`, a unit conversion, never a discount, and
    computed from the amount Stripe reports."""


PLANS_REUSE: Final = timedelta(seconds=60)
"""How long one process reuses a `PlanSource`'s answer before asking again (§19.3, §6.4).

What keeps the public pricing route (`GET /v1/plans`, which reads no credential) from turning
anonymous traffic into processor calls: however many requests arrive, the processor is asked at
most once per process per interval — including when it failed, so an outage is not retried by
every visitor. Short beside the price cache (`billing_price_cache_seconds`, an hour by default),
so it adds at most a minute to how long a price change takes to show. The route's
`Cache-Control` lets a browser reuse the response for exactly this long."""


class PlanSource(Protocol):
    """Where priced plans come from, without `accounts` importing `billing`.

    Declared here rather than beside the capabilities route that consumes it, because
    the authorization runtime carries it and that route imports the runtime — a protocol
    declared next to its consumer would close `dependencies` and `capabilities` into a
    cycle. It sits with `Tier` and `BillingInterval`, which are the only two types it
    speaks in.

    `billing` implements it. `accounts` never imports `billing`, which is what keeps the
    dependency between the two one-way (§19.2's processor boundary is a package boundary
    as well as a conceptual one).
    """

    async def offers(self) -> tuple[PlanOffer, ...]:
        """Every plan this deployment can actually sell, priced — one answer per process per
        `PLANS_REUSE`, whoever asks.

        An empty tuple is a legitimate answer, and the honest one when Stripe is
        unconfigured or unreachable (§32.44): a pricing surface with no prices is a
        capability that is absent, and inventing an amount to fill it would be worse
        than showing nothing.
        """
        ...
