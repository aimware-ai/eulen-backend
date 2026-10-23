"""§19.2's event processing at its edges: every event shape that must change a plan, and
every malformed or foreign one that must change nothing.

The same harness as `test_webhook.py` — the real application, the real signature check, the
real processor over real Postgres — driven with the shapes Stripe sends. An event this
backend cannot attribute or price is acknowledged and ignored, never a crash and never a
guess (§19.2).
"""

from __future__ import annotations

import json
import time
import uuid
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI

from eulen.accounts.metering import OverageBalance
from eulen.accounts.subscriptions import SubscriptionStatus, Tier, resolve
from eulen.billing.models import StripeEvent
from eulen.billing.service import UnpriceableOverageError, UnpriceableSubscriptionError
from eulen.data.engine import Database
from tests.conftest import stripe_signature
from tests.eulen.billing.test_webhook import (
    _run,
    billing_app,
    checkout_object,
    envelope,
    post,
    student,
    subscription_object,
)

__all__ = ["billing_app", "student"]  # fixtures, imported so this module can request them

pytestmark = pytest.mark.usefixtures("api_app")


async def _deliver(
    app: FastAPI, api: httpx2.AsyncClient, database: Database, event_type: str, obj: Any
) -> None:
    payload = envelope(event_type, obj)
    await post(api, payload, stripe_signature(payload))
    assert await _run(app, database, json.loads(payload)["id"])


async def _plan(database: Database, user_id: uuid.UUID) -> tuple[Tier, SubscriptionStatus]:
    async with database.session() as session:
        subscription = await resolve(session, user_id)
        return subscription.tier, subscription.status


async def _balance(database: Database, user_id: uuid.UUID) -> Any:
    """The student's overage balance, or `None` where nothing was ever granted.

    Selected by owner: the balance's primary key is its own id, so `session.get` with a
    user id finds nothing whatever was granted — and an assertion of "nothing" built on it
    could never fail.
    """
    from sqlalchemy import select

    async with database.session() as session:
        row = (
            (await session.execute(select(OverageBalance).where(OverageBalance.user_id == user_id)))
            .scalars()
            .one_or_none()
        )
    return None if row is None else row.balance


def _invoice(user_id: uuid.UUID | None) -> dict[str, Any]:
    parent: dict[str, Any] = {
        "type": "subscription_details",
        "subscription_details": {
            "metadata": {} if user_id is None else {"eulen_user_id": str(user_id)}
        },
    }
    return {
        "id": "in_1",
        "customer": "cus_test_1",
        "metadata": {},
        "parent": parent,
        "period_end": int(time.time()) + 86_400,
    }


async def test_a_paid_invoice_restores_an_account_that_was_past_due(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    await _deliver(
        billing_app, api, database, "customer.subscription.created", subscription_object(student)
    )
    await _deliver(billing_app, api, database, "invoice.payment_failed", _invoice(student))
    assert await _plan(database, student) == (Tier.MACH, SubscriptionStatus.PAST_DUE)

    await _deliver(billing_app, api, database, "invoice.paid", _invoice(student))

    assert await _plan(database, student) == (Tier.MACH, SubscriptionStatus.ACTIVE)


@pytest.mark.parametrize("event_type", ["invoice.paid", "invoice.payment_failed"])
async def test_an_invoice_for_an_idle_account_or_no_account_changes_nothing(
    billing_app: FastAPI,
    api: httpx2.AsyncClient,
    database: Database,
    student: uuid.UUID,
    event_type: str,
) -> None:
    await _deliver(billing_app, api, database, event_type, _invoice(student))
    await _deliver(billing_app, api, database, event_type, _invoice(None))

    assert await _plan(database, student) == (Tier.IDLE, SubscriptionStatus.ACTIVE)


async def test_a_subscription_records_upgrade_downgrade_and_an_unmapped_status(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    await _deliver(
        billing_app, api, database, "customer.subscription.created", subscription_object(student)
    )
    assert await _plan(database, student) == (Tier.MACH, SubscriptionStatus.ACTIVE)

    renewed = subscription_object(student)
    await _deliver(billing_app, api, database, "customer.subscription.updated", renewed)
    assert await _plan(database, student) == (Tier.MACH, SubscriptionStatus.ACTIVE)

    unmapped = subscription_object(student, status="some_future_status")
    await _deliver(billing_app, api, database, "customer.subscription.updated", unmapped)
    assert await _plan(database, student) == (Tier.MACH, SubscriptionStatus.PAUSED)

    past_due = subscription_object(student, status="past_due")
    await _deliver(billing_app, api, database, "customer.subscription.updated", past_due)
    assert await _plan(database, student) == (Tier.MACH, SubscriptionStatus.PAST_DUE)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda obj: obj.update(metadata={}),
        lambda obj: obj.update(metadata={"eulen_user_id": "not-a-uuid"}),
        lambda obj: obj.update(items={"data": []}),
        lambda obj: obj.update(items="not an object"),
    ],
    ids=["no-user", "unparseable-user", "no-items", "malformed-items"],
)
async def test_a_subscription_that_cannot_be_attributed_changes_nothing(
    billing_app: FastAPI,
    api: httpx2.AsyncClient,
    database: Database,
    student: uuid.UUID,
    mutate: Any,
) -> None:
    obj = subscription_object(student)
    mutate(obj)

    await _deliver(billing_app, api, database, "customer.subscription.created", obj)

    assert await _plan(database, student) == (Tier.IDLE, SubscriptionStatus.ACTIVE)


async def test_a_subscription_for_an_unconfigured_price_stays_unprocessed(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """A well-formed subscription naming a price this deployment does not configure is a
    catalogue gap, not noise.

    Acknowledged and ignored, it would be recorded as processed with no transition, and the
    paying student would stay on the tier they had for good, with nothing saying why. Raised,
    the row keeps its reason and the bounded retry is what surfaces the gap to whoever can
    fix it — the same treatment a paid overage session that cannot be priced gets.
    """
    unconfigured = subscription_object(student, price_id="price_nobody_configured")
    payload = envelope("customer.subscription.created", unconfigured)
    await post(api, payload, stripe_signature(payload))
    event_id = json.loads(payload)["id"]

    with pytest.raises(UnpriceableSubscriptionError):
        await _run(billing_app, database, event_id)

    assert await _plan(database, student) == (Tier.IDLE, SubscriptionStatus.ACTIVE)
    async with database.session() as session:
        stored = await session.get(StripeEvent, event_id)
    assert stored is not None
    assert stored.processed_at is None
    assert stored.last_error is not None
    assert "UnpriceableSubscriptionError" in stored.last_error


async def test_a_deletion_pauses_and_one_without_a_user_is_ignored(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    await _deliver(
        billing_app, api, database, "customer.subscription.created", subscription_object(student)
    )
    anonymous = subscription_object(student)
    anonymous["metadata"] = {}
    await _deliver(billing_app, api, database, "customer.subscription.deleted", anonymous)
    assert await _plan(database, student) == (Tier.MACH, SubscriptionStatus.ACTIVE)

    await _deliver(
        billing_app, api, database, "customer.subscription.deleted", subscription_object(student)
    )
    assert await _plan(database, student) == (Tier.MACH, SubscriptionStatus.PAUSED)


async def test_a_completed_checkout_does_not_activate_and_the_subscription_does(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """The plan transition belongs to the subscription event, and the audit says so.

    `checkout.session.completed` says a payment was started; the subscription's own status
    is what says the plan is live. Acting on both would write the transition twice, from two
    events Stripe may deliver in either order — and the one that could arrive first would be
    the one that knows least. The checkout's contribution is the customer id, nothing more.
    """
    from sqlalchemy import select

    from eulen.accounts.subscriptions import EntitlementSnapshot, TransitionReason

    unknown_tier = checkout_object(student, tier="platinum")
    await _deliver(billing_app, api, database, "checkout.session.completed", unknown_tier)
    assert await _plan(database, student) == (Tier.IDLE, SubscriptionStatus.ACTIVE)

    anonymous = checkout_object(student)
    anonymous["metadata"] = {}
    anonymous["client_reference_id"] = None
    await _deliver(billing_app, api, database, "checkout.session.completed", anonymous)
    assert await _plan(database, student) == (Tier.IDLE, SubscriptionStatus.ACTIVE)

    await _deliver(
        billing_app, api, database, "checkout.session.completed", checkout_object(student)
    )
    assert await _plan(database, student) == (Tier.IDLE, SubscriptionStatus.ACTIVE)

    await _deliver(
        billing_app, api, database, "customer.subscription.created", subscription_object(student)
    )
    assert await _plan(database, student) == (Tier.MACH, SubscriptionStatus.ACTIVE)

    async with database.session() as session:
        reasons = (
            (
                await session.execute(
                    select(EntitlementSnapshot.reason).where(EntitlementSnapshot.user_id == student)
                )
            )
            .scalars()
            .all()
        )
        subscription = await resolve(session, student)
    # One transition, and it is the checkout's — recorded by the event that could say the
    # plan was live, and naming what actually caused it.
    assert reasons == [TransitionReason.CHECKOUT]
    assert subscription.stripe_customer_id == "cus_test_1"
    assert subscription.stripe_subscription_id == "sub_test_1"


async def test_an_overage_purchase_that_cannot_be_priced_grants_nothing(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """A paid checkout reporting no amount cannot be turned into credits. It is refused
    loudly — the event stays unprocessed with its reason, to be looked at — rather than
    acknowledged as a purchase that granted nothing."""
    free = checkout_object(student, purpose="overage", amount_total=0, session_id="cs_zero")
    payload = envelope("checkout.session.completed", free)
    await post(api, payload, stripe_signature(payload))
    event_id = json.loads(payload)["id"]
    with pytest.raises(UnpriceableOverageError):
        await _run(billing_app, database, event_id)
    assert await _balance(database, student) is None
    async with database.session() as session:
        stored = await session.get(StripeEvent, event_id)
    assert stored is not None
    assert stored.processed_at is None
    assert stored.last_error is not None and "UnpriceableOverageError" in stored.last_error

    # The same lookup does see a grant, so the assertion above can fail.
    paid = checkout_object(student, purpose="overage", amount_total=500, session_id="cs_paid")
    await _deliver(billing_app, api, database, "checkout.session.completed", paid)
    assert await _balance(database, student) is not None


ESCAPE_MONTHLY = "price_escape_month_test"


@pytest.fixture
def two_plan_app(billing_app: FastAPI) -> FastAPI:
    """The billing application with Escape priced as well, so a move between two paid
    plans has a direction."""
    from dataclasses import replace
    from decimal import Decimal

    from eulen.accounts.dependencies import STATE_ATTRIBUTE, AccountsRuntime
    from eulen.billing.factories import build_stripe_gateway
    from eulen.billing.runtime import STATE_ATTRIBUTE as BILLING_STATE
    from eulen.billing.service import EventProcessor, OverageRate
    from tests.eulen.billing.test_webhook import MACH_MONTHLY

    accounts = getattr(billing_app.state, STATE_ATTRIBUTE)
    assert isinstance(accounts, AccountsRuntime)
    settings = accounts.settings.model_copy(
        update={
            "stripe_price_mach_month": MACH_MONTHLY,
            "stripe_price_escape_month": ESCAPE_MONTHLY,
        }
    )
    runtime = getattr(billing_app.state, BILLING_STATE)
    gateway = build_stripe_gateway(settings, billing_app.state.redis)
    setattr(
        billing_app.state,
        BILLING_STATE,
        replace(
            runtime,
            gateway=gateway,
            processor=EventProcessor(
                gateway,
                OverageRate(credit_cost_usd=Decimal("0.001"), multiplier=Decimal("1.4")),
                # The app's own movement ledger, as `main.py` wires it — see
                # `test_webhook.billing_app` for why the processor must hold this.
                accounts.credits.movements,
            ),
        ),
    )
    return billing_app


async def test_moving_between_paid_plans_records_the_direction(
    two_plan_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """§19.5's audit trail says *why* a plan changed: an upgrade and a downgrade are
    different events for a student, even when both leave the account active."""
    from sqlalchemy import select

    from eulen.accounts.subscriptions import EntitlementSnapshot, TransitionReason

    escape = subscription_object(student, price_id=ESCAPE_MONTHLY)
    await _deliver(two_plan_app, api, database, "customer.subscription.created", escape)
    mach = subscription_object(student)
    await _deliver(two_plan_app, api, database, "customer.subscription.updated", mach)
    await _deliver(two_plan_app, api, database, "customer.subscription.updated", escape)

    assert await _plan(database, student) == (Tier.ESCAPE, SubscriptionStatus.ACTIVE)
    async with database.session() as session:
        reasons = (
            (
                await session.execute(
                    select(EntitlementSnapshot.reason)
                    .where(EntitlementSnapshot.user_id == student)
                    .order_by(EntitlementSnapshot.at, EntitlementSnapshot.created_at)
                )
            )
            .scalars()
            .all()
        )
    assert reasons[-2:] == [TransitionReason.DOWNGRADE, TransitionReason.UPGRADE]


@pytest.mark.parametrize(
    "mutate",
    [
        lambda obj: obj.update(metadata="not an object"),
        lambda obj: obj.update(items={"data": [{"price": {"id": 42}}]}),
        lambda obj: obj.update(items={"data": ["not an object"]}),
    ],
    ids=["metadata-not-an-object", "price-id-not-a-string", "item-not-an-object"],
)
async def test_a_subscription_of_the_wrong_shape_changes_nothing(
    billing_app: FastAPI,
    api: httpx2.AsyncClient,
    database: Database,
    student: uuid.UUID,
    mutate: Any,
) -> None:
    obj = subscription_object(student)
    mutate(obj)

    await _deliver(billing_app, api, database, "customer.subscription.created", obj)

    assert await _plan(database, student) == (Tier.IDLE, SubscriptionStatus.ACTIVE)


async def test_a_subscription_without_a_readable_period_end_still_moves_the_plan(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """The period end is informational; a malformed one is absent, never a reason to drop
    the plan the student paid for."""
    obj = subscription_object(student)
    obj["current_period_end"] = "tomorrow"

    await _deliver(billing_app, api, database, "customer.subscription.created", obj)

    assert await _plan(database, student) == (Tier.MACH, SubscriptionStatus.ACTIVE)


async def test_an_event_whose_data_is_not_an_object_changes_nothing(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    payload = json.dumps(
        {
            "id": f"evt_{uuid.uuid4().hex}",
            "object": "event",
            "type": "customer.subscription.created",
            "created": int(time.time()),
            "data": "not an object",
        }
    ).encode("utf-8")
    await post(api, payload, stripe_signature(payload))

    assert await _run(billing_app, database, json.loads(payload)["id"])
    assert await _plan(database, student) == (Tier.IDLE, SubscriptionStatus.ACTIVE)


async def test_a_second_overage_purchase_adds_to_the_balance(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    first = checkout_object(student, purpose="overage", amount_total=500, session_id="cs_one")
    await _deliver(billing_app, api, database, "checkout.session.completed", first)
    single = await _balance(database, student)
    assert single is not None

    second = checkout_object(student, purpose="overage", amount_total=500, session_id="cs_two")
    await _deliver(billing_app, api, database, "checkout.session.completed", second)

    assert await _balance(database, student) == single * 2
