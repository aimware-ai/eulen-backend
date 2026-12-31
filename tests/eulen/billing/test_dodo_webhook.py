"""`POST /webhooks/dodo`, and Dodo Payments' events reaching entitlement state (§19.1, §19.2).

`test_webhook.py` asserts what each stored event does; that is the same whoever sent it and
is not repeated. What is asserted here is the part that differs: a delivery signed the way
Dodo signs one is verified, stored in the vocabulary the processor reads, and applied — a
plan started, paused and started again, overage granted from what settled and taken back for
a refund — and that only the processor in use is answered at all.

The signature is real (Standard Webhooks' own library, over the raw bytes), and so is the
signature over the account a delivery names. The Dodo **API key** is absent, so nothing here
can reach the processor (§29.3): the two reads an event needs are answered by a recorded
payment.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast

import dodopayments
import httpx2
import pytest
from fastapi import FastAPI
from sqlalchemy import select
from standardwebhooks import Webhook

from eulen.accounts.dependencies import STATE_ATTRIBUTE, AccountsRuntime
from eulen.accounts.metering import OverageBalance
from eulen.accounts.models import User
from eulen.accounts.subscriptions import SubscriptionStatus, Tier, resolve
from eulen.billing import dodo_gateway
from eulen.billing.dodo_gateway import METADATA_SIGNATURE, DodoGateway
from eulen.billing.factories import build_dodo_gateway
from eulen.billing.models import StripeEvent
from eulen.billing.runtime import STATE_ATTRIBUTE as BILLING_STATE
from eulen.billing.runtime import BillingRuntime
from eulen.billing.service import ChargeNotSettledError, EventProcessor, OverageRate
from eulen.data.engine import Database
from tests.conftest import stripe_signature
from tests.eulen.billing.test_webhook import _run, envelope, student, subscription_object

pytestmark = pytest.mark.usefixtures("api_app")

__all__ = ["student"]  # a fixture this module requests

WEBHOOK_KEY = "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw"
METADATA_SECRET = "the-suite's-metadata-signing-secret"
PLUS_MONTHLY = "pdt_plus_month_test"
CUSTOMER = "cus_dodo_test_1"
SUBSCRIPTION = "sub_dodo_test_1"
STARTED = datetime(2026, 12, 31, 10, 0, 0, tzinfo=UTC)


class RecordedPayments:
    """`client.payments`, answering every read with one recorded payment."""

    def __init__(self) -> None:
        self.payment = SimpleNamespace(
            payment_id="pay_overage_1",
            total_amount=1200,
            currency="USD",
            settlement_amount=1200,
            settlement_currency="USD",
            settlement_tax=200,
            settlement_fee=95,
            refunds=[],
        )

    async def retrieve(self, _payment_id: str) -> Any:
        return self.payment


@pytest.fixture
def payments() -> RecordedPayments:
    return RecordedPayments()


@pytest.fixture
def dodo_app(api_app: FastAPI, payments: RecordedPayments) -> FastAPI:
    """The application with Dodo Payments as the processor in use, built as `main.py` builds
    it from the settings a deployment on `BILLING_PROVIDER=dodo` carries."""
    accounts = getattr(api_app.state, STATE_ATTRIBUTE)
    assert isinstance(accounts, AccountsRuntime)
    settings = accounts.settings.model_copy(
        update={
            "billing_provider": "dodo",
            "dodo_payments_webhook_key": WEBHOOK_KEY,
            "dodo_payments_metadata_secrets": METADATA_SECRET,
            "dodo_product_plus_month": PLUS_MONTHLY,
        }
    )
    runtime = getattr(api_app.state, BILLING_STATE)
    assert isinstance(runtime, BillingRuntime)
    gateway = build_dodo_gateway(settings, api_app.state.redis)
    # The payment Dodo would return, recorded: the gateway holds no API key (§29.3).
    gateway._client = cast(dodopayments.AsyncDodoPayments, SimpleNamespace(payments=payments))
    setattr(
        api_app.state,
        BILLING_STATE,
        replace(
            runtime,
            gateway=gateway,
            processor=EventProcessor(
                gateway,
                OverageRate(credit_cost_usd=Decimal("0.001"), multiplier=Decimal("1.4")),
                accounts.credits.movements,
            ),
            queue=None,
        ),
    )
    return api_app


def signed(user_id: uuid.UUID, purpose: str) -> dict[str, str]:
    """The metadata a checkout Eulen opened carries: the account, the purpose, and Eulen's
    signature over both."""
    metadata = {"eulen_user_id": str(user_id), "eulen_purpose": purpose}
    return {
        **metadata,
        METADATA_SIGNATURE: dodo_gateway._signature(METADATA_SECRET, metadata),
    }


def subscription(
    user_id: uuid.UUID, status: str = "active", *, metadata: dict[str, str] | None = None
) -> dict[str, Any]:
    return {
        "payload_type": "Subscription",
        "subscription_id": SUBSCRIPTION,
        "product_id": PLUS_MONTHLY,
        "status": status,
        "customer": {"customer_id": CUSTOMER, "email": "person@example.com", "name": "Lina"},
        "metadata": signed(user_id, "subscription") if metadata is None else metadata,
        "next_billing_date": "2027-01-31T10:00:00Z",
        "cancel_at_next_billing_date": False,
    }


async def deliver(
    api: httpx2.AsyncClient,
    event_type: str,
    data: dict[str, Any],
    *,
    after: int = 0,
    key: str = WEBHOOK_KEY,
    delivery_id: str | None = None,
) -> tuple[Any, str]:
    """Post one delivery as Dodo signs it, said to have happened `after` seconds into the
    subscription; answers the response and the delivery's id, which is the event's."""
    payload = json.dumps(
        {
            "business_id": "bus_test",
            "type": event_type,
            "timestamp": (STARTED + timedelta(seconds=after)).isoformat(),
            "data": data,
        }
    )
    event_id = delivery_id or f"msg_{uuid.uuid4().hex}"
    stamp = datetime.now(UTC)
    response = await api.post(
        DodoGateway.WEBHOOK_PATH,
        content=payload.encode(),
        headers={
            "Content-Type": "application/json",
            "webhook-id": event_id,
            "webhook-timestamp": str(int(stamp.timestamp())),
            "webhook-signature": Webhook(key).sign(event_id, stamp, payload),
        },
    )
    return response, event_id


async def applied(
    app: FastAPI,
    api: httpx2.AsyncClient,
    database: Database,
    event_type: str,
    data: dict[str, Any],
    *,
    after: int = 0,
) -> str:
    """Deliver an event and process it, as the worker would."""
    response, event_id = await deliver(api, event_type, data, after=after)
    assert response.status_code == 200
    await _run(app, database, event_id)
    return event_id


async def _balance(database: Database, user_id: uuid.UUID) -> str:
    async with database.session() as session:
        balance = (
            (await session.execute(select(OverageBalance).where(OverageBalance.user_id == user_id)))
            .scalars()
            .one()
        )
    return str(balance.balance)


# ------------------------------------------------------- only the processor in use ---


async def test_a_deployment_on_stripe_does_not_answer_dodos_path(
    api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """§19.1: one processor is in use. A delivery on the other's path is a `404` — this
    deployment does not take its payments and must not record one as though it did."""
    response, _ = await deliver(api, "subscription.active", subscription(student))

    assert response.status_code == 404
    async with database.session() as session:
        assert (await session.execute(select(StripeEvent))).scalars().all() == []


async def test_a_deployment_on_dodo_does_not_answer_stripes_path(
    dodo_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """The same in the other direction — a correctly signed Stripe event included, since the
    secret it was signed with may still be set."""
    payload = envelope("customer.subscription.created", subscription_object(student))
    response = await api.post(
        "/webhooks/stripe",
        content=payload,
        headers={"Stripe-Signature": stripe_signature(payload)},
    )

    assert response.status_code == 404
    async with database.session() as session:
        assert (await session.execute(select(StripeEvent))).scalars().all() == []


# ------------------------------------------------------------------- the receiver ---


async def test_a_verified_delivery_is_stored_in_the_vocabulary_the_processor_reads(
    dodo_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """§19.2's ordering holds for Dodo as for Stripe: verify, persist, `200`. The row is
    keyed by the delivery's `webhook-id`, named for what the event means here, and keeps what
    Dodo sent beside the restatement."""
    response, event_id = await deliver(api, "subscription.active", subscription(student))

    assert response.status_code == 200
    async with database.session() as session:
        stored = (await session.execute(select(StripeEvent))).scalars().one()
    assert stored.stripe_event_id == event_id
    assert stored.event_type == "customer.subscription.created"
    assert stored.processed_at is None
    assert stored.payload["data"]["object"]["id"] == SUBSCRIPTION
    assert stored.payload["dodo"]["type"] == "subscription.active"


async def test_a_delivery_signed_with_another_key_is_refused_and_stores_nothing(
    dodo_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """An unverified webhook is an unauthenticated write to entitlement state (§19.2)."""
    response, _ = await deliver(
        api,
        "subscription.active",
        subscription(student),
        key="whsec_c29tZW9uZSBlbHNlJ3Mga2V5IGFsdG9nZXRoZXI=",
    )

    assert response.status_code == 400
    async with database.session() as session:
        assert (await session.execute(select(StripeEvent))).scalars().all() == []


async def test_a_redelivery_is_acknowledged_and_stored_once(
    dodo_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """Dodo retries a delivery under the same `webhook-id`, so the primary key that refuses a
    duplicate Stripe event refuses this one."""
    first, _ = await deliver(
        api, "subscription.active", subscription(student), delivery_id="msg_fixed"
    )
    second, _ = await deliver(
        api, "subscription.active", subscription(student), delivery_id="msg_fixed"
    )

    assert (first.status_code, second.status_code) == (200, 200)
    async with database.session() as session:
        assert len((await session.execute(select(StripeEvent))).scalars().all()) == 1


# --------------------------------------------------------------------- the plan ---


async def test_an_activation_starts_the_plan_and_records_who_pays_for_it(
    dodo_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """Dodo's first event of a paid subscription is the whole of what Stripe says in two: the
    plan, and the customer and subscription the portal and every later event name."""
    await applied(dodo_app, api, database, "subscription.active", subscription(student))

    async with database.session() as session:
        plan = await resolve(session, student)
    assert plan.tier is Tier.PLUS
    assert plan.status is SubscriptionStatus.ACTIVE
    assert plan.stripe_subscription_id == SUBSCRIPTION
    assert plan.stripe_customer_id == CUSTOMER


async def test_a_plan_put_on_hold_pauses_and_starts_again_when_it_is_paid(
    dodo_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """Dodo stops renewing a subscription whose payment failed (`on_hold`) and, once it is
    paid, sends `subscription.active` again — the event that also starts a new one. §19.5:
    the tier is kept while it is paused, and the second activation, being later than what is
    on file, is applied rather than read as a stale creation."""
    await applied(dodo_app, api, database, "subscription.active", subscription(student))

    await applied(
        dodo_app, api, database, "subscription.on_hold", subscription(student, "on_hold"), after=60
    )
    async with database.session() as session:
        held = await resolve(session, student)
    assert (held.tier, held.status) == (Tier.PLUS, SubscriptionStatus.PAUSED)

    await applied(dodo_app, api, database, "subscription.active", subscription(student), after=120)
    async with database.session() as session:
        resumed = await resolve(session, student)
    assert (resumed.tier, resumed.status) == (Tier.PLUS, SubscriptionStatus.ACTIVE)


async def test_an_activation_from_before_the_hold_does_not_undo_it(
    dodo_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """Dodo's deliveries can arrive out of order. An activation older than the state on file
    is the past, not a recovery."""
    await applied(dodo_app, api, database, "subscription.active", subscription(student))
    await applied(
        dodo_app, api, database, "subscription.on_hold", subscription(student, "on_hold"), after=60
    )

    await applied(dodo_app, api, database, "subscription.active", subscription(student), after=30)

    async with database.session() as session:
        plan = await resolve(session, student)
    assert plan.status is SubscriptionStatus.PAUSED


SECOND = "sub_dodo_test_2"


async def _on_a_second_subscription_after_a_hold(
    app: FastAPI, api: httpx2.AsyncClient, database: Database, user_id: uuid.UUID
) -> None:
    """The first subscription goes on hold, and the account buys a second in its place."""
    await applied(app, api, database, "subscription.active", subscription(user_id))
    await applied(
        app, api, database, "subscription.on_hold", subscription(user_id, "on_hold"), after=60
    )
    second = subscription(user_id) | {"subscription_id": SECOND}
    await applied(app, api, database, "subscription.active", second, after=120)


async def test_a_subscription_paid_late_does_not_replace_the_plan_bought_since(
    dodo_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """Dodo reports a subscription on hold as active again when it is paid, in the event that
    also starts a new one. For a subscription the account has since replaced it is not a
    creation: the plan bought since stays, and its own later events are still the ones that
    move it — taking the old one back would leave them ignored."""
    await _on_a_second_subscription_after_a_hold(dodo_app, api, database, student)

    await applied(dodo_app, api, database, "subscription.active", subscription(student), after=180)

    async with database.session() as session:
        plan = await resolve(session, student)
    assert (plan.status, plan.stripe_subscription_id) == (SubscriptionStatus.ACTIVE, SECOND)


async def test_a_subscription_paid_late_starts_the_plan_when_nothing_else_is_in_force(
    dodo_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """The same event where the plan bought since has ended: the subscription paid late is
    then the one being paid for, and it is the plan."""
    await _on_a_second_subscription_after_a_hold(dodo_app, api, database, student)
    ended = subscription(student, "cancelled") | {"subscription_id": SECOND}
    await applied(dodo_app, api, database, "subscription.cancelled", ended, after=180)

    await applied(dodo_app, api, database, "subscription.active", subscription(student), after=240)

    async with database.session() as session:
        plan = await resolve(session, student)
    assert (plan.status, plan.stripe_subscription_id) == (
        SubscriptionStatus.ACTIVE,
        SUBSCRIPTION,
    )


async def test_an_ended_subscription_pauses_the_plan(
    dodo_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    await applied(dodo_app, api, database, "subscription.active", subscription(student))

    await applied(
        dodo_app,
        api,
        database,
        "subscription.cancelled",
        subscription(student, "cancelled"),
        after=60,
    )

    async with database.session() as session:
        plan = await resolve(session, student)
    assert (plan.tier, plan.status) == (Tier.PLUS, SubscriptionStatus.PAUSED)


async def test_a_subscription_naming_an_account_eulen_did_not_sign_moves_no_plan(
    dodo_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """Every Dodo product has a public payment link that takes metadata from its address, so
    whoever pays through one can type any account's id. Dodo signs the delivery all the same;
    what it cannot supply is Eulen's signature over the account, and without it the event is
    stored and nobody's plan moves."""
    typed = {"eulen_user_id": str(student), "eulen_purpose": "subscription"}

    event_id = await applied(
        dodo_app, api, database, "subscription.active", subscription(student, metadata=typed)
    )

    async with database.session() as session:
        stored = await session.get(StripeEvent, event_id)
        plan = await resolve(session, student)
    assert stored is not None
    assert stored.event_type == "dodo.subscription.active"
    assert stored.processed_at is not None
    assert plan.tier is Tier.IDLE


async def test_a_customer_on_file_for_one_account_is_never_recorded_for_another(
    dodo_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """The customer an event names is the one whose portal the account is then given. An
    event that names an account and a customer already on file for another — however it came
    to, a payment link filled in with somebody else's address included — moves nothing: the
    second account gets no plan and no customer, and the first keeps both."""
    await applied(dodo_app, api, database, "subscription.active", subscription(student))
    async with database.session() as session:
        other = User(email="another@example.edu.jo")
        session.add(other)
        await session.flush()
        other_id = other.id
    theirs = subscription(other_id) | {"subscription_id": SECOND}

    event_id = await applied(dodo_app, api, database, "subscription.active", theirs, after=60)

    async with database.session() as session:
        stored = await session.get(StripeEvent, event_id)
        first, second = await resolve(session, student), await resolve(session, other_id)
    assert stored is not None
    assert stored.processed_at is not None
    assert (second.tier, second.stripe_customer_id) == (Tier.IDLE, None)
    assert (first.tier, first.stripe_customer_id, first.stripe_subscription_id) == (
        Tier.PLUS,
        CUSTOMER,
        SUBSCRIPTION,
    )


# ---------------------------------------------------------------------- overage ---


def overage_payment(user_id: uuid.UUID, payments: RecordedPayments) -> dict[str, Any]:
    payment = payments.payment
    return {
        "payload_type": "Payment",
        "payment_id": payment.payment_id,
        "status": "succeeded",
        "total_amount": payment.total_amount,
        "currency": payment.currency,
        "settlement_amount": payment.settlement_amount,
        "settlement_currency": payment.settlement_currency,
        "customer": {"customer_id": CUSTOMER, "email": "person@example.com"},
        "metadata": signed(user_id, "overage"),
    }


async def test_an_overage_payment_grants_what_reached_eulen(
    dodo_app: FastAPI,
    api: httpx2.AsyncClient,
    database: Database,
    student: uuid.UUID,
    payments: RecordedPayments,
) -> None:
    """§18.7. $12.00 settled, of which Dodo — the merchant of record — keeps $2.00 of tax and
    a $0.95 fee: $9.05 at $0.0014 a credit is 6,464.285714 credits."""
    await applied(dodo_app, api, database, "payment.succeeded", overage_payment(student, payments))

    assert await _balance(database, student) == "6464.285714"


async def test_an_overage_payment_waits_for_dodo_to_post_its_fee(
    dodo_app: FastAPI,
    api: httpx2.AsyncClient,
    database: Database,
    student: uuid.UUID,
    payments: RecordedPayments,
) -> None:
    """Dodo posts a payment's fee some time after it succeeds. Until then the share that
    reached Eulen is not known, so the event stays unprocessed and is retried — and grants,
    once, when the fee is there."""
    payments.payment.settlement_fee = None
    response, event_id = await deliver(api, "payment.succeeded", overage_payment(student, payments))
    assert response.status_code == 200

    with pytest.raises(ChargeNotSettledError):
        await _run(dodo_app, database, event_id)
    async with database.session() as session:
        waiting = await session.get(StripeEvent, event_id)
        assert waiting is not None
        assert waiting.processed_at is None

    payments.payment.settlement_fee = 95
    await _run(dodo_app, database, event_id)

    assert await _balance(database, student) == "6464.285714"


async def test_a_refund_takes_back_its_share_of_the_grant(
    dodo_app: FastAPI,
    api: httpx2.AsyncClient,
    database: Database,
    student: uuid.UUID,
    payments: RecordedPayments,
) -> None:
    """A Dodo refund event states one refund; the total refunded so far is read from the
    payment. $4.00 of the $12.00 that settled is a third of the grant, rounded up in Eulen's
    favour, and the same refund delivered again takes nothing more."""
    await applied(dodo_app, api, database, "payment.succeeded", overage_payment(student, payments))
    payments.payment.refunds = [SimpleNamespace(amount=400, currency="USD", status="succeeded")]
    refund = {
        "payload_type": "Refund",
        "refund_id": "ref_1",
        "payment_id": payments.payment.payment_id,
        "amount": 400,
        "status": "succeeded",
    }

    await applied(dodo_app, api, database, "refund.succeeded", refund, after=60)
    await applied(dodo_app, api, database, "refund.succeeded", refund, after=61)

    assert await _balance(database, student) == "4309.523809"


def dispute(payments: RecordedPayments, amount: str, currency: str = "USD") -> dict[str, Any]:
    return {
        "payload_type": "Dispute",
        "dispute_id": "dsp_1",
        "payment_id": payments.payment.payment_id,
        "amount": amount,
        "currency": currency,
        "dispute_status": "dispute_opened",
    }


async def test_a_dispute_holds_its_share_and_returns_it_when_it_is_won(
    dodo_app: FastAPI,
    api: httpx2.AsyncClient,
    database: Database,
    student: uuid.UUID,
    payments: RecordedPayments,
) -> None:
    """§18.7. $6.00 of the $12.00 charged is half the grant, held while the dispute is open
    and returned when Eulen keeps the money."""
    await applied(dodo_app, api, database, "payment.succeeded", overage_payment(student, payments))
    opened = dispute(payments, "600")

    await applied(dodo_app, api, database, "dispute.opened", opened, after=60)
    held = await _balance(database, student)
    await applied(dodo_app, api, database, "dispute.won", opened, after=120)

    assert held == "3232.142857"
    assert await _balance(database, student) == "6464.285714"


@pytest.mark.parametrize(("amount", "currency"), [("12.00", "USD"), ("600", "GBP")])
async def test_a_dispute_whose_share_cannot_be_worked_out_holds_all_the_purchase_has_left(
    dodo_app: FastAPI,
    api: httpx2.AsyncClient,
    database: Database,
    student: uuid.UUID,
    payments: RecordedPayments,
    amount: str,
    currency: str,
) -> None:
    """Dodo's documentation states neither the unit nor the currency of a dispute's amount. One
    that is not a whole number of minor units, or is in neither currency of its payment, is not
    guessed at, and holding nothing would leave the credits of a payment its buyer is taking
    back free to spend: everything left is held, and a dispute that is lost keeps it."""
    await applied(dodo_app, api, database, "payment.succeeded", overage_payment(student, payments))
    opened = dispute(payments, amount, currency)

    await applied(dodo_app, api, database, "dispute.opened", opened, after=60)
    held = await _balance(database, student)
    await applied(dodo_app, api, database, "dispute.lost", opened, after=120)

    assert Decimal(held) == 0
    assert Decimal(await _balance(database, student)) == 0
