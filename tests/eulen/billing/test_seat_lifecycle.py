"""The seat sweep: the notice before a seat ends, the end itself, and the student's own card
where they agreed to it (§19.5, §19.6, §32.100, §32.101).

Every seat stops at its own `paid_through`, and these tests move time by handing the sweep
an instant past that date — the seat is provisioned for real, redeemed for real, and ended
by the same code the worker runs. Postgres and Redis are real; **Stripe is never reached**:
the gateway is fully configured — a key, the return URLs, a Mach monthly price — and the
calls that would cross the network are recorded and answered by the test, which is the
only way a decline, an outage and a lost response can each be produced on demand.

The assertions divide the way the founder's decisions of 2026-10-22 do:

- **The switch off** (the default): every seat that ends takes §19.5's pause, and no money
  moves.
- **The switch on**: a live consent at the current price and a card on file charge the
  seat's tier monthly; a decline or an authentication request pauses at once; an outage is
  retried under one idempotency key until the retry window closes.
- **A seat and a personal plan stay apart**: nothing here touches an account a card of its
  own is paying for.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from eulen.accounts.institutions import (
    HeldSeat,
    InstitutionSeat,
    cover,
    provision,
    redeem,
    renew,
)
from eulen.accounts.models import Language, User
from eulen.accounts.subscriptions import (
    BillingInterval,
    EntitlementSnapshot,
    SubscriptionStatus,
    Tier,
    TransitionReason,
    pause,
    resolve,
    transition,
)
from eulen.analytics.outbox import EventType, OutboundEvent
from eulen.billing.jobs import CONTEXT_SEATS, SWEEP_INSTITUTIONAL_SEATS, sweep_institutional_seats
from eulen.billing.models import SeatFallbackCharge, SeatFallbackState
from eulen.billing.seats import RETRY_WINDOW, SeatLifecycle, give_consent
from eulen.billing.stripe_gateway import (
    FallbackAttempt,
    FallbackOutcome,
    Price,
    PriceRef,
    StripeGateway,
    StripeUnavailableError,
)
from eulen.chat.streaming import NotificationStream
from eulen.data.engine import Database
from eulen.data.redis import Cache, RedisConnection
from eulen.data.scheduling import DueWork
from eulen.retention.mail import NullMailer
from eulen.retention.models import Notification, NotificationCategory
from eulen.retention.notifications import Notifier
from eulen.security.jobs import CONTEXT_DATABASE
from tests.eulen.accounts.institution_terms import EVIDENCE, OPERATOR, contract

MACH_MONTH = "price_mach_month_test"
CUSTOMER = "cus_seat_holder_test"
CARD = "pm_card_test"
FALLBACK = "sub_fallback_test"
INSTITUTION = "University of Jordan"


class ScriptedGateway(StripeGateway):
    """A configured gateway whose network calls are answered by the test.

    Everything that decides *whether* the fallback may proceed — the key, the return URLs,
    the catalogue — is the real implementation's, so a sweep that would refuse in production
    refuses here. Only the four calls that cross the network are replaced, and each one is
    recorded so a test can say exactly what Stripe would have been asked.
    """

    def __init__(self, redis: RedisConnection) -> None:
        super().__init__(
            secret_key="sk_test_unreachable",
            webhook_secret=None,
            cache=Cache(redis),
            cache_ttl=timedelta(minutes=5),
            prices=(PriceRef(tier=Tier.MACH, interval=BillingInterval.MONTH, price_id=MACH_MONTH),),
            overage_price_id=None,
            checkout_success_url="https://eulen.ai/billing/done",
            checkout_cancel_url="https://eulen.ai/billing/cancelled",
            portal_return_url="https://eulen.ai/settings/billing",
        )
        self.amount = Decimal("10.00")
        self.card: str | None = CARD
        self.card_unreadable = False
        self.outcome = FallbackAttempt(
            outcome=FallbackOutcome.CHARGED,
            subscription_id=FALLBACK,
            status="active",
            period_end=datetime(2030, 1, 1, tzinfo=UTC),
        )
        self.charges: list[dict[str, Any]] = []
        self.ended: list[tuple[str, str]] = []

    async def price(self, reference: PriceRef) -> Price | None:
        return Price(
            price_id=reference.price_id,
            tier=reference.tier,
            interval=reference.interval,
            amount_usd=self.amount,
            currency="USD",
        )

    async def default_payment_method(self, customer_id: str) -> str | None:
        if self.card_unreadable:
            raise StripeUnavailableError("APIConnectionError")
        return self.card

    async def start_fallback_subscription(
        self,
        *,
        customer_id: str,
        price_id: str,
        payment_method_id: str,
        metadata: dict[str, str],
        idempotency_key: str,
    ) -> FallbackAttempt:
        self.charges.append(
            {
                "customer_id": customer_id,
                "price_id": price_id,
                "payment_method_id": payment_method_id,
                "metadata": metadata,
                "idempotency_key": idempotency_key,
            }
        )
        return self.outcome

    async def end_at_period_end(self, subscription_id: str, *, idempotency_key: str) -> bool:
        self.ended.append((subscription_id, idempotency_key))
        return True


@pytest.fixture
def gateway(redis: RedisConnection) -> ScriptedGateway:
    return ScriptedGateway(redis)


def lifecycle(
    database: Database, gateway: ScriptedGateway, redis: RedisConnection, *, enabled: bool
) -> SeatLifecycle:
    """The sweep as the worker assembles it: the real notifier, over the real Redis stream,
    with no mail provider — so a notice is a durable row and an event, and nothing else."""
    return SeatLifecycle(
        database=database,
        gateway=gateway,
        notifier=Notifier(database, NotificationStream(redis), NullMailer()),
        fallback_enabled=enabled,
    )


@dataclass(frozen=True, slots=True)
class Seated:
    """A student on a redeemed seat, and the seat's term."""

    user_id: uuid.UUID
    institution_id: uuid.UUID
    seat_id: uuid.UUID
    paid_through: datetime


async def seated(
    database: Database,
    *,
    days: float = 3,
    terms: dict[str, Any] | None = None,
    timezone: str | None = None,
) -> Seated:
    """Provision an institution, and put a new student on one of its seats.

    Redeemed through `redeem` and placed through `cover`, exactly as the redeem route does,
    so the account is `institutional` on the seat and dated to its `paid_through`.
    """
    now = datetime.now(UTC)
    async with database.session() as session:
        provisioned = await provision(
            session,
            name=INSTITUTION,
            tier=Tier.MACH,
            seats=2,
            **(terms if terms is not None else contract(days=days)),
        )
        user = User(email=f"{uuid.uuid4().hex[:8]}@example.edu.jo", timezone=timezone)
        session.add(user)
        await session.flush()
        seat = await redeem(session, key=provisioned.keys[0], user_id=user.id, now=now)
        assert seat is not None
        await cover(
            session,
            user.id,
            HeldSeat(seat=seat, institution=provisioned.institution),
            reason=TransitionReason.SEAT_REDEEMED,
            at=now,
        )
        return Seated(
            user_id=user.id,
            institution_id=provisioned.institution.id,
            seat_id=seat.id,
            paid_through=seat.paid_through,
        )


async def consented(
    database: Database,
    holder: Seated,
    *,
    amount: Decimal = Decimal("10.00"),
) -> None:
    """Give the holder a Stripe customer and a live consent to the fallback at `amount`."""
    async with database.session() as session:
        subscription = await resolve(session, holder.user_id, for_update=True)
        subscription.stripe_customer_id = CUSTOMER
        await give_consent(
            session,
            holder.user_id,
            version="2026-10-22",
            language=Language.EN,
            tier=Tier.MACH,
            price=Price(
                price_id=MACH_MONTH,
                tier=Tier.MACH,
                interval=BillingInterval.MONTH,
                amount_usd=amount,
                currency="USD",
            ),
            at=datetime.now(UTC),
        )


async def plan(
    database: Database, user_id: uuid.UUID
) -> tuple[Tier, SubscriptionStatus, BillingInterval | None, str | None, datetime | None]:
    """The stored plan as plain values, so an assertion cannot read through a closed session."""
    async with database.session() as session:
        subscription = await resolve(session, user_id)
        return (
            subscription.tier,
            subscription.status,
            subscription.billing_interval,
            subscription.stripe_subscription_id,
            subscription.current_period_end,
        )


async def snapshots(
    database: Database, user_id: uuid.UUID
) -> list[tuple[TransitionReason, datetime]]:
    async with database.session() as session:
        rows = await session.execute(
            select(EntitlementSnapshot.reason, EntitlementSnapshot.at)
            .where(EntitlementSnapshot.user_id == user_id)
            .order_by(EntitlementSnapshot.created_at)
        )
        return [(reason, at) for reason, at in rows.tuples()]


async def charges(database: Database, seat_id: uuid.UUID) -> list[SeatFallbackCharge]:
    async with database.session() as session:
        rows = (
            (
                await session.execute(
                    select(SeatFallbackCharge).where(SeatFallbackCharge.seat_id == seat_id)
                )
            )
            .scalars()
            .all()
        )
        session.expunge_all()
        return list(rows)


async def notices(database: Database, user_id: uuid.UUID) -> list[Notification]:
    async with database.session() as session:
        rows = (
            (
                await session.execute(
                    select(Notification)
                    .where(Notification.user_id == user_id)
                    .order_by(Notification.created_at)
                )
            )
            .scalars()
            .all()
        )
        session.expunge_all()
        return list(rows)


def after(holder: Seated, by: timedelta = timedelta(minutes=1)) -> datetime:
    """An instant `by` past the seat's own end."""
    return holder.paid_through + by


# ------------------------------------------------------------- the switch off ---


async def test_a_seat_that_ends_pauses_its_holder_at_its_own_date(
    database: Database, gateway: ScriptedGateway, redis: RedisConnection
) -> None:
    """§32.100's decided bound: a redeemed seat stops at its own paid-through date, and with
    the fallback off that stop is §19.5's pause — the tier kept, nothing lost, recorded as
    `SEAT_LAPSED` and dated to the instant the term ran out rather than to the sweep."""
    holder = await seated(database)

    report = await lifecycle(database, gateway, redis, enabled=False).sweep(after(holder))

    assert report.paused == 1
    tier, status, _, _, _ = await plan(database, holder.user_id)
    assert (tier, status) == (Tier.MACH, SubscriptionStatus.PAUSED)
    reason, at = (await snapshots(database, holder.user_id))[-1]
    assert reason is TransitionReason.SEAT_LAPSED
    assert at == holder.paid_through
    assert gateway.charges == []


async def test_the_pause_is_reported_to_track_a(
    database: Database, gateway: ScriptedGateway, redis: RedisConnection
) -> None:
    """§23.3: the plan change is written in the transaction that caused it, so Track A hears
    about a seat's end through the same `user.plan_changed` every other transition sends."""
    holder = await seated(database)

    await lifecycle(database, gateway, redis, enabled=False).sweep(after(holder))

    async with database.session() as session:
        events = (
            (
                await session.execute(
                    select(OutboundEvent).where(
                        OutboundEvent.event_type == EventType.USER_PLAN_CHANGED.value
                    )
                )
            )
            .scalars()
            .all()
        )
    lapsed = [event for event in events if event.payload["data"]["reason"] == "seat_lapsed"]
    assert len(lapsed) == 1
    assert lapsed[0].payload["data"]["user_id"] == str(holder.user_id)
    assert lapsed[0].payload["data"]["to_status"] == SubscriptionStatus.PAUSED.value


async def test_a_seat_still_running_is_left_alone(
    database: Database, gateway: ScriptedGateway, redis: RedisConnection
) -> None:
    """The sweep ends what has run out and nothing else — a lapse never cuts anyone off
    mid-term, and neither does a sweep that runs a minute early."""
    holder = await seated(database)

    report = await lifecycle(database, gateway, redis, enabled=False).sweep(
        holder.paid_through - timedelta(minutes=1)
    )

    assert report.paused == 0
    assert (await plan(database, holder.user_id))[1] is SubscriptionStatus.INSTITUTIONAL


async def test_an_ended_seat_does_not_touch_a_personal_plan_in_force(
    database: Database, gateway: ScriptedGateway, redis: RedisConnection
) -> None:
    """A seat and a personal plan are two payers (§32.101). A student who moved onto a card
    of their own keeps it, whatever the seat behind it does — the sweep neither pauses the
    plan nor tells them about a seat that no longer decides anything."""
    holder = await seated(database)
    async with database.session() as session:
        await transition(
            session,
            holder.user_id,
            tier=Tier.MACH,
            status=SubscriptionStatus.ACTIVE,
            reason=TransitionReason.CHECKOUT,
            at=datetime.now(UTC),
            stripe_customer_id=CUSTOMER,
            stripe_subscription_id="sub_personal_test",
        )
    sweep = lifecycle(database, gateway, redis, enabled=True)

    notified = await sweep.sweep(datetime.now(UTC))
    ended = await sweep.sweep(after(holder))

    assert notified.notified == 0
    assert ended.paused == 0
    _, status, _, subscription_id, _ = await plan(database, holder.user_id)
    assert (status, subscription_id) == (SubscriptionStatus.ACTIVE, "sub_personal_test")
    assert await notices(database, holder.user_id) == []
    assert gateway.charges == []


# --------------------------------------------------------------------- notices ---


async def test_the_holder_is_told_seven_days_ahead_and_once(
    database: Database, gateway: ScriptedGateway, redis: RedisConnection
) -> None:
    """CLAUDE.md §6's "no unexplained cliffs", in the pause variant the switch-off deployment
    must give: a `billing` notification naming the institution and the day the seat ends,
    with no price, because nothing will be charged. Raised once per term — the next sweep
    finds the term already told."""
    holder = await seated(database, days=3)
    sweep = lifecycle(database, gateway, redis, enabled=False)

    first = await sweep.sweep(datetime.now(UTC))
    second = await sweep.sweep(datetime.now(UTC))

    assert (first.notified, second.notified) == (1, 0)
    raised = await notices(database, holder.user_id)
    assert len(raised) == 1
    assert raised[0].category is NotificationCategory.BILLING
    assert raised[0].payload == {
        "seat_ends_on": holder.paid_through.astimezone(UTC).date().isoformat(),
        "institution": INSTITUTION,
        "charge": False,
    }


async def test_no_notice_is_raised_further_out_than_seven_days(
    database: Database, gateway: ScriptedGateway, redis: RedisConnection
) -> None:
    """A month out is not ahead of a cliff, it is noise — the notice exists for the week the
    student can act in."""
    holder = await seated(database, days=30)

    report = await lifecycle(database, gateway, redis, enabled=False).sweep(datetime.now(UTC))

    assert report.notified == 0
    assert await notices(database, holder.user_id) == []


async def test_a_renewal_re_arms_the_notice_for_the_new_term(
    database: Database, gateway: ScriptedGateway, redis: RedisConnection
) -> None:
    """`notice_raised_for` holds the date the notice was about, so moving the date is what
    makes the next one due — nothing has to remember to clear a flag."""
    holder = await seated(database, days=3)
    sweep = lifecycle(database, gateway, redis, enabled=False)
    await sweep.sweep(datetime.now(UTC))

    renewed_to = datetime.now(UTC) + timedelta(days=10)
    async with database.session() as session:
        outcome = await renew(
            session,
            holder.institution_id,
            paid_through=renewed_to,
            actor=OPERATOR,
            evidence=EVIDENCE,
            at=datetime.now(UTC),
        )
        assert outcome is not None and outcome.changed
    report = await sweep.sweep(renewed_to - timedelta(days=3))

    assert report.notified == 1
    raised = await notices(database, holder.user_id)
    assert [notice.payload["seat_ends_on"] for notice in raised] == [
        holder.paid_through.astimezone(UTC).date().isoformat(),
        renewed_to.astimezone(UTC).date().isoformat(),
    ]


async def test_the_notice_dates_the_end_in_the_students_own_timezone(
    database: Database, gateway: ScriptedGateway, redis: RedisConnection
) -> None:
    """The date a student reads must be the day the seat ends where they are (§14.2): a term
    ending at 22:30 UTC ends the next morning in Riyadh, and saying the UTC date would tell
    them it ended a day before it did."""
    now = datetime.now(UTC)
    late_evening = (now + timedelta(days=3)).replace(hour=22, minute=30, second=0, microsecond=0)
    holder = await seated(
        database,
        terms={"paid_through": late_evening, "actor": OPERATOR, "evidence": EVIDENCE, "at": now},
        timezone="Asia/Riyadh",
    )

    await lifecycle(database, gateway, redis, enabled=False).sweep(now)

    local = late_evening.astimezone(ZoneInfo("Asia/Riyadh")).date()
    assert local != late_evening.date()
    assert (await notices(database, holder.user_id))[0].payload["seat_ends_on"] == (
        local.isoformat()
    )


async def test_a_consenting_holder_is_told_the_price_their_card_will_be_charged(
    database: Database, gateway: ScriptedGateway, redis: RedisConnection
) -> None:
    """The charge variant, and only where the charge would really happen — switch on, a live
    consent at today's price, a card on file. The price is Stripe's, read at the notice."""
    holder = await seated(database, days=3)
    await consented(database, holder)

    await lifecycle(database, gateway, redis, enabled=True).sweep(datetime.now(UTC))

    payload = (await notices(database, holder.user_id))[0].payload
    assert payload["charge"] is True
    assert payload["price"] == "$10.00"
    assert payload["institution"] == INSTITUTION


async def test_a_notice_is_held_back_while_the_card_cannot_be_read(
    database: Database, gateway: ScriptedGateway, redis: RedisConnection
) -> None:
    """Which of the two notices is true cannot be said while Stripe is unreachable, so none is
    sent — a student is not told they will be paused when they will be charged — and the next
    sweep asks again."""
    holder = await seated(database, days=3)
    await consented(database, holder)
    gateway.card_unreadable = True
    sweep = lifecycle(database, gateway, redis, enabled=True)

    held = await sweep.sweep(datetime.now(UTC))
    gateway.card_unreadable = False
    told = await sweep.sweep(datetime.now(UTC))

    assert (held.notified, told.notified) == (0, 1)
    assert (await notices(database, holder.user_id))[0].payload["charge"] is True


# ---------------------------------------------------------- the fallback charge ---


async def test_a_consenting_holder_is_carried_on_by_their_own_card(
    database: Database, gateway: ScriptedGateway, redis: RedisConnection
) -> None:
    """§19.6's fallback, as decided on 2026-10-22: the seat's tier, monthly, charged to the
    saved card — the plan carries on, recorded as `SEAT_FALLBACK`, and the charge row says
    which subscription Stripe created."""
    holder = await seated(database)
    await consented(database, holder)

    report = await lifecycle(database, gateway, redis, enabled=True).sweep(after(holder))

    assert report.charged == 1
    tier, status, interval, subscription_id, period_end = await plan(database, holder.user_id)
    assert (tier, status, interval) == (
        Tier.MACH,
        SubscriptionStatus.ACTIVE,
        BillingInterval.MONTH,
    )
    assert subscription_id == FALLBACK
    assert period_end == gateway.outcome.period_end
    assert (await snapshots(database, holder.user_id))[-1][0] is TransitionReason.SEAT_FALLBACK

    (charge,) = await charges(database, holder.seat_id)
    assert charge.state is SeatFallbackState.CHARGED
    assert charge.stripe_subscription_id == FALLBACK
    assert charge.paid_through == holder.paid_through
    assert charge.settled_at is not None


async def test_the_charge_names_its_student_its_row_and_its_idempotency_key(
    database: Database, gateway: ScriptedGateway, redis: RedisConnection
) -> None:
    """What Stripe is asked for is what the webhook will need back: the student, that this
    is a fallback, and which row it settles — and the idempotency key written before the call
    goes with it, so a retry can only return the first attempt's outcome."""
    holder = await seated(database)
    await consented(database, holder)

    await lifecycle(database, gateway, redis, enabled=True).sweep(after(holder))

    (charge,) = await charges(database, holder.seat_id)
    (asked,) = gateway.charges
    assert asked == {
        "customer_id": CUSTOMER,
        "price_id": MACH_MONTH,
        "payment_method_id": CARD,
        "metadata": {
            "eulen_user_id": str(holder.user_id),
            "eulen_purpose": "seat_fallback",
            "eulen_seat_fallback": str(charge.id),
        },
        "idempotency_key": charge.idempotency_key,
    }


async def test_a_declined_card_pauses_the_seat_at_once(
    database: Database, gateway: ScriptedGateway, redis: RedisConnection
) -> None:
    """One attempt, and a decline is final (founder, 2026-10-22): the row records why, the
    seat takes §19.5's pause, and the next sweep asks Stripe nothing more."""
    holder = await seated(database)
    await consented(database, holder)
    gateway.outcome = FallbackAttempt(
        outcome=FallbackOutcome.REFUSED, failure="CardError:card_declined"
    )
    sweep = lifecycle(database, gateway, redis, enabled=True)

    report = await sweep.sweep(after(holder))
    await sweep.sweep(after(holder, timedelta(hours=1)))

    assert (report.refused, report.paused) == (1, 1)
    (charge,) = await charges(database, holder.seat_id)
    assert charge.state is SeatFallbackState.REFUSED
    assert charge.failure == "CardError:card_declined"
    assert (await plan(database, holder.user_id))[1] is SubscriptionStatus.PAUSED
    assert (await snapshots(database, holder.user_id))[-1][0] is TransitionReason.SEAT_LAPSED
    assert len(gateway.charges) == 1


async def test_an_unanswered_charge_is_retried_under_the_same_key(
    database: Database, gateway: ScriptedGateway, redis: RedisConnection
) -> None:
    """Stripe not answering is not a decline. The student stays on the seat, the row stays
    `pending` with its reason, and the retry carries the key written before the first call —
    which Stripe answers with the first attempt's result instead of charging again."""
    holder = await seated(database)
    await consented(database, holder)
    gateway.outcome = FallbackAttempt(
        outcome=FallbackOutcome.UNAVAILABLE, failure="APIConnectionError"
    )
    sweep = lifecycle(database, gateway, redis, enabled=True)

    first = await sweep.sweep(after(holder))
    second = await sweep.sweep(after(holder, timedelta(hours=2)))

    assert (first.retrying, second.retrying) == (1, 1)
    (charge,) = await charges(database, holder.seat_id)
    assert charge.state is SeatFallbackState.PENDING
    assert charge.failure == "APIConnectionError"
    assert (await plan(database, holder.user_id))[1] is SubscriptionStatus.INSTITUTIONAL
    keys = [asked["idempotency_key"] for asked in gateway.charges]
    assert keys == [charge.idempotency_key, charge.idempotency_key]


async def test_an_unanswered_charge_is_abandoned_when_the_window_closes(
    database: Database, gateway: ScriptedGateway, redis: RedisConnection
) -> None:
    """The retry window is measured from the seat's end and stops inside the day Stripe keeps
    a key: at it, the row is abandoned, the seat pauses, and Stripe is not asked again with a
    key it may already have forgotten."""
    holder = await seated(database)
    await consented(database, holder)
    gateway.outcome = FallbackAttempt(
        outcome=FallbackOutcome.UNAVAILABLE, failure="APIConnectionError"
    )
    sweep = lifecycle(database, gateway, redis, enabled=True)
    await sweep.sweep(after(holder))

    closed = await sweep.sweep(after(holder, RETRY_WINDOW + timedelta(minutes=1)))

    assert closed.paused == 1
    (charge,) = await charges(database, holder.seat_id)
    assert charge.state is SeatFallbackState.ABANDONED
    assert charge.settled_at is not None
    assert (await plan(database, holder.user_id))[1] is SubscriptionStatus.PAUSED
    assert len(gateway.charges) == 1


@pytest.mark.parametrize("reason", ["no consent", "another price", "no card"])
async def test_without_a_charge_the_student_agreed_to_the_seat_pauses(
    database: Database, gateway: ScriptedGateway, redis: RedisConnection, reason: str
) -> None:
    """A consent is to a charge at the price it named, and a card is what it is charged to.
    Missing either — or a price that has moved since — is the pause, with Stripe never asked
    for a charge the student did not agree to (§32.101)."""
    holder = await seated(database)
    if reason == "another price":
        await consented(database, holder, amount=Decimal("12.00"))
    elif reason == "no card":
        await consented(database, holder)
        gateway.card = None

    report = await lifecycle(database, gateway, redis, enabled=True).sweep(after(holder))

    assert report.paused == 1
    assert (await plan(database, holder.user_id))[1] is SubscriptionStatus.PAUSED
    assert gateway.charges == []
    assert await charges(database, holder.seat_id) == []


async def test_the_switch_off_charges_nobody_who_consented(
    database: Database, gateway: ScriptedGateway, redis: RedisConnection
) -> None:
    """`institutional_card_fallback_enabled` is off until a Stripe test-mode run proves the
    path (founder, 2026-10-22): a consent, a card and a matching price still end in the
    pause, and no money moves on Eulen's initiative."""
    holder = await seated(database)
    await consented(database, holder)

    report = await lifecycle(database, gateway, redis, enabled=False).sweep(after(holder))

    assert report.paused == 1
    assert gateway.charges == []


async def test_an_unreadable_card_keeps_the_seat_until_the_window_closes(
    database: Database, gateway: ScriptedGateway, redis: RedisConnection
) -> None:
    """ "Stripe is down" is not "this student has no card": inside the window the student
    stays on the seat and is looked at again; past it the pause applies, with no charge row
    because nothing was ever attempted."""
    holder = await seated(database)
    await consented(database, holder)
    gateway.card_unreadable = True
    sweep = lifecycle(database, gateway, redis, enabled=True)

    waiting = await sweep.sweep(after(holder))
    status_while_waiting = (await plan(database, holder.user_id))[1]
    closed = await sweep.sweep(after(holder, RETRY_WINDOW + timedelta(minutes=1)))

    assert waiting.retrying == 1
    assert status_while_waiting is SubscriptionStatus.INSTITUTIONAL
    assert closed.paused == 1
    assert (await plan(database, holder.user_id))[1] is SubscriptionStatus.PAUSED
    assert await charges(database, holder.seat_id) == []
    assert gateway.charges == []


# --------------------------------------------------------------- late renewals ---


async def test_a_late_renewal_ends_the_fallback_at_its_period_end_once(
    database: Database, gateway: ScriptedGateway, redis: RedisConnection
) -> None:
    """The institution renews after the student's card took over: the fallback is set to end
    when the month they paid for does (founder, 2026-10-22: stop charges, never refund), and
    the request is made once — the next sweep finds it already asked."""
    holder = await seated(database)
    await consented(database, holder)
    sweep = lifecycle(database, gateway, redis, enabled=True)
    await sweep.sweep(after(holder))

    async with database.session() as session:
        await renew(
            session,
            holder.institution_id,
            paid_through=datetime.now(UTC) + timedelta(days=365),
            actor=OPERATOR,
            evidence=EVIDENCE,
            at=datetime.now(UTC),
        )
    first = await sweep.sweep(after(holder, timedelta(minutes=2)))
    second = await sweep.sweep(after(holder, timedelta(minutes=3)))

    (charge,) = await charges(database, holder.seat_id)
    assert (first.fallbacks_ended, second.fallbacks_ended) == (1, 0)
    assert gateway.ended == [(FALLBACK, f"{charge.idempotency_key}:end")]
    assert charge.cancel_requested_at is not None
    # The plan the student is paying for stays in force until Stripe ends it.
    assert (await plan(database, holder.user_id))[1] is SubscriptionStatus.ACTIVE


async def test_a_fallback_the_student_already_left_is_closed_without_asking_stripe(
    database: Database, gateway: ScriptedGateway, redis: RedisConnection
) -> None:
    """Once the fallback is no longer the plan the account is on — here it ended and the
    renewal put the student back on their seat — there is no subscription left to end, and
    the row is closed without a Stripe call that could only fail."""
    holder = await seated(database)
    await consented(database, holder)
    sweep = lifecycle(database, gateway, redis, enabled=True)
    await sweep.sweep(after(holder))
    async with database.session() as session:
        await pause(
            session, holder.user_id, reason=TransitionReason.CANCELLED, at=datetime.now(UTC)
        )
        renewal = await renew(
            session,
            holder.institution_id,
            paid_through=datetime.now(UTC) + timedelta(days=365),
            actor=OPERATOR,
            evidence=EVIDENCE,
            at=datetime.now(UTC),
        )
        assert renewal is not None and renewal.holders_resumed == 1

    report = await sweep.sweep(after(holder, timedelta(minutes=2)))

    assert report.fallbacks_ended == 1
    assert gateway.ended == []
    (charge,) = await charges(database, holder.seat_id)
    assert charge.cancel_requested_at is not None
    assert (await plan(database, holder.user_id))[1] is SubscriptionStatus.INSTITUTIONAL


# ---------------------------------------------------------------------- the job ---


async def test_the_job_schedules_its_successor_and_reports_what_it_did(
    database: Database, gateway: ScriptedGateway, redis: RedisConnection
) -> None:
    """§24.4: the job writes its next run before doing any work, so a run that exhausts its
    retries costs one skipped sweep and never the schedule."""
    holder = await seated(database)
    async with database.session() as session:
        seat = await session.get(InstitutionSeat, holder.seat_id)
        assert seat is not None
        # Ended already, so the job's own instant — the wall clock — finds it.
        seat.paid_through = datetime.now(UTC) - timedelta(minutes=1)

    report = await sweep_institutional_seats(
        {
            CONTEXT_SEATS: lifecycle(database, gateway, redis, enabled=False),
            CONTEXT_DATABASE: database,
        }
    )

    assert "paused=1" in report
    async with database.session() as session:
        scheduled = (
            (
                await session.execute(
                    select(DueWork).where(DueWork.kind == SWEEP_INSTITUTIONAL_SEATS)
                )
            )
            .scalars()
            .all()
        )
    assert len(scheduled) == 1
    assert scheduled[0].reference == SWEEP_INSTITUTIONAL_SEATS
    assert scheduled[0].next_run_at > datetime.now(UTC)
