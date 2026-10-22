"""§19.6's seat end, carried out: the notice before it, the end itself, and the student's own
card where they agreed to it (§19.5, §32.100, §32.101).

**Every seat stops at its own `paid_through`** (the founder's decision of 2026-10-22), and
this module is what makes that true. One scheduled sweep (`billing.jobs`) does three things
in order, each bounded and each idempotent:

1. **Tells the holder, seven days ahead** (CLAUDE.md §6's "no unexplained cliffs"). A
   `billing` notification, in the variant that is true for them: their card will carry the
   plan on at a stated price, or the plan will pause. Raised once per term.
2. **Ends the seat** for every account still on one whose date has passed. Where the student
   consented, has a card, and the price is still the one they agreed to, the fallback
   charges that card for the seat's tier, monthly; otherwise — and whenever the charge is
   declined or needs an authentication the student is not there to give — §19.5's pause,
   `SEAT_LAPSED`, with nothing lost.
3. **Ends a fallback a late renewal made redundant**, at its period end: the student keeps
   the month they paid for, then the seat takes over again (`EventProcessor`'s deletion
   handler puts them back on it). Nothing is refunded.

**The charge is written before it is made.** A `seat_fallback_charges` row in `pending`, and
committed, before Stripe is asked; its idempotency key goes with every attempt, so a process
that dies mid-call, or a response lost on the way back, costs a retry that Stripe answers
with the first attempt's outcome. Stripe keeps a key for at least 24 hours, and attempts stop
at `RETRY_WINDOW`, inside it — so there is no retry a key does not protect.

**A seat and a personal plan stay apart.** Only an account whose plan *is* the seat is ever
ended or notified here; one on a card of its own is untouched, whatever its seat does.

**Off by default** (`institutional_card_fallback_enabled`, §32.101). With the switch off the
consent route refuses, every notice uses the pause wording, and every seat that ends pauses —
the lifecycle runs, and no money moves on Eulen's initiative.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, tzinfo
from enum import StrEnum
from typing import Final
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.institutions import (
    InstitutionSeat,
    SeatTerm,
    lock_ended,
    mark_notice_raised,
    pause_ended,
    seats_ended,
    seats_ending,
)
from eulen.accounts.models import Language, User
from eulen.accounts.subscriptions import (
    BillingInterval,
    SubscriptionStatus,
    Tier,
    TransitionReason,
    personal_plan_in_force,
    resolve,
    transition,
)
from eulen.billing.models import SeatFallbackCharge, SeatFallbackConsent, SeatFallbackState
from eulen.billing.service import (
    METADATA_PURPOSE,
    METADATA_SEAT_FALLBACK,
    METADATA_USER_ID,
    PURPOSE_SEAT_FALLBACK,
)
from eulen.billing.stripe_gateway import (
    FallbackOutcome,
    Price,
    StripeGateway,
    StripeUnavailableError,
)
from eulen.data.engine import Database
from eulen.retention.models import Notification, NotificationCategory
from eulen.retention.notifications import Notifier

logger = logging.getLogger(__name__)

NOTICE_LEAD: Final = timedelta(days=7)
"""How far ahead of a seat's end its holder is told (founder, 2026-10-22)."""

RETRY_WINDOW: Final = timedelta(hours=23)
"""How long after a seat's end an unanswered fallback is retried before the seat pauses.

Inside the 24 hours Stripe keeps an idempotency key for, so every retry reuses a key Stripe
still remembers and can only return the first attempt's outcome (founder, 2026-10-22: a
Stripe outage is retried for up to a day under one key, then the pause applies)."""

SWEEP_BATCH: Final = 100
"""Seats each of the sweep's three passes takes per run — a bound, so a backlog after an
outage drains over successive runs instead of holding one worker."""


def display_price(price: Price) -> str:
    """A monthly price as the consent wording and the notice show it: `$10.00`.

    Dollars by symbol, any other currency by code — the wording substitutes it in both
    languages, and a symbol for a currency Eulen does not sell in would be a guess.
    """
    if price.currency == "USD":
        return f"${price.amount_usd}"
    return f"{price.amount_usd} {price.currency}"


def minor_units(price: Price) -> int:
    """The price in its currency's minor units, as a consent row records it."""
    return int(price.amount_usd * 100)


async def monthly_price(gateway: StripeGateway, tier: Tier) -> Price | None:
    """The monthly price the fallback would charge for `tier`, or `None` where this
    deployment sells none or Stripe cannot say what it is."""
    reference = gateway.price_ref_for(tier, BillingInterval.MONTH)
    if reference is None:
        return None
    return await gateway.price(reference)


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


@dataclass(frozen=True, slots=True)
class FallbackPlan:
    """Everything one fallback charge needs, decided before any row is locked."""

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


class SeatLifecycle:
    """The seat sweep's collaborators, assembled once per worker (`eulen.worker`)."""

    def __init__(
        self,
        *,
        database: Database,
        gateway: StripeGateway,
        notifier: Notifier,
        fallback_enabled: bool,
    ) -> None:
        self._database = database
        self._gateway = gateway
        self._notifier = notifier
        self._fallback_enabled = fallback_enabled

    async def sweep(self, now: datetime) -> SweepReport:
        """Notices, then ends, then late renewals — each pass bounded by `SWEEP_BATCH`."""
        notified = await self._notices(now)
        paused, charged, refused, retrying = await self._ends(now)
        ended = await self._late_renewals(now)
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

        `None` for each honest reason: the switch is off, there is no live consent, it names
        another tier or price, this deployment sells no monthly price for the tier, or there
        is no card on file. Raises `SeatTransientError` where Stripe could not be read —
        "Stripe is down" is not "this student has no card".
        """
        if not self._fallback_enabled or not self._gateway.can_checkout:
            return None
        async with self._database.session() as session:
            consent = await live_consent(session, user_id)
            customer_id = (await resolve(session, user_id)).stripe_customer_id
        if consent is None or customer_id is None:
            return None
        reference = self._gateway.price_ref_for(tier, BillingInterval.MONTH)
        if reference is None:
            return None
        price = await self._gateway.price(reference)
        if price is None:
            raise SeatTransientError("the monthly price could not be read")
        if not covers(consent, tier, price):
            return None
        try:
            method = await self._gateway.default_payment_method(customer_id)
        except StripeUnavailableError as error:
            raise SeatTransientError("the saved card could not be read") from error
        if method is None:
            return None
        return FallbackPlan(customer_id=customer_id, payment_method_id=method, price=price)

    # ------------------------------------------------------------------------ notices ---

    async def _notices(self, now: datetime) -> int:
        async with self._database.session() as session:
            terms = await seats_ending(session, now=now, until=now + NOTICE_LEAD, limit=SWEEP_BATCH)
        raised = 0
        for term in terms:
            try:
                plan = await self._plan(term.user_id, term.tier)
            except SeatTransientError:
                # Which of the two notices is true cannot be said yet; the next sweep asks
                # again rather than telling a student something that may be wrong.
                continue
            if await self._notify(term, plan, now):
                raised += 1
        return raised

    async def _notify(self, term: SeatTerm, plan: FallbackPlan | None, now: datetime) -> bool:
        """Raise one seven-day notice and record that it was raised, in one transaction."""
        row: Notification | None
        async with self._database.session() as session:
            user = await session.get(User, term.user_id)
            payload: dict[str, object] = {
                "seat_ends_on": _local_date(term.paid_through, user).isoformat(),
                "institution": term.institution_name,
                "charge": plan is not None,
            }
            if plan is not None:
                payload["price"] = display_price(plan.price)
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

    async def _ends(self, now: datetime) -> tuple[int, int, int, int]:
        async with self._database.session() as session:
            terms = await seats_ended(session, now=now, limit=SWEEP_BATCH)
        tally = dict.fromkeys(_Ended, 0)
        for term in terms:
            try:
                tally[await self._end(term, now)] += 1
            except Exception:
                # One seat must not stop the rest; its state is unchanged, and the next sweep
                # finds it again.
                logger.exception("Ending a seat failed", extra={"seat_id": str(term.seat_id)})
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
        than from the first attempt, so the whole of a student's wait is bounded — and every
        attempt falls inside the day Stripe keeps their charge's idempotency key.
        """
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

        attempt = await self._gateway.start_fallback_subscription(
            customer_id=plan.customer_id,
            price_id=charge.price_id,
            payment_method_id=plan.payment_method_id,
            metadata={
                METADATA_USER_ID: str(term.user_id),
                METADATA_PURPOSE: PURPOSE_SEAT_FALLBACK,
                METADATA_SEAT_FALLBACK: str(charge.id),
            },
            idempotency_key=charge.idempotency_key,
        )
        async with self._database.session() as session:
            # Seat, then plan, then charge — the order every other writer of these rows takes.
            await session.get(
                InstitutionSeat, term.seat_id, with_for_update=True, populate_existing=True
            )
            subscription = await resolve(session, term.user_id, for_update=True)
            stored = await session.get(
                SeatFallbackCharge, charge.id, with_for_update=True, populate_existing=True
            )
            if stored is None:  # pragma: no cover — committed by `_write_ahead`
                return _Ended.LEFT
            if stored.state is not SeatFallbackState.PENDING:
                # The webhook for the subscription this attempt created settled it first.
                return _Ended.LEFT

            if attempt.outcome is FallbackOutcome.UNAVAILABLE:
                stored.failure = attempt.failure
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
            if personal_plan_in_force(subscription):
                # The student bought a plan of their own while the charge was in flight. The
                # fallback is redundant from the moment it began, so it is ended at its period
                # end with the late-renewal cases (`_late_renewals`) rather than replacing the
                # plan the student chose.
                logger.warning(
                    "A seat fallback was charged beside a personal plan",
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
        is, so its idempotency key goes with the retry. `None` where the account has left the
        seat, or the term's charge has already settled — the outcome that settled it has
        already moved the account.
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

    # ------------------------------------------------------------------ late renewals ---

    async def _late_renewals(self, now: datetime) -> int:
        """End, at their period end, the fallbacks whose seat has been renewed since."""
        async with self._database.session() as session:
            rows = (
                await session.execute(
                    select(SeatFallbackCharge.id, InstitutionSeat.redeemed_by_user_id)
                    .join(InstitutionSeat, InstitutionSeat.id == SeatFallbackCharge.seat_id)
                    .where(SeatFallbackCharge.state == SeatFallbackState.CHARGED)
                    .where(SeatFallbackCharge.cancel_requested_at.is_(None))
                    .where(InstitutionSeat.paid_through > now)
                    .where(InstitutionSeat.paid_through > SeatFallbackCharge.paid_through)
                    .order_by(SeatFallbackCharge.started_at)
                    .limit(SWEEP_BATCH)
                )
            ).tuples()
            pending = list(rows)

        ended = 0
        for charge_id, user_id in pending:
            async with self._database.session() as session:
                charge = await session.get(SeatFallbackCharge, charge_id, with_for_update=True)
                if charge is None or charge.cancel_requested_at is not None:
                    continue
                subscription_id = charge.stripe_subscription_id
                key = f"{charge.idempotency_key}:end"
                still_billing = False
                if user_id is not None and subscription_id is not None:
                    current = await resolve(session, user_id)
                    still_billing = (
                        personal_plan_in_force(current)
                        and current.stripe_subscription_id == subscription_id
                    )
            # Called outside the transaction; a fallback the student already left — or one
            # that names no subscription — has nothing left to end.
            if (
                still_billing
                and subscription_id is not None
                and not await self._gateway.end_at_period_end(subscription_id, idempotency_key=key)
            ):
                continue
            async with self._database.session() as session:
                charge = await session.get(SeatFallbackCharge, charge_id, with_for_update=True)
                if charge is not None and charge.cancel_requested_at is None:
                    charge.cancel_requested_at = now
                    ended += 1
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
    "FallbackPlan",
    "SeatLifecycle",
    "SweepReport",
    "covers",
    "display_price",
    "give_consent",
    "live_consent",
    "minor_units",
    "monthly_price",
    "withdraw_consent",
]
