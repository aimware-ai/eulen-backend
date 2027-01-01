"""§19.6's seat end, carried out: the notice before it, the end itself, and the student's own
card where they agreed to it (§19.5, §32.100, §32.101).

**Every seat stops at its own `paid_through`** (the founder's decision of 2026-10-22), and
this module is what makes that true. One scheduled sweep (`billing.jobs`) does three things
in order, each idempotent, paged by key and bounded by `SWEEP_BUDGET`:

1. **Tells the holder, seven days ahead** (CLAUDE.md §6's "no unexplained cliffs"). A
   `billing` notification, in the variant that is true for them: their card will carry the
   plan on at a stated price, or the plan will pause. Raised once per term.
2. **Ends the seat** for every account still on one whose date has passed. Where the student
   consented, has a card, and the price is still the one they agreed to, the fallback
   charges that card for the seat's tier, monthly; otherwise — and whenever the charge is
   declined or needs an authentication the student is not there to give — §19.5's pause,
   `SEAT_LAPSED`, with nothing lost.
3. **Ends a fallback that has become redundant**, at its period end: its seat was renewed
   past it, the student is covered by another plan or seat, or they withdrew their consent.
   The student keeps the month they paid for; nothing is refunded (founder, 2026-10-22).

**The charge is written before it is made.** A `seat_fallback_charges` row in `pending`, and
committed, before Stripe is asked. Every attempt goes under the row's idempotency key, so a
process that dies mid-call or a response lost on the way back costs a retry Stripe answers
with the first attempt's outcome. A key Stripe has itself answered with an error — a 5xx,
which it saves and replays — can never succeed, so it is retired, and the next attempt first
searches Stripe for a subscription naming the row and starts one under a new key only if
there is none. Attempts stop at `RETRY_WINDOW` after the seat's own end.

**A fallback never replaces other cover.** Neither author of its outcome — the sweep, from
Stripe's answer, and the webhook for the subscription it created — moves a plan the student
pays for, or a seat still paid for, onto it (`institutions.covered_otherwise`); a fallback
that finds one is ended at its period end instead. And only an account whose plan *is* a seat
is ever ended or notified here.

**Off by default** (`institutional_card_fallback_enabled`, §32.101). With the switch off the
consent route refuses, every notice uses the pause wording, and every seat that ends pauses —
the lifecycle runs, and no money moves on Eulen's initiative.
"""

from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, tzinfo
from enum import StrEnum
from typing import Final
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import and_, exists, literal, not_, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.copy import price_text
from eulen.accounts.institutions import (
    InstitutionSeat,
    SeatTerm,
    covered_otherwise,
    lock_ended,
    mark_notice_raised,
    pause_ended,
    seats_ended,
    seats_ending,
)
from eulen.accounts.models import Language, User
from eulen.accounts.subscriptions import (
    PAYING_STATUSES,
    BillingInterval,
    Subscription,
    SubscriptionStatus,
    Tier,
    TransitionReason,
    personal_plan_in_force,
    resolve,
    transition,
)
from eulen.billing.gateway import (
    FallbackAttempt,
    FallbackOutcome,
    PaymentGateway,
    Price,
    ProcessorUnavailableError,
    SavedCards,
    UnsellablePriceError,
)
from eulen.billing.models import SeatFallbackCharge, SeatFallbackConsent, SeatFallbackState
from eulen.billing.service import (
    METADATA_PURPOSE,
    METADATA_SEAT_FALLBACK,
    METADATA_USER_ID,
    PURPOSE_SEAT_FALLBACK,
)
from eulen.data.engine import Database
from eulen.services.models import Notification, NotificationCategory
from eulen.services.notifications import Notifier

logger = logging.getLogger(__name__)

NOTICE_LEAD: Final = timedelta(days=7)
"""How far ahead of a seat's end its holder is told (founder, 2026-10-22)."""

RETRY_WINDOW: Final = timedelta(hours=23)
"""How long after a seat's end its fallback is retried before the seat pauses.

Measured from the seat's own `paid_through`, so the whole of a consenting student's wait is
bounded rather than restarted by each attempt (founder, 2026-10-22: a Stripe outage is
retried for up to a day, then the pause applies). Inside the 24 hours Stripe keeps a key,
so a retry under the first key can only return the first attempt's outcome."""

SWEEP_BATCH: Final = 100
"""Seats one page holds. The passes read page after page by key until they run out, so a
page of seats the sweep could not finish never hides the seats behind it."""

SWEEP_BUDGET: Final = timedelta(minutes=10)
"""How long one sweep keeps working before it leaves the rest to the next.

Inside both the job's ceiling and the sweep's own 15-minute interval
(`eulen.worker.JOB_TIMEOUT_SECONDS`, `billing.jobs.SEAT_SWEEP_INTERVAL`), so a sweep slowed by
Stripe is never cancelled mid-charge and never overlaps the one after it."""


def display_price(price: Price, language: Language) -> str:
    """A monthly price as the consent wording shows it, in `language` (`price_text`)."""
    return price_text(price.amount_usd, price.currency, language)


def minor_units(price: Price) -> int:
    """The price in its currency's minor units, as a consent row records it."""
    return int(price.amount_usd * 100)


async def monthly_price(gateway: PaymentGateway, tier: Tier) -> Price | None:
    """The monthly price the fallback would charge for `tier`, or `None` where this
    deployment sells none, Stripe cannot say what it is, or Stripe bills it as something
    other than the configured plan (`sellable_price`) — so a student is never asked to agree
    to a charge the fallback would refuse to make."""
    reference = gateway.price_ref_for(tier, BillingInterval.MONTH)
    if reference is None:
        return None
    try:
        return await gateway.sellable_price(reference)
    except UnsellablePriceError:
        return None


async def live_consent(session: AsyncSession, user_id: uuid.UUID) -> SeatFallbackConsent | None:
    """The account's consent that has not been withdrawn, or `None`."""
    found = await session.execute(
        select(SeatFallbackConsent)
        .where(SeatFallbackConsent.user_id == user_id)
        .where(SeatFallbackConsent.withdrawn_at.is_(None))
    )
    return found.scalars().first()


def covers(consent: SeatFallbackConsent, tier: Tier, price: Price) -> bool:
    """Whether a consent is to *this* charge: the tier it names, at the price it named.

    A different price — or the seat's tier changed — is a charge the student never agreed
    to, and needs a fresh consent rather than an assumption (§32.101).
    """
    return (
        consent.tier is tier
        and consent.amount_minor == minor_units(price)
        and consent.currency == price.currency.casefold()
    )


async def give_consent(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    version: str,
    language: Language,
    tier: Tier,
    price: Price,
    at: datetime,
) -> SeatFallbackConsent:
    """Record a student's agreement to the fallback. Does not commit.

    Any live consent is withdrawn in the same transaction and a new row written, so the
    history keeps every agreement as it was given, and the partial unique index keeps at most
    one live.
    """
    await withdraw_consent(session, user_id, at=at)
    consent = SeatFallbackConsent(
        user_id=user_id,
        wording_version=version,
        language=language,
        tier=tier,
        amount_minor=minor_units(price),
        currency=price.currency.casefold(),
        given_at=at,
    )
    session.add(consent)
    await session.flush()
    logger.info("Seat fallback consent given", extra={"user_id": str(user_id)})
    return consent


async def withdraw_consent(session: AsyncSession, user_id: uuid.UUID, *, at: datetime) -> bool:
    """Withdraw the live consent, if there is one. Whether one was withdrawn."""
    consent = await live_consent(session, user_id)
    if consent is None:
        return False
    consent.withdrawn_at = at
    await session.flush()
    logger.info("Seat fallback consent withdrawn", extra={"user_id": str(user_id)})
    return True


async def fallback_in_force(
    session: AsyncSession, subscription: Subscription
) -> SeatFallbackCharge | None:
    """The fallback charge whose subscription is the account's plan in force, or `None`.

    What tells a fallback Eulen started from a plan the student bought: redeeming a new key
    puts a fallback's student onto the seat, where a plan of their own would keep the seat
    waiting behind it, and withdrawing consent ends a fallback in force (founder,
    2026-10-22).
    """
    if not personal_plan_in_force(subscription):
        return None
    found = await session.execute(
        select(SeatFallbackCharge)
        .where(SeatFallbackCharge.stripe_subscription_id == subscription.stripe_subscription_id)
        .where(SeatFallbackCharge.state == SeatFallbackState.CHARGED)
    )
    return found.scalars().first()


async def end_fallback(
    database: Database, gateway: PaymentGateway, charge_id: uuid.UUID, *, now: datetime
) -> bool:
    """Tell Stripe to end one fallback at its period end, and record that it was told.

    Stripe is called outside any transaction, under a key of the charge's own, so a retry of
    this — the sweep's next pass, or a student's second withdrawal — is the same request.
    Whether this call recorded the end; `False` where Stripe refused or could not be reached,
    and the sweep asks again.
    """
    async with database.session() as session:
        charge = await session.get(SeatFallbackCharge, charge_id)
        if charge is None or charge.cancel_requested_at is not None:
            return False
        subscription_id = charge.stripe_subscription_id
        key = f"{charge.idempotency_key}:end"
    if subscription_id is None:
        return False
    if not await gateway.end_at_period_end(subscription_id, idempotency_key=key):
        return False
    async with database.session() as session:
        charge = await session.get(
            SeatFallbackCharge, charge_id, with_for_update=True, populate_existing=True
        )
        if charge is None or charge.cancel_requested_at is not None:
            return False
        charge.cancel_requested_at = now
    logger.info("A seat fallback was set to end at its period end")
    return True


@dataclass(frozen=True, slots=True)
class FallbackPlan:
    """Everything one fallback charge needs, decided before any row is locked."""

    cards: SavedCards
    customer_id: str
    payment_method_id: str
    price: Price


class SeatTransientError(RuntimeError):
    """Whether the fallback applies could not be decided now; the seat is looked at again on
    the next sweep, until `RETRY_WINDOW` has passed."""


class _Ended(StrEnum):
    """What ending one seat came to, for the sweep's report."""

    PAUSED = "paused"
    CHARGED = "charged"
    REFUSED = "refused"
    """The fallback charge was refused, and the seat paused."""

    RETRYING = "retrying"
    LEFT = "left"
    """The account was no longer on the seat by the time it was locked, or the term's charge
    had already been settled — there was nothing left to end."""


@dataclass(frozen=True, slots=True)
class SweepReport:
    """What one sweep did."""

    notified: int = 0
    paused: int = 0
    charged: int = 0
    refused: int = 0
    retrying: int = 0
    fallbacks_ended: int = 0

    def __str__(self) -> str:
        return (
            f"notified={self.notified} paused={self.paused} charged={self.charged} "
            f"refused={self.refused} retrying={self.retrying} "
            f"fallbacks_ended={self.fallbacks_ended}"
        )


def _key(charge: SeatFallbackCharge) -> str:
    """The idempotency key the next attempt at this charge goes under."""
    if charge.key_generation == 0:
        return charge.idempotency_key
    return f"{charge.idempotency_key}:{charge.key_generation}"


class SeatLifecycle:
    """The seat sweep's collaborators, assembled once per worker (`eulen.worker`)."""

    def __init__(
        self,
        *,
        database: Database,
        gateway: PaymentGateway,
        notifier: Notifier,
        fallback_enabled: bool,
    ) -> None:
        self._database = database
        self._gateway = gateway
        self._notifier = notifier
        self._fallback_enabled = fallback_enabled

    async def sweep(self, now: datetime) -> SweepReport:
        """Notices, then ends, then redundant fallbacks — inside one `SWEEP_BUDGET`."""
        deadline = time.monotonic() + SWEEP_BUDGET.total_seconds()
        notified = await self._notices(now, deadline)
        paused, charged, refused, retrying = await self._ends(now, deadline)
        ended = await self._redundant(now, deadline)
        return SweepReport(
            notified=notified,
            paused=paused,
            charged=charged,
            refused=refused,
            retrying=retrying,
            fallbacks_ended=ended,
        )

    # ------------------------------------------------------------- deciding the charge ---

    async def _plan(self, user_id: uuid.UUID, tier: Tier) -> FallbackPlan | None:
        """The fallback charge this account would get, or `None` where it gets the pause.

        `None` for each honest reason: the switch is off, the processor in use cannot save a
        card (`PaymentGateway.saved_cards`), the account was deleted or shut out by an
        operator (it is charged nothing more, whatever consent it left behind), there is no live
        consent, it names another tier or price, this deployment sells no monthly price for the
        tier, Stripe bills that price as something other than the configured plan
        (`sellable_price`), or there is no card on file. Raises `SeatTransientError` where Stripe
        could not be read — "Stripe is down" is not "this student has no card". A price Stripe
        bills wrongly is not transient: asking again returns the same price, so the student is
        told the plan pauses rather than left without a notice while the sweep waits on a person.
        """
        cards = self._gateway.saved_cards
        if not self._fallback_enabled or cards is None or not self._gateway.can_checkout:
            return None
        async with self._database.session() as session:
            user = await session.get(User, user_id)
            if user is None or user.deleted_at is not None or user.is_shut_out:
                return None
            consent = await live_consent(session, user_id)
            customer_id = (await resolve(session, user_id)).stripe_customer_id
        if consent is None or customer_id is None:
            return None
        reference = self._gateway.price_ref_for(tier, BillingInterval.MONTH)
        if reference is None:
            return None
        try:
            price = await self._gateway.sellable_price(reference)
        except UnsellablePriceError:
            return None
        if price is None:
            raise SeatTransientError("the monthly price could not be read")
        if not covers(consent, tier, price):
            return None
        try:
            method = await cards.default_payment_method(customer_id)
        except ProcessorUnavailableError as error:
            raise SeatTransientError("the saved card could not be read") from error
        if method is None:
            return None
        return FallbackPlan(
            cards=cards, customer_id=customer_id, payment_method_id=method, price=price
        )

    # ------------------------------------------------------------------------ notices ---

    async def _notices(self, now: datetime, deadline: float) -> int:
        raised = 0
        after: tuple[datetime, uuid.UUID] | None = None
        while time.monotonic() < deadline:
            async with self._database.session() as session:
                terms = await seats_ending(
                    session, now=now, until=now + NOTICE_LEAD, limit=SWEEP_BATCH, after=after
                )
            for term in terms:
                if time.monotonic() >= deadline:
                    return raised
                try:
                    plan = await self._plan(term.user_id, term.tier)
                except SeatTransientError:
                    # Which of the two notices is true cannot be said yet; the next sweep asks
                    # again rather than telling a student something that may be wrong.
                    continue
                raised += await self._notify(term, plan, now)
            if len(terms) < SWEEP_BATCH:
                break
            after = (terms[-1].paid_through, terms[-1].seat_id)
        return raised

    async def _notify(self, term: SeatTerm, plan: FallbackPlan | None, now: datetime) -> bool:
        """Raise one seven-day notice and record that it was raised, in one transaction. `False`
        for an account an operator has shut out: it is sent nothing (§5.8), so nothing is recorded,
        and if it is opened again before the seat ends the next sweep tells it."""
        row: Notification | None
        async with self._database.session() as session:
            user = await session.get(User, term.user_id)
            if user is not None and user.is_shut_out:
                return False
            payload: dict[str, object] = {
                "seat_ends_on": _local_date(term.paid_through, user).isoformat(),
                "institution": term.institution_name,
                "charge": plan is not None,
            }
            if plan is not None:
                # The facts, not a sentence: the notice is written in the reader's language
                # when it is delivered (`services.copy`), and an in-app client formats them
                # in its own.
                payload["amount"] = str(plan.price.amount_usd)
                payload["currency"] = plan.price.currency
            row = await self._notifier.record_for(
                session, term.user_id, category=NotificationCategory.BILLING, payload=payload
            )
            # Marked whether or not a row was written: a student who switched billing
            # notifications off chose not to hear this, and is not asked again each sweep.
            await mark_notice_raised(session, term)
            if row is not None:
                session.expunge(row)
        if row is not None:
            await self._notifier.deliver(row, at=now)
        return True

    # --------------------------------------------------------------------------- ends ---

    async def _ends(self, now: datetime, deadline: float) -> tuple[int, int, int, int]:
        tally = dict.fromkeys(_Ended, 0)
        after: tuple[datetime, uuid.UUID] | None = None
        while time.monotonic() < deadline:
            async with self._database.session() as session:
                terms = await seats_ended(session, now=now, limit=SWEEP_BATCH, after=after)
            for term in terms:
                if time.monotonic() >= deadline:
                    break
                try:
                    tally[await self._end(term, now)] += 1
                except Exception:
                    # One seat must not stop the rest; its state is unchanged, and the next
                    # sweep finds it again.
                    logger.exception("Ending a seat failed", extra={"seat_id": str(term.seat_id)})
            if len(terms) < SWEEP_BATCH:
                break
            after = (terms[-1].paid_through, terms[-1].seat_id)
        refused = tally[_Ended.REFUSED]
        return (
            tally[_Ended.PAUSED] + refused,
            tally[_Ended.CHARGED],
            refused,
            tally[_Ended.RETRYING],
        )

    async def _end(self, term: SeatTerm, now: datetime) -> _Ended:
        """End one seat: the consented fallback where it applies, §19.5's pause otherwise.

        **One deadline for every retry**: `term.paid_through + RETRY_WINDOW`. Until it, a
        Stripe that cannot be read or does not answer leaves the student on the seat and is
        asked again next sweep; at it, the seat pauses. Measured from the seat's end rather
        than from the first attempt, so the whole of a student's wait is bounded.

        **No charge without its notice.** A holder never told that this term ends, because an
        operator had shut the account out or Stripe could not be read all week, gets the pause.
        """
        if not term.noticed:
            return await self._pause(term, now)
        deadline = term.paid_through + RETRY_WINDOW
        try:
            plan = await self._plan(term.user_id, term.tier)
        except SeatTransientError:
            if now < deadline:
                return _Ended.RETRYING
            plan = None
        if plan is None:
            return await self._pause(term, now)

        charge = await self._write_ahead(term, now)
        if charge is None:
            return _Ended.LEFT
        if now >= deadline:
            return await self._pause(term, now)

        attempt: FallbackAttempt | None = None
        repriced = charge.price_id != plan.price.price_id
        if charge.key_generation > 0 or repriced:
            # The previous key was answered with Stripe's own error, which can hide a success:
            # ask Stripe for what that attempt made before making anything under a new key.
            # So too where the configuration has replaced the price id the term's charge was
            # written against: an earlier attempt under it may have gone through.
            try:
                attempt = await plan.cards.find_fallback_subscription(
                    customer_id=plan.customer_id,
                    metadata_key=METADATA_SEAT_FALLBACK,
                    metadata_value=str(charge.id),
                )
            except ProcessorUnavailableError:
                return _Ended.RETRYING
        if attempt is None:
            if repriced:
                # Nothing was made under the old price id, and the row and its key belong to
                # it: charging it now could take an amount the student's consent does not name,
                # and only the price just verified may be charged. The pause, with nothing lost.
                logger.warning(
                    "A seat fallback's price changed between attempts; the seat pauses",
                    extra={"charge_id": str(charge.id), "seat_id": str(term.seat_id)},
                )
                return await self._pause(term, now)
            attempt = await plan.cards.start_fallback_subscription(
                customer_id=plan.customer_id,
                price_id=charge.price_id,
                payment_method_id=plan.payment_method_id,
                metadata={
                    METADATA_USER_ID: str(term.user_id),
                    METADATA_PURPOSE: PURPOSE_SEAT_FALLBACK,
                    METADATA_SEAT_FALLBACK: str(charge.id),
                },
                idempotency_key=_key(charge),
            )
        return await self._settle(term, plan, charge.id, attempt, now)

    async def _settle(
        self,
        term: SeatTerm,
        plan: FallbackPlan,
        charge_id: uuid.UUID,
        attempt: FallbackAttempt,
        now: datetime,
    ) -> _Ended:
        """Record Stripe's answer to one attempt, and move the plan if it is the student's to
        carry on — seat, then plan, then charge: the order every writer of these rows takes."""
        async with self._database.session() as session:
            await session.get(
                InstitutionSeat, term.seat_id, with_for_update=True, populate_existing=True
            )
            subscription = await resolve(session, term.user_id, for_update=True)
            stored = await session.get(
                SeatFallbackCharge, charge_id, with_for_update=True, populate_existing=True
            )
            if stored is None:  # pragma: no cover — committed by `_write_ahead`
                return _Ended.LEFT
            if stored.state is not SeatFallbackState.PENDING:
                # The webhook for the subscription this attempt created settled it first.
                return _Ended.LEFT

            if attempt.outcome is FallbackOutcome.UNAVAILABLE:
                stored.failure = attempt.failure
                if attempt.key_spent:
                    stored.key_generation += 1
                return _Ended.RETRYING

            stored.settled_at = now
            stored.stripe_subscription_id = attempt.subscription_id
            if attempt.outcome is FallbackOutcome.REFUSED:
                stored.state = SeatFallbackState.REFUSED
                stored.failure = attempt.failure
                ended = await lock_ended(session, term, now=now)
                if ended is not None:
                    await pause_ended(session, ended)
                return _Ended.REFUSED

            stored.state = SeatFallbackState.CHARGED
            if await covered_otherwise(
                session, subscription, besides=attempt.subscription_id, now=now
            ):
                # While the charge was in flight the student bought a plan of their own,
                # redeemed another key, or had their seat renewed. That cover stays in force;
                # the fallback is ended at its period end by `_redundant`, in this same sweep.
                logger.warning(
                    "A seat fallback was charged for an account already covered",
                    extra={"user_id": str(term.user_id)},
                )
                return _Ended.CHARGED
            await transition(
                session,
                term.user_id,
                tier=term.tier,
                status=SubscriptionStatus.ACTIVE,
                reason=TransitionReason.SEAT_FALLBACK,
                at=now,
                billing_interval=BillingInterval.MONTH,
                stripe_customer_id=plan.customer_id,
                stripe_subscription_id=attempt.subscription_id,
                current_period_end=attempt.period_end,
            )
        logger.info("Seat fallback charged", extra={"user_id": str(term.user_id)})
        return _Ended.CHARGED

    async def _pause(self, term: SeatTerm, now: datetime) -> _Ended:
        """§19.5's pause for a seat that ended, abandoning an unanswered charge for its term.

        The pending row is closed here so it cannot be retried for a seat that has already
        paused; if Stripe did create the subscription regardless, its webhook adopts it and
        the student is on the plan they were charged for (`billing.service`).
        """
        async with self._database.session() as session:
            ended = await lock_ended(session, term, now=now)
            if ended is None:
                return _Ended.LEFT
            pending = await self._charge_for(session, term)
            if pending is not None and pending.state is SeatFallbackState.PENDING:
                pending.state = SeatFallbackState.ABANDONED
                pending.settled_at = now
            await pause_ended(session, ended)
        return _Ended.PAUSED

    async def _write_ahead(self, term: SeatTerm, now: datetime) -> SeatFallbackCharge | None:
        """The pending charge row for this seat's term, committed before Stripe is asked.

        An existing pending row is the earlier attempt at the same term and is returned as it
        is, so its key goes with the retry. `None` where the account has left the seat, or the
        term's charge has already settled — the outcome that settled it has already moved the
        account.
        """
        reference = self._gateway.price_ref_for(term.tier, BillingInterval.MONTH)
        if reference is None:  # pragma: no cover — `_plan` required it
            return None
        async with self._database.session() as session:
            if await lock_ended(session, term, now=now) is None:
                return None
            charge = await self._charge_for(session, term)
            if charge is None:
                charge_id = uuid.uuid4()
                charge = SeatFallbackCharge(
                    id=charge_id,
                    seat_id=term.seat_id,
                    paid_through=term.paid_through,
                    state=SeatFallbackState.PENDING,
                    idempotency_key=f"eulen-seat-fallback:{charge_id}",
                    key_generation=0,
                    price_id=reference.price_id,
                    started_at=now,
                )
                session.add(charge)
                await session.flush()
            elif charge.state is not SeatFallbackState.PENDING:
                return None
            session.expunge(charge)
        return charge

    @staticmethod
    async def _charge_for(session: AsyncSession, term: SeatTerm) -> SeatFallbackCharge | None:
        """The charge row for this seat's term, locked, or `None`."""
        found = await session.execute(
            select(SeatFallbackCharge)
            .where(SeatFallbackCharge.seat_id == term.seat_id)
            .where(SeatFallbackCharge.paid_through == term.paid_through)
            .with_for_update()
        )
        return found.scalars().first()

    # ------------------------------------------------------------- redundant fallbacks ---

    async def _redundant(self, now: datetime, deadline: float) -> int:
        """End, at their period end, the fallbacks that no longer carry a plan on (§32.101).

        A charged fallback not yet told to end is redundant once any of three holds:

        - **its seat was renewed past it** — and, while the fallback is the account's plan,
          past that plan's own period end too, so a short renewal that would itself run out
          before the fallback's month is not swapped for a pause nobody was told about;
        - **something else covers the student** — a plan of their own, a seat, or a plan
          staff gave free (§19.7);
        - **they withdrew their consent** while the fallback was their plan.
        """
        on_this = and_(
            Subscription.stripe_subscription_id == SeatFallbackCharge.stripe_subscription_id,
            Subscription.status.in_(PAYING_STATUSES),
        )
        not_on_this = or_(
            Subscription.stripe_subscription_id.is_distinct_from(
                SeatFallbackCharge.stripe_subscription_id
            ),
            Subscription.status.not_in(PAYING_STATUSES),
        )
        renewed_past_it = and_(
            InstitutionSeat.paid_through > now,
            InstitutionSeat.paid_through > SeatFallbackCharge.paid_through,
            or_(
                not_on_this,
                Subscription.current_period_end.is_(None),
                InstitutionSeat.paid_through >= Subscription.current_period_end,
            ),
        )
        covered_elsewhere = and_(
            not_on_this,
            or_(
                Subscription.status == SubscriptionStatus.INSTITUTIONAL,
                Subscription.status == SubscriptionStatus.GRANTED,
                Subscription.status.in_(PAYING_STATUSES),
            ),
        )
        withdrawn = and_(
            on_this,
            not_(
                exists().where(
                    SeatFallbackConsent.user_id == Subscription.user_id,
                    SeatFallbackConsent.withdrawn_at.is_(None),
                )
            ),
        )
        ended = 0
        after: tuple[datetime, uuid.UUID] | None = None
        while time.monotonic() < deadline:
            statement = (
                select(SeatFallbackCharge.started_at, SeatFallbackCharge.id)
                .join(InstitutionSeat, InstitutionSeat.id == SeatFallbackCharge.seat_id)
                .join(Subscription, Subscription.user_id == InstitutionSeat.redeemed_by_user_id)
                .where(SeatFallbackCharge.state == SeatFallbackState.CHARGED)
                .where(SeatFallbackCharge.cancel_requested_at.is_(None))
                .where(SeatFallbackCharge.stripe_subscription_id.is_not(None))
                .where(or_(renewed_past_it, covered_elsewhere, withdrawn))
                .order_by(SeatFallbackCharge.started_at, SeatFallbackCharge.id)
                .limit(SWEEP_BATCH)
            )
            if after is not None:
                statement = statement.where(
                    tuple_(SeatFallbackCharge.started_at, SeatFallbackCharge.id)
                    > tuple_(literal(after[0]), literal(after[1]))
                )
            async with self._database.session() as session:
                rows = list((await session.execute(statement)).tuples())
            for _, charge_id in rows:
                if time.monotonic() >= deadline:
                    return ended
                if await end_fallback(self._database, self._gateway, charge_id, now=now):
                    ended += 1
            if len(rows) < SWEEP_BATCH:
                break
            after = rows[-1]
        return ended


def _local_date(instant: datetime, user: User | None) -> date:
    """The seat's end as a date in the student's own timezone, or UTC where they set none —
    the date a student reads must be the day it ends where they are (§14.2)."""
    zone: tzinfo = UTC
    timezone = user.timezone if user is not None else None
    if timezone:
        try:
            zone = ZoneInfo(timezone)
        except (ZoneInfoNotFoundError, ValueError):
            zone = UTC
    return instant.astimezone(zone).date()


__all__ = [
    "NOTICE_LEAD",
    "RETRY_WINDOW",
    "SWEEP_BATCH",
    "SWEEP_BUDGET",
    "FallbackPlan",
    "SeatLifecycle",
    "SweepReport",
    "covers",
    "display_price",
    "end_fallback",
    "fallback_in_force",
    "give_consent",
    "live_consent",
    "minor_units",
    "monthly_price",
    "withdraw_consent",
]
