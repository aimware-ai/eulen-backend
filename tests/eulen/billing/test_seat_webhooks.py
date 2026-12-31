"""The webhook path's half of the seat lifecycle (§19.6, §32.100, §32.101).

Three properties, each a way the processor could otherwise move a plan that is not the
event's business:

- **An institution's own customer is the institution's.** Its lump invoice's outcome is
  recorded in the institution's history for the operator and moves no student's plan —
  whatever metadata a hand-edited invoice carries. Lapse and renewal are the operator's
  (§32.100); the processor is not the whole of institutional money.
- **A seat and a personal plan are two payers.** A personal plan that ends hands a student
  back to a seat they still hold rather than pausing them, because the institution is still
  paying for it.
- **The webhook is the fallback's second author.** The card a student saved is made their
  default, and a fallback subscription Stripe created settles its charge row even where the
  sweep that started it never heard back.

The same harness as `test_webhook.py` — the real receiver, the real signature check, the
real processor over real Postgres — with the Stripe API key absent, so nothing is reached.
"""

from __future__ import annotations

import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI
from sqlalchemy import select, update

from eulen.accounts.institutions import (
    HeldSeat,
    Institution,
    InstitutionEvent,
    InstitutionEventKind,
    InstitutionSeat,
    InstitutionStatus,
    cover,
    institution_of,
    provision,
    redeem,
)
from eulen.accounts.subscriptions import (
    SubscriptionStatus,
    Tier,
    TransitionReason,
    pause,
    resolve,
    transition,
)
from eulen.billing.gateway import ProcessorUnavailableError
from eulen.billing.models import SeatFallbackCharge, SeatFallbackState, StripeEvent
from eulen.billing.runtime import STATE_ATTRIBUTE as BILLING_STATE
from eulen.billing.service import (
    METADATA_PURPOSE,
    METADATA_SEAT_FALLBACK,
    METADATA_USER_ID,
    PURPOSE_SEAT_FALLBACK,
)
from eulen.data.engine import Database
from tests.conftest import stripe_signature
from tests.eulen.accounts.institution_terms import contract
from tests.eulen.billing.test_subscription_identity import (
    _account,
    _deliver,
    _invoice,
    _reasons,
    _subscription,
)
from tests.eulen.billing.test_webhook import (
    PLUS_MONTHLY,
    _run,
    billing_app,
    checkout_object,
    envelope,
    post,
    student,
)

__all__ = ["billing_app", "student"]  # fixtures this module requests

pytestmark = pytest.mark.usefixtures("api_app")

INSTITUTION_CUSTOMER = "cus_institution_1"
"""The Stripe customer the institution's lump invoice is raised against."""


async def _institution(
    database: Database, *, tier: Tier = Tier.PLUS, customer: str | None = INSTITUTION_CUSTOMER
) -> tuple[uuid.UUID, tuple[str, ...]]:
    """A provisioned institution, its id and its plaintext keys."""
    async with database.session() as session:
        provisioned = await provision(
            session,
            **contract(),
            name="University of Jordan",
            tier=tier,
            seats=2,
            stripe_customer_id=customer,
        )
        return provisioned.institution.id, provisioned.keys


async def _on_personal_plan(database: Database, user_id: uuid.UUID) -> None:
    """The student pays for Plus monthly with their own card: `cus_test_1`, `sub_test_1`."""
    async with database.session() as session:
        await transition(
            session,
            user_id,
            tier=Tier.PLUS,
            status=SubscriptionStatus.ACTIVE,
            reason=TransitionReason.CHECKOUT,
            at=datetime.now(UTC),
            stripe_customer_id="cus_test_1",
            stripe_subscription_id="sub_test_1",
        )


async def _hold_behind_plan(database: Database, user_id: uuid.UUID, key: str) -> uuid.UUID:
    """Redeem a key while on a personal plan: the seat is claimed and held behind it, the
    plan stays in force (founder, 2026-10-22). Returns the seat's id."""
    async with database.session() as session:
        seat = await redeem(session, key=key, user_id=user_id, now=datetime.now(UTC))
        assert seat is not None
        current = await resolve(session, user_id, for_update=True)
        current.institution_seat_id = seat.id
        return seat.id


async def _on_seat(database: Database, user_id: uuid.UUID, key: str) -> uuid.UUID:
    """Redeem a key with no plan of one's own: the account is on the seat."""
    async with database.session() as session:
        seat = await redeem(session, key=key, user_id=user_id, now=datetime.now(UTC))
        assert seat is not None
        institution = await institution_of(session, seat)
        await cover(
            session,
            user_id,
            HeldSeat(seat=seat, institution=institution),
            reason=TransitionReason.SEAT_REDEEMED,
            at=datetime.now(UTC),
        )
        return seat.id


async def _paid_through(database: Database, seat_id: uuid.UUID) -> datetime:
    async with database.session() as session:
        seat = await session.get(InstitutionSeat, seat_id)
        assert seat is not None
        return seat.paid_through


async def _expire(database: Database, seat_id: uuid.UUID) -> None:
    """Move a seat's term into the past, as a year's passing would."""
    async with database.session() as session:
        await session.execute(
            update(InstitutionSeat)
            .where(InstitutionSeat.id == seat_id)
            .values(paid_through=datetime.now(UTC) - timedelta(days=1))
        )


async def _events(database: Database, institution_id: uuid.UUID) -> list[InstitutionEvent]:
    async with database.session() as session:
        rows = (
            (
                await session.execute(
                    select(InstitutionEvent)
                    .where(InstitutionEvent.institution_id == institution_id)
                    .order_by(InstitutionEvent.created_at)
                )
            )
            .scalars()
            .all()
        )
        session.expunge_all()
    return list(rows)


async def _deliver_once(
    app: FastAPI, api: httpx2.AsyncClient, database: Database, event_type: str, obj: Any
) -> str:
    """Deliver and process one event, returning Stripe's id for it."""
    payload = envelope(event_type, obj)
    await post(api, payload, stripe_signature(payload))
    event_id: str = json.loads(payload)["id"]
    assert await _run(app, database, event_id)
    return event_id


# ------------------------------------------------------- the institution's customer ---


@pytest.mark.parametrize(
    ("event_type", "kind"),
    [
        ("invoice.payment_failed", InstitutionEventKind.INVOICE_PAYMENT_FAILED),
        ("invoice.paid", InstitutionEventKind.INVOICE_PAID),
    ],
)
async def test_an_institutions_invoice_is_recorded_for_the_institution(
    billing_app: FastAPI,
    api: httpx2.AsyncClient,
    database: Database,
    student: uuid.UUID,
    event_type: str,
    kind: InstitutionEventKind,
) -> None:
    """§32.101: the institution's invoice outcome joins its history, unchanged in status —
    the decision to lapse is the operator's (§32.100), not this event's."""
    institution_id, _ = await _institution(database)
    invoice = _invoice(
        student, period_end=None, subscription_id=None, customer=INSTITUTION_CUSTOMER
    )

    event_id = await _deliver_once(billing_app, api, database, event_type, invoice)

    recorded = [row for row in await _events(database, institution_id) if row.kind is kind]
    assert len(recorded) == 1
    row = recorded[0]
    assert row.stripe_event_id == event_id
    assert row.stripe_invoice_id == "in_test_1"
    assert row.from_status is InstitutionStatus.ACTIVE
    assert row.to_status is InstitutionStatus.ACTIVE
    assert row.actor is None and row.evidence is None
    async with database.session() as session:
        institution = await session.get(Institution, institution_id)
        assert institution is not None
        assert institution.status is InstitutionStatus.ACTIVE


async def test_an_institutions_failed_invoice_never_reaches_a_students_plan(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """The invoice carries a real student's id in its metadata — a hand-edited invoice, or a
    copied one — and that student is on a personal plan the event would otherwise move to
    `past_due`. The institution's customer is matched first, so it moves nothing."""
    await _institution(database)
    await _on_personal_plan(database, student)
    invoice = _invoice(
        student,
        period_end=int(time.time()) + 86_400,
        subscription_id="sub_test_1",
        customer=INSTITUTION_CUSTOMER,
    )

    await _deliver_once(billing_app, api, database, "invoice.payment_failed", invoice)

    tier, status, customer, subscription_id, _ = await _account(database, student)
    assert (tier, status) == (Tier.PLUS, SubscriptionStatus.ACTIVE)
    assert (customer, subscription_id) == ("cus_test_1", "sub_test_1")
    assert await _reasons(database, student) == [TransitionReason.CHECKOUT]


async def test_a_redelivered_institution_invoice_is_recorded_once(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """At-least-once delivery (§19.2): the same event twice is one row in the history."""
    institution_id, _ = await _institution(database)
    invoice = _invoice(
        student, period_end=None, subscription_id=None, customer=INSTITUTION_CUSTOMER
    )
    payload = envelope("invoice.payment_failed", invoice)
    event_id = json.loads(payload)["id"]

    first = await post(api, payload, stripe_signature(payload))
    assert await _run(billing_app, database, event_id)
    second = await post(api, payload, stripe_signature(payload))
    assert await _run(billing_app, database, event_id) is False

    assert (first.status_code, second.status_code) == (200, 200)
    assert len(await _events(database, institution_id)) == 2  # provisioned + this report
    kinds = [row.kind for row in await _events(database, institution_id)]
    assert kinds.count(InstitutionEventKind.INVOICE_PAYMENT_FAILED) == 1


async def test_any_other_event_for_the_institution_is_acknowledged_and_ignored(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """A subscription event for the institution's customer has no student on the other end
    of it: nothing changes, and the history records nothing it could be mistaken for."""
    institution_id, _ = await _institution(database)
    await _on_personal_plan(database, student)

    await _deliver_once(
        billing_app,
        api,
        database,
        "customer.subscription.updated",
        _subscription(
            student,
            subscription_id="sub_institution",
            customer=INSTITUTION_CUSTOMER,
            status="canceled",
        ),
    )

    tier, status, _, subscription_id, _ = await _account(database, student)
    assert (tier, status, subscription_id) == (Tier.PLUS, SubscriptionStatus.ACTIVE, "sub_test_1")
    assert [row.kind for row in await _events(database, institution_id)] == [
        InstitutionEventKind.PROVISIONED
    ]


# ------------------------------------------------ a personal plan ends, a seat remains ---


async def test_a_personal_plan_that_ends_hands_the_student_back_to_their_seat(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """The student redeemed a key while paying for Plus; the seat — Max, still paid for
    — waited behind the plan. The plan ends, and the seat covers them instead of a pause,
    dated to the seat's own term (§32.101)."""
    _, keys = await _institution(database, tier=Tier.MAX)
    await _on_personal_plan(database, student)
    seat_id = await _hold_behind_plan(database, student, keys[0])

    await _deliver(
        billing_app, api, database, "customer.subscription.deleted", _subscription(student)
    )

    tier, status, _, _, period_end = await _account(database, student)
    assert (tier, status) == (Tier.MAX, SubscriptionStatus.INSTITUTIONAL)
    assert period_end == await _paid_through(database, seat_id)
    assert (await _reasons(database, student))[-1] is TransitionReason.SEAT_RESUMED


async def test_a_personal_plan_that_ends_after_the_seat_did_is_paused(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """A seat past its own paid-through date covers nobody: the ordinary §19.5 pause."""
    _, keys = await _institution(database, tier=Tier.MAX)
    await _on_personal_plan(database, student)
    seat_id = await _hold_behind_plan(database, student, keys[0])
    await _expire(database, seat_id)

    await _deliver(
        billing_app, api, database, "customer.subscription.deleted", _subscription(student)
    )

    tier, status, _, _, _ = await _account(database, student)
    assert (tier, status) == (Tier.PLUS, SubscriptionStatus.PAUSED)
    assert (await _reasons(database, student))[-1] is TransitionReason.CANCELLED


async def test_a_cancelled_personal_plan_hands_the_student_back_to_their_seat_too(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """Stripe also reports an ended plan as an update with a terminal status. It is the same
    fact, so it has the same answer — the seat, not a pause."""
    _, keys = await _institution(database, tier=Tier.MAX)
    await _on_personal_plan(database, student)
    seat_id = await _hold_behind_plan(database, student, keys[0])

    await _deliver(
        billing_app,
        api,
        database,
        "customer.subscription.updated",
        _subscription(student, status="canceled"),
    )

    tier, status, _, _, period_end = await _account(database, student)
    assert (tier, status) == (Tier.MAX, SubscriptionStatus.INSTITUTIONAL)
    assert period_end == await _paid_through(database, seat_id)
    assert (await _reasons(database, student))[-1] is TransitionReason.SEAT_RESUMED


async def test_a_period_end_is_read_from_the_subscription_item(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """The pinned API version reports the period on each item, not on the subscription; a
    payload in that shape must still record when the paid period ends."""
    period_end = int(time.time()) + 30 * 86_400
    obj = _subscription(student)
    del obj["current_period_end"]
    obj["items"]["data"][0]["current_period_end"] = period_end

    await _deliver(billing_app, api, database, "customer.subscription.created", obj)

    tier, status, _, _, stored = await _account(database, student)
    assert (tier, status) == (Tier.PLUS, SubscriptionStatus.ACTIVE)
    assert stored == datetime.fromtimestamp(period_end, tz=UTC)


async def test_a_plan_bought_while_on_a_seat_renews_on_its_own_date(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """The seat runs for most of a year and the plan is monthly. What the student reads is
    when their own card is charged next, not when the seat behind the plan ends."""
    _, keys = await _institution(database)
    seat_id = await _on_seat(database, student, keys[0])
    period_end = int(time.time()) + 30 * 86_400
    assert await _paid_through(database, seat_id) > datetime.fromtimestamp(period_end, tz=UTC)

    await _deliver(
        billing_app,
        api,
        database,
        "customer.subscription.created",
        _subscription(student, period_end=period_end),
    )

    _, status, _, _, stored = await _account(database, student)
    assert status is SubscriptionStatus.ACTIVE
    assert stored == datetime.fromtimestamp(period_end, tz=UTC)


# ------------------------------------------------------------- the fallback's webhooks ---


def _gateway_of(app: FastAPI) -> Any:
    return getattr(app.state, BILLING_STATE).gateway


async def test_a_completed_fallback_setup_adopts_the_saved_card(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """The card the student saved for the fallback becomes their default, which is what the
    off-session charge reads when their seat ends."""
    adopted: list[str] = []

    async def adopt_setup(setup_intent_id: str) -> bool:
        adopted.append(setup_intent_id)
        return True

    _gateway_of(billing_app).adopt_setup = adopt_setup
    session = checkout_object(student, purpose=PURPOSE_SEAT_FALLBACK)
    session |= {"mode": "setup", "setup_intent": "seti_fallback_1"}

    await _deliver(billing_app, api, database, "checkout.session.completed", session)

    assert adopted == ["seti_fallback_1"]


async def test_a_setup_stripe_could_not_adopt_is_retried_rather_than_dropped(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """A consent with no card behind it would pause the seat the student asked to keep, so
    a Stripe failure leaves the event unprocessed — with the reason on its row — for the
    retry and the sweeper."""

    async def adopt_setup(setup_intent_id: str) -> bool:
        raise ProcessorUnavailableError("APIConnectionError")

    _gateway_of(billing_app).adopt_setup = adopt_setup
    session = checkout_object(student, purpose=PURPOSE_SEAT_FALLBACK)
    session |= {"mode": "setup", "setup_intent": "seti_fallback_1"}
    payload = envelope("checkout.session.completed", session)
    await post(api, payload, stripe_signature(payload))
    event_id = json.loads(payload)["id"]

    with pytest.raises(ProcessorUnavailableError):
        await _run(billing_app, database, event_id)

    async with database.session() as db:
        stored = await db.get(StripeEvent, event_id)
        assert stored is not None
        assert stored.processed_at is None
        assert stored.last_error is not None
        assert stored.last_error.startswith("ProcessorUnavailableError")


async def _charge(database: Database, seat_id: uuid.UUID, state: SeatFallbackState) -> uuid.UUID:
    """A fallback charge row for the seat's term, as the sweep writes it before asking."""
    paid_through = await _paid_through(database, seat_id)
    charge_id = uuid.uuid4()
    async with database.session() as session:
        session.add(
            SeatFallbackCharge(
                id=charge_id,
                seat_id=seat_id,
                paid_through=paid_through,
                state=state,
                idempotency_key=f"eulen-seat-fallback:{charge_id}",
                price_id=PLUS_MONTHLY,
                started_at=datetime.now(UTC),
            )
        )
    return charge_id


def _fallback_subscription(student: uuid.UUID, charge_id: uuid.UUID) -> dict[str, Any]:
    obj = _subscription(student, subscription_id="sub_fallback_1")
    obj["metadata"] = {
        METADATA_USER_ID: str(student),
        METADATA_PURPOSE: PURPOSE_SEAT_FALLBACK,
        METADATA_SEAT_FALLBACK: str(charge_id),
    }
    return obj


async def _settled(database: Database, charge_id: uuid.UUID) -> SeatFallbackCharge:
    async with database.session() as session:
        charge = await session.get(SeatFallbackCharge, charge_id)
        assert charge is not None
        session.expunge(charge)
        return charge


async def test_a_fallback_subscription_settles_its_pending_charge(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """The sweep that started the charge never heard back; Stripe's own event for the
    subscription it created settles the row and moves the student onto it — recorded as the
    fallback they consented to, not as a checkout (§32.101)."""
    _, keys = await _institution(database)
    seat_id = await _on_seat(database, student, keys[0])
    # A fallback is only ever started for a seat that has ended.
    await _expire(database, seat_id)
    charge_id = await _charge(database, seat_id, SeatFallbackState.PENDING)

    await _deliver(
        billing_app,
        api,
        database,
        "customer.subscription.created",
        _fallback_subscription(student, charge_id),
    )

    charge = await _settled(database, charge_id)
    assert charge.state is SeatFallbackState.CHARGED
    assert charge.stripe_subscription_id == "sub_fallback_1"
    assert charge.settled_at is not None
    tier, status, _, subscription_id, _ = await _account(database, student)
    assert (tier, status, subscription_id) == (
        Tier.PLUS,
        SubscriptionStatus.ACTIVE,
        "sub_fallback_1",
    )
    assert (await _reasons(database, student))[-1] is TransitionReason.SEAT_FALLBACK


async def test_an_abandoned_charge_stripe_completed_is_adopted(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """Stripe stayed unreachable for the whole retry window, the charge was abandoned and the
    seat paused — but Stripe had in fact created the subscription. Its event marks the row
    charged and puts the student on the plan they are paying for, so the record never says
    a student was not charged when they were."""
    _, keys = await _institution(database)
    seat_id = await _on_seat(database, student, keys[0])
    async with database.session() as session:
        await pause(session, student, reason=TransitionReason.SEAT_LAPSED, at=datetime.now(UTC))
    charge_id = await _charge(database, seat_id, SeatFallbackState.ABANDONED)

    await _deliver(
        billing_app,
        api,
        database,
        "customer.subscription.created",
        _fallback_subscription(student, charge_id),
    )

    charge = await _settled(database, charge_id)
    assert charge.state is SeatFallbackState.CHARGED
    assert charge.stripe_subscription_id == "sub_fallback_1"
    tier, status, _, _, _ = await _account(database, student)
    assert (tier, status) == (Tier.PLUS, SubscriptionStatus.ACTIVE)
    assert (await _reasons(database, student))[-1] is TransitionReason.SEAT_FALLBACK


async def test_a_fallback_never_replaces_a_plan_the_student_pays_for(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """The student bought a plan of their own after their seat ended, and the fallback's own
    event arrives late. Its creation must not supersede that plan on the account's one row —
    which is how both used to bill with only the fallback recorded. The charge is settled,
    and the seat sweep ends the fallback at its period end."""
    _, keys = await _institution(database)
    seat_id = await _on_seat(database, student, keys[0])
    await _expire(database, seat_id)
    charge_id = await _charge(database, seat_id, SeatFallbackState.ABANDONED)
    async with database.session() as session:
        await transition(
            session,
            student,
            tier=Tier.PLUS,
            status=SubscriptionStatus.ACTIVE,
            reason=TransitionReason.CHECKOUT,
            at=datetime.now(UTC),
            stripe_customer_id="cus_test_1",
            stripe_subscription_id="sub_own",
        )

    await _deliver(
        billing_app,
        api,
        database,
        "customer.subscription.created",
        _fallback_subscription(student, charge_id),
    )

    charge = await _settled(database, charge_id)
    assert charge.state is SeatFallbackState.CHARGED
    _, status, _, subscription_id, _ = await _account(database, student)
    assert (status, subscription_id) == (SubscriptionStatus.ACTIVE, "sub_own")


async def test_a_fallback_never_replaces_a_seat_still_paid_for(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """The seat was renewed while the charge was in flight. The seat is still paid for, so
    the fallback is settled and left for the sweep to end, and the student stays on it."""
    _, keys = await _institution(database)
    seat_id = await _on_seat(database, student, keys[0])
    charge_id = await _charge(database, seat_id, SeatFallbackState.PENDING)

    await _deliver(
        billing_app,
        api,
        database,
        "customer.subscription.created",
        _fallback_subscription(student, charge_id),
    )

    assert (await _settled(database, charge_id)).state is SeatFallbackState.CHARGED
    _, status, _, subscription_id, _ = await _account(database, student)
    assert (status, subscription_id) == (SubscriptionStatus.INSTITUTIONAL, None)


async def test_a_refused_charge_stripe_reports_live_is_adopted(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """If Stripe says the fallback subscription is live and paid, the student was charged,
    whatever an attempt was told — and only a charged row is ever ended when it becomes
    redundant, so a refused one left as it was could bill on unseen."""
    _, keys = await _institution(database)
    seat_id = await _on_seat(database, student, keys[0])
    await _expire(database, seat_id)
    async with database.session() as session:
        await pause(session, student, reason=TransitionReason.SEAT_LAPSED, at=datetime.now(UTC))
    charge_id = await _charge(database, seat_id, SeatFallbackState.REFUSED)

    await _deliver(
        billing_app,
        api,
        database,
        "customer.subscription.created",
        _fallback_subscription(student, charge_id),
    )

    assert (await _settled(database, charge_id)).state is SeatFallbackState.CHARGED
    assert (await _account(database, student))[1] is SubscriptionStatus.ACTIVE
