"""`POST /webhooks/stripe`, and the events it turns into entitlement state (§19.2).

Three properties from §19.2 are asserted, and each has a specific failure it prevents:

- **Verify first.** An unverified webhook is an unauthenticated write to entitlement
  state. The signature is real — `stripe.Webhook.construct_event` over the raw bytes,
  against a secret the suite supplies — so this path is exercised rather than stubbed.
- **Persist before acknowledging.** Assigning storage to the worker would lose an event
  outright if Redis were unavailable at the moment of receipt.
- **Store and acknowledge an unknown type.** Refusing an unrecognised type converts a
  delivery into an infinite retry.

The Stripe **API key** is deliberately absent, so nothing here can reach the processor
(§29.3): payloads are recorded fixtures in Stripe's published envelope shape.
"""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI
from sqlalchemy import select

from eulen.accounts.dependencies import STATE_ATTRIBUTE, AccountsRuntime
from eulen.accounts.metering import OverageBalance
from eulen.accounts.subscriptions import (
    Subscription,
    SubscriptionStatus,
    Tier,
    TransitionReason,
    resolve,
    transition,
)
from eulen.analytics.models import AccountErasure
from eulen.billing.factories import build_stripe_gateway
from eulen.billing.jobs import (
    CONTEXT_BILLING,
    SWEEP_STRIPE_EVENTS,
    process_stripe_event,
    sweep_stripe_events,
)
from eulen.billing.models import OveragePurchase, StripeEvent
from eulen.billing.runtime import STATE_ATTRIBUTE as BILLING_STATE
from eulen.billing.runtime import BillingRuntime
from eulen.billing.service import EventProcessor, OverageRate
from eulen.billing.stripe_gateway import SettledCharge
from eulen.data.engine import Database
from eulen.data.scheduling import DueWork
from eulen.security.jobs import CONTEXT_DATABASE
from tests.conftest import StubIdentityProvider, bearer, stripe_signature

pytestmark = pytest.mark.usefixtures("api_app")

PLUS_MONTHLY = "price_plus_month_test"


def envelope(event_type: str, obj: dict[str, Any], event_id: str | None = None) -> bytes:
    """A Stripe event in its published envelope shape.

    Built rather than captured, because what the receiver actually depends on is a small,
    stable part of the contract — `id`, `type`, `created`, `data.object` — and a captured
    fixture would carry a hundred fields none of this code reads.
    """
    return json.dumps(
        {
            "id": event_id or f"evt_{uuid.uuid4().hex}",
            "object": "event",
            "type": event_type,
            "created": int(time.time()),
            "api_version": "2024-06-20",
            "data": {"object": obj},
        }
    ).encode("utf-8")


def checkout_object(
    user_id: uuid.UUID,
    *,
    purpose: str = "subscription",
    tier: str = "plus",
    amount_total: int | None = None,
    session_id: str = "cs_test_1",
) -> dict[str, Any]:
    metadata = {"eulen_user_id": str(user_id), "eulen_purpose": purpose}
    if purpose == "subscription":
        metadata |= {"eulen_tier": tier, "eulen_interval": "year"}
    obj: dict[str, Any] = {
        "id": session_id,
        "object": "checkout.session",
        "customer": "cus_test_1",
        "client_reference_id": str(user_id),
        "metadata": metadata,
    }
    if amount_total is not None:
        obj["amount_total"] = amount_total
    if purpose == "overage":
        # A card payment: paid when the session completes, in the rate's currency, through
        # one payment intent a later refund or dispute names.
        obj |= {"payment_status": "paid", "currency": "usd", "payment_intent": f"pi_{session_id}"}
    return obj


NET_RATIO = Decimal("0.941")
"""The share of a charge that reached Eulen after Stripe's fee, as the recorded settlement
reports it — a 5.9% fee, so a grant visibly differs from the gross amount."""


async def settled(payment_intent_id: str) -> SettledCharge:
    """Stripe's settlement of a paid charge, as `StripeGateway.settled_charge` reads it."""
    return SettledCharge(charge_id=f"ch_{payment_intent_id}", net_ratio=NET_RATIO)


def subscription_object(
    user_id: uuid.UUID, *, status: str = "active", price_id: str = PLUS_MONTHLY
) -> dict[str, Any]:
    return {
        "id": "sub_test_1",
        "object": "subscription",
        "customer": "cus_test_1",
        "status": status,
        "current_period_end": int(time.time()) + 86_400,
        "metadata": {"eulen_user_id": str(user_id)},
        "items": {"data": [{"price": {"id": price_id}}]},
    }


async def post(api: httpx2.AsyncClient, payload: bytes, signature: str | None = None) -> Any:
    headers = {"Content-Type": "application/json"}
    if signature is not None:
        headers["Stripe-Signature"] = signature
    return await api.post("/webhooks/stripe", content=payload, headers=headers)


@pytest.fixture
def billing_app(api_app: FastAPI) -> FastAPI:
    """The application with a price catalogue, so subscription events resolve a plan.

    The gateway keeps no API key: resolving a plan reads the *configured* price ids,
    which is a local lookup, so the whole webhook path runs without Stripe being
    reachable.
    """
    accounts = getattr(api_app.state, STATE_ATTRIBUTE)
    assert isinstance(accounts, AccountsRuntime)
    settings = accounts.settings.model_copy(update={"stripe_price_plus_month": PLUS_MONTHLY})

    runtime = getattr(api_app.state, BILLING_STATE)
    assert isinstance(runtime, BillingRuntime)
    gateway = build_stripe_gateway(settings, api_app.state.redis)
    # The settlement a paid charge reports, recorded: the gateway holds no API key (§29.3).
    gateway.settled_charge = settled  # type: ignore[method-assign]
    setattr(
        api_app.state,
        BILLING_STATE,
        replace(
            runtime,
            gateway=gateway,
            processor=EventProcessor(
                gateway,
                OverageRate(credit_cost_usd=Decimal("0.001"), multiplier=Decimal("1.4")),
                # The app's own movement ledger, as `main.py` wires it: a grant is queued
                # in the event's transaction and landed by that same ledger's apply, so a
                # processor built with anything else would not be the production path.
                accounts.credits.movements,
            ),
            queue=None,
        ),
    )
    return api_app


@pytest.fixture
async def student(api: httpx2.AsyncClient, identity: StubIdentityProvider) -> uuid.UUID:
    """An account created the way every account is: by its first authenticated request.

    The subject is the test's own — §6.4's per-principal limiter counts in a one-minute
    Redis window that outlives the test's database, and this module, its edges and the
    identity matrix all authenticate through this fixture with one token. A single shared
    subject pours every request in all three into one window, so a targeted selection
    (which runs them back to back rather than spread across a fifty-minute gate) starts
    answering `429` from the suite's own limiter. The rule is `chat/test_routes.py`'s.
    """
    identity.issue("student-token", subject=f"student-token-{uuid.uuid4().hex}")
    response = await api.get("/v1/me", headers=bearer("student-token"))
    assert response.status_code == 200
    return uuid.UUID(response.json()["id"])


async def _run(app: FastAPI, database: Database, event_id: str) -> bool:
    runtime = getattr(app.state, BILLING_STATE)
    return await process_stripe_event(
        {CONTEXT_BILLING: runtime, CONTEXT_DATABASE: database}, event_id
    )


# ------------------------------------------------------------------ the receiver ---


async def test_a_verified_event_is_persisted_and_acknowledged(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """§19.2's ordering: verify → persist synchronously → 200 → dispatch."""
    payload = envelope("customer.subscription.created", subscription_object(student))
    response = await post(api, payload, stripe_signature(payload))

    assert response.status_code == 200

    async with database.session() as session:
        stored = (await session.execute(select(StripeEvent))).scalars().all()
    assert len(stored) == 1
    assert stored[0].event_type == "customer.subscription.created"
    assert stored[0].processed_at is None  # the row is the queue


async def test_the_raw_envelope_is_kept_whole(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """Reprocessing after a bug fix has to reprocess what actually happened, rather than
    what a parser at the time understood of it."""
    payload = envelope("customer.subscription.created", subscription_object(student))
    await post(api, payload, stripe_signature(payload))

    async with database.session() as session:
        stored = (await session.execute(select(StripeEvent))).scalars().one()
    assert stored.payload == json.loads(payload)


async def test_an_unsigned_request_is_refused_and_stores_nothing(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    payload = envelope("customer.subscription.created", subscription_object(student))
    response = await post(api, payload)

    assert response.status_code == 400
    async with database.session() as session:
        assert (await session.execute(select(StripeEvent))).scalars().all() == []


async def test_a_forged_signature_is_refused(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """An unverified webhook is an unauthenticated write to entitlement state (§19.2)."""
    payload = envelope("customer.subscription.created", subscription_object(student))
    response = await post(api, payload, stripe_signature(payload, secret="whsec_wrong"))

    assert response.status_code == 400
    async with database.session() as session:
        assert (await session.execute(select(StripeEvent))).scalars().all() == []


async def test_a_body_altered_after_signing_is_refused(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """The signature is over the **raw bytes**, so editing the plan a payload names
    invalidates it — which is the property that makes the receiver safe to trust at all.

    A verification that re-serialised the parsed body before hashing would accept this,
    which is why §19.2 specifies the raw bytes rather than the object.
    """
    honest = envelope("customer.subscription.created", subscription_object(student))
    signature = stripe_signature(honest)
    tampered = honest.replace(PLUS_MONTHLY.encode(), b"price_pro_year_test")
    assert tampered != honest

    response = await post(api, tampered, signature)

    assert response.status_code == 400
    async with database.session() as session:
        assert (await session.execute(select(StripeEvent))).scalars().all() == []


async def test_a_replayed_signature_outside_the_tolerance_is_refused(
    billing_app: FastAPI, api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """Stripe retries with a fresh signature, so a stale one is not a retry — it is a
    captured request being replayed."""
    payload = envelope("customer.subscription.created", subscription_object(student))
    stale = stripe_signature(payload, timestamp=int(time.time()) - 3600)

    assert (await post(api, payload, stale)).status_code == 400


async def test_a_redelivered_event_is_acknowledged_and_stored_once(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """§19.2: idempotency is keyed on the Stripe event id, and at-least-once delivery is
    assumed. Telling Stripe anything other than "received" would make it keep trying."""
    payload = envelope(
        "customer.subscription.created", subscription_object(student), event_id="evt_fixed"
    )
    first = await post(api, payload, stripe_signature(payload))
    second = await post(api, payload, stripe_signature(payload))

    assert (first.status_code, second.status_code) == (200, 200)
    async with database.session() as session:
        stored = (await session.execute(select(StripeEvent))).scalars().all()
    assert len(stored) == 1


async def test_an_unknown_event_type_is_stored_and_acknowledged(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """§19.2: refusing an unrecognised type converts a delivery into an infinite retry.

    The vocabulary is Stripe's and grows without asking this backend, so a migration must
    never stand between Stripe and a `200`.
    """
    payload = envelope("radar.early_fraud_warning.created", {"id": "issfr_1"})
    response = await post(api, payload, stripe_signature(payload))

    assert response.status_code == 200
    async with database.session() as session:
        stored = (await session.execute(select(StripeEvent))).scalars().one()
    assert stored.event_type == "radar.early_fraud_warning.created"


async def test_processing_an_unknown_type_marks_it_done_without_acting(
    billing_app: FastAPI,
    api: httpx2.AsyncClient,
    database: Database,
    student: uuid.UUID,
) -> None:
    payload = envelope("radar.early_fraud_warning.created", {"id": "issfr_1"})
    await post(api, payload, stripe_signature(payload))
    event_id = json.loads(payload)["id"]

    assert await _run(billing_app, database, event_id) is True

    async with database.session() as session:
        stored = await session.get(StripeEvent, event_id)
        assert stored is not None
        assert stored.processed_at is not None
        assert stored.last_error is None
        subscription = await resolve(session, student)
    assert subscription.tier is Tier.IDLE


async def test_an_event_about_an_erased_account_is_stored_without_the_person(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """A refund or a dispute can come months after the erasure, and names the payment by its
    customer, by the purchase, or by the account's own id."""
    customer, payment = f"cus_{uuid.uuid4().hex}", f"pi_{uuid.uuid4().hex}"
    async with database.session() as session:
        session.add(
            Subscription(
                user_id=student,
                tier=Tier.PLUS,
                status=SubscriptionStatus.ACTIVE,
                stripe_customer_id=customer,
            )
        )
        session.add(
            OveragePurchase(
                user_id=student,
                stripe_checkout_session_id=f"cs_{uuid.uuid4().hex}",
                stripe_payment_intent_id=payment,
                credits_granted=Decimal(1),
                granted_at=datetime.now(UTC),
            )
        )

    async def stored(about: dict[str, Any]) -> dict[str, Any]:
        details = {"email": "person@example.com", "name": "Lina"}
        payload = envelope(
            "charge.refunded",
            {"object": "charge", "amount": 900, "billing_details": details, **about},
        )
        assert (await post(api, payload, stripe_signature(payload))).status_code == 200
        async with database.session() as session:
            event = await session.get(StripeEvent, json.loads(payload)["id"])
            assert event is not None
            return dict(event.payload["data"]["object"])

    names = (
        {"customer": customer},
        {"payment_intent": payment},
        {"metadata": {"eulen_user_id": str(student)}},
    )
    for about in names:
        assert "billing_details" in await stored(about)

    async with database.session() as session:
        session.add(
            AccountErasure(
                subject_user_id=student,
                operator="ops@aimware.test",
                reason="Request E-7",
                rows={},
                pending_objects=[],
                pending_keys=[],
            )
        )
    for about in names:
        assert await stored(about) == {"object": "charge", "amount": 900, **about}
    assert "billing_details" in await stored({"customer": "cus_someone_else"})


# ------------------------------------------------------------------- processing ---


async def test_a_subscription_event_moves_the_plan(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    payload = envelope("customer.subscription.created", subscription_object(student))
    await post(api, payload, stripe_signature(payload))
    await _run(billing_app, database, json.loads(payload)["id"])

    async with database.session() as session:
        subscription = await resolve(session, student)
    assert subscription.tier is Tier.PLUS
    assert subscription.status is SubscriptionStatus.ACTIVE
    assert subscription.stripe_subscription_id == "sub_test_1"


async def test_processing_twice_produces_one_effect(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """The fast path and the sweeper can reach the same event, so this is not
    hypothetical."""
    payload = envelope("customer.subscription.created", subscription_object(student))
    await post(api, payload, stripe_signature(payload))
    event_id = json.loads(payload)["id"]

    assert await _run(billing_app, database, event_id) is True
    assert await _run(billing_app, database, event_id) is False

    async with database.session() as session:
        subscriptions = (await session.execute(select(Subscription))).scalars().all()
    assert len(subscriptions) == 1


async def test_a_terminal_status_pauses_rather_than_downgrades(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """§19.5: the tier is kept and the status moves, so a resume is exact."""
    started = envelope("customer.subscription.created", subscription_object(student))
    await post(api, started, stripe_signature(started))
    await _run(billing_app, database, json.loads(started)["id"])

    ended = envelope(
        "customer.subscription.updated", subscription_object(student, status="canceled")
    )
    await post(api, ended, stripe_signature(ended))
    await _run(billing_app, database, json.loads(ended)["id"])

    async with database.session() as session:
        subscription = await resolve(session, student)
    assert subscription.status is SubscriptionStatus.PAUSED
    assert subscription.tier is Tier.PLUS


async def test_a_failed_invoice_moves_to_past_due_not_paused(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """Stripe keeps retrying, and §19.5's pause is for a payment that finally gave up.
    Pausing here would cut a student off during a retry window their card may well
    clear in."""
    started = envelope("customer.subscription.created", subscription_object(student))
    await post(api, started, stripe_signature(started))
    await _run(billing_app, database, json.loads(started)["id"])

    failed = envelope(
        "invoice.payment_failed",
        # Stripe's own invoice shape: the subscription's metadata arrives as a snapshot under
        # `parent.subscription_details`, never on the invoice's own `metadata`.
        {
            "id": "in_1",
            "customer": "cus_test_1",
            "metadata": {},
            "parent": {
                "type": "subscription_details",
                "subscription_details": {"metadata": {"eulen_user_id": str(student)}},
            },
        },
    )
    await post(api, failed, stripe_signature(failed))
    await _run(billing_app, database, json.loads(failed)["id"])

    async with database.session() as session:
        subscription = await resolve(session, student)
    assert subscription.status is SubscriptionStatus.PAST_DUE
    assert subscription.tier is Tier.PLUS


# ------------------------------------------- an institutional seat (§19.6) ---


async def _seat_holder(database: Database, student: uuid.UUID) -> None:
    """Put the account on an institutional seat, as a redemption would."""
    async with database.session() as session:
        await transition(
            session,
            student,
            tier=Tier.PLUS,
            status=SubscriptionStatus.INSTITUTIONAL,
            reason=TransitionReason.SEAT_REDEEMED,
            at=datetime.now(UTC),
        )


async def test_a_cancellation_does_not_end_an_institutional_seat(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """A seat is paid for by the institution, so a subscription of the student's own
    ending says nothing about it.

    The identifier this event names can still be on the row — a redemption clears it now,
    but rows written before that did exist, and Stripe can send a deletion for a card
    subscription that ended before the seat ever started. Pausing on it would end a seat
    the institution is still paying for, which is the student losing access for something
    they had nothing to do with.
    """
    await _seat_holder(database, student)
    ended = envelope(
        "customer.subscription.deleted", subscription_object(student, status="canceled")
    )
    await post(api, ended, stripe_signature(ended))
    await _run(billing_app, database, json.loads(ended)["id"])

    async with database.session() as session:
        subscription = await resolve(session, student)
    assert subscription.status is SubscriptionStatus.INSTITUTIONAL
    assert subscription.tier is Tier.PLUS
    # And the dead subscription is not adopted onto the seat's row: recording it would make
    # the next event about it look like an event about this account's plan.
    assert subscription.stripe_subscription_id is None


async def test_an_update_does_not_move_an_institutional_plan(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """A renewal, a failed charge or a cancellation of the student's *own* subscription
    has nothing to move while the institution is paying (§19.6).

    Without this guard the account would leave the seat on the next `past_due`, and a
    seat that stops being a plan while its seat row still says `redeemed` is a seat the
    institution paid for and nobody holds.
    """
    await _seat_holder(database, student)
    charged = envelope(
        "customer.subscription.updated", subscription_object(student, status="past_due")
    )
    await post(api, charged, stripe_signature(charged))
    await _run(billing_app, database, json.loads(charged)["id"])

    async with database.session() as session:
        subscription = await resolve(session, student)
    assert subscription.status is SubscriptionStatus.INSTITUTIONAL
    assert subscription.stripe_subscription_id is None


async def test_a_new_subscription_may_take_a_seat_holder_onto_a_personal_plan(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """The one case the guard lets through, and the reason it is not a blanket refusal.

    §19.6 keeps a seat holder's billing surface identical to everyone else's so a personal
    plan is available as a standing fallback — the founder-decided direction, and a
    creation is the only event that can express it. A renewal or a cancellation of the same
    subscription may not, which is what the two tests above pin.
    """
    await _seat_holder(database, student)
    bought = envelope("customer.subscription.created", subscription_object(student))
    await post(api, bought, stripe_signature(bought))
    await _run(billing_app, database, json.loads(bought)["id"])

    async with database.session() as session:
        subscription = await resolve(session, student)
    assert subscription.status is SubscriptionStatus.ACTIVE
    assert subscription.stripe_subscription_id == "sub_test_1"


# --------------------------------------------------------------------- overage ---


async def test_an_overage_purchase_grants_credits_at_the_configured_rate(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """§18.7: the grant is what Stripe settled after its fee, divided by the overage rate.

    Nothing in this backend holds a "credits per pack" constant — a $5.00 charge that
    settled $4.705 at $0.0014 per credit is 3,360.714285 credits, and changing the pack is
    a Stripe dashboard edit.
    """
    payload = envelope(
        "checkout.session.completed",
        checkout_object(student, purpose="overage", amount_total=500),
    )
    await post(api, payload, stripe_signature(payload))
    await _run(billing_app, database, json.loads(payload)["id"])

    async with database.session() as session:
        balance = (
            (await session.execute(select(OverageBalance).where(OverageBalance.user_id == student)))
            .scalars()
            .one()
        )
    assert str(balance.balance) == "3360.714285"


async def test_a_redelivered_overage_purchase_grants_once(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """The unique constraint on the Checkout session id is what makes this safe under
    Stripe's at-least-once delivery — a check would race, a constraint cannot."""
    payload = envelope(
        "checkout.session.completed",
        checkout_object(student, purpose="overage", amount_total=500),
        event_id="evt_overage",
    )
    await post(api, payload, stripe_signature(payload))
    event_id = json.loads(payload)["id"]

    await _run(billing_app, database, event_id)
    # A second delivery of the same purchase under a different event id — which is what a
    # replay through the sweeper after a partial failure would look like.
    async with database.session() as session:
        stored = await session.get(StripeEvent, event_id)
        assert stored is not None
        stored.processed_at = None
    await _run(billing_app, database, event_id)

    async with database.session() as session:
        balance = (
            (await session.execute(select(OverageBalance).where(OverageBalance.user_id == student)))
            .scalars()
            .one()
        )
    assert str(balance.balance) == "3360.714285"


# -------------------------------------------------------------------- the sweeper ---


async def test_the_sweeper_processes_what_a_dispatch_missed(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """§19.2's ordering is only safe because something eventually collects what a dispatch
    dropped. The webhook's queue is `None` in this application, so nothing was
    dispatched — exactly the state a Redis outage produces."""
    payload = envelope("customer.subscription.created", subscription_object(student))
    await post(api, payload, stripe_signature(payload))

    runtime = getattr(billing_app.state, BILLING_STATE)
    processed = await sweep_stripe_events({CONTEXT_BILLING: runtime, CONTEXT_DATABASE: database})

    assert processed == 1
    async with database.session() as session:
        subscription = await resolve(session, student)
    assert subscription.tier is Tier.PLUS


async def test_the_sweeper_schedules_its_own_successor(
    billing_app: FastAPI, database: Database
) -> None:
    """Scheduled before any work is done, on the same reasoning §5.1's list refresh
    records: the dispatcher deletes a `due_work` row once it has enqueued it, so a job
    that scheduled its next run at the end would lose the schedule entirely on a failure
    that exhausted ARQ's retries."""

    runtime = getattr(billing_app.state, BILLING_STATE)
    await sweep_stripe_events({CONTEXT_BILLING: runtime, CONTEXT_DATABASE: database})

    async with database.session() as session:
        rows = (
            (await session.execute(select(DueWork).where(DueWork.kind == SWEEP_STRIPE_EVENTS)))
            .scalars()
            .all()
        )
    assert len(rows) == 1
    assert rows[0].next_run_at > datetime.now(UTC)
