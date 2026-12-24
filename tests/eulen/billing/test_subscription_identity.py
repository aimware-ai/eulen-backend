"""Which Stripe subscription an account is on, and which events may therefore move it
(§19.2, §19.5, §19.6).

Stripe's identity model allows more than §4.2's one-plan-per-account model can express: a
student who pays twice holds two live subscriptions for a while, and once they leave the
first one Stripe keeps sending events for it — renewals, failed charges, a cancellation —
for as long as it takes to wind down. Every one of those events is *about a subscription*,
and the question these tests ask is the one every handler has to answer the same way: is it
about the one this account is on?

The same harness as `test_webhook.py` — the real receiver, the real signature check, the
real processor over real Postgres — because the identity decision is made from the payload
Stripe actually sends.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI
from sqlalchemy import select

from eulen.accounts.subscriptions import (
    EntitlementSnapshot,
    SubscriptionStatus,
    Tier,
    TransitionReason,
    resolve,
    transition,
)
from eulen.data.base import UnknownEnumValue
from eulen.data.engine import Database
from tests.conftest import stripe_signature
from tests.eulen.billing.test_webhook import (
    PLUS_MONTHLY,
    _run,
    billing_app,
    checkout_object,
    envelope,
    post,
    student,
    subscription_object,
)
from tests.eulen.billing.test_webhook_edges import MAX_MONTHLY, two_plan_app

__all__ = ["billing_app", "student", "two_plan_app"]  # fixtures this module requests

pytestmark = pytest.mark.usefixtures("api_app")


async def _deliver(
    app: FastAPI, api: httpx2.AsyncClient, database: Database, event_type: str, obj: Any
) -> None:
    payload = envelope(event_type, obj)
    await post(api, payload, stripe_signature(payload))
    assert await _run(app, database, json.loads(payload)["id"])


async def _account(
    database: Database, user_id: uuid.UUID
) -> tuple[Tier, SubscriptionStatus, str | None, str | None, datetime | None]:
    """The stored plan, its status and identifiers, and its period — as plain values, so an
    assertion cannot accidentally read a live row through a closed session."""
    async with database.session() as session:
        subscription = await resolve(session, user_id)
        return (
            subscription.tier,
            subscription.status,
            subscription.stripe_customer_id,
            subscription.stripe_subscription_id,
            subscription.current_period_end,
        )


async def _reasons(
    database: Database, user_id: uuid.UUID
) -> list[TransitionReason | UnknownEnumValue]:
    async with database.session() as session:
        rows = (
            (
                await session.execute(
                    select(EntitlementSnapshot.reason)
                    .where(EntitlementSnapshot.user_id == user_id)
                    .order_by(EntitlementSnapshot.created_at)
                )
            )
            .scalars()
            .all()
        )
    return list(rows)


def _subscription(
    user_id: uuid.UUID,
    *,
    subscription_id: Any = "sub_test_1",
    customer: Any = "cus_test_1",
    status: str = "active",
    price_id: str = PLUS_MONTHLY,
    period_end: int | None = None,
) -> dict[str, Any]:
    obj = subscription_object(user_id, status=status, price_id=price_id)
    obj["id"] = subscription_id
    obj["customer"] = customer
    if period_end is not None:
        obj["current_period_end"] = period_end
    return obj


def _invoice(
    user_id: uuid.UUID,
    *,
    period_end: int | None,
    subscription_id: str | None = "sub_test_1",
    customer: str = "cus_test_1",
) -> dict[str, Any]:
    """An invoice in Stripe's published shape: the student arrives as a snapshot under
    `parent.subscription_details`, and the subscription may be named at either level."""
    obj: dict[str, Any] = {
        "id": "in_test_1",
        "object": "invoice",
        "customer": customer,
        "metadata": {},
        "parent": {
            "type": "subscription_details",
            "subscription_details": {"metadata": {"eulen_user_id": str(user_id)}},
        },
    }
    if subscription_id is not None:
        obj["subscription"] = subscription_id
    if period_end is not None:
        obj["period_end"] = period_end
    return obj


# ------------------------------------------------------------------- identity ---


async def test_a_returning_student_adopts_the_new_subscription_and_keeps_their_customer(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """The ordinary resubscribe: a paused account already carries a Stripe customer, so the
    first activation of the new subscription has to adopt the identifier without losing the
    one that keeps their payment history on a single record (§19.2)."""
    async with database.session() as session:
        await transition(
            session,
            student,
            tier=Tier.PLUS,
            status=SubscriptionStatus.PAUSED,
            reason=TransitionReason.CANCELLED,
            at=datetime.now(UTC),
            stripe_customer_id="cus_test_1",
        )

    await _deliver(
        billing_app, api, database, "checkout.session.completed", checkout_object(student)
    )
    await _deliver(
        billing_app, api, database, "customer.subscription.created", _subscription(student)
    )

    tier, status, customer, subscription_id, _ = await _account(database, student)
    assert (tier, status) == (Tier.PLUS, SubscriptionStatus.ACTIVE)
    assert (customer, subscription_id) == ("cus_test_1", "sub_test_1")
    assert (await _reasons(database, student))[-1] is TransitionReason.CHECKOUT


async def test_a_second_subscription_supersedes_the_one_on_file(
    two_plan_app: FastAPI,
    api: httpx2.AsyncClient,
    database: Database,
    student: uuid.UUID,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Two live subscriptions are a state Stripe allows and §4.2 cannot represent. The one
    the student has just paid for is the live one, so its identifiers replace the old ones —
    and the warning is what makes a duplicate visible instead of silently absorbed (§19.2).
    """
    await _deliver(
        two_plan_app, api, database, "customer.subscription.created", _subscription(student)
    )

    replacement = _subscription(student, subscription_id="sub_second", price_id=MAX_MONTHLY)
    with caplog.at_level(logging.WARNING, logger="eulen.accounts.subscriptions"):
        await _deliver(two_plan_app, api, database, "customer.subscription.created", replacement)

    tier, status, customer, subscription_id, period_end = await _account(database, student)
    assert (tier, status) == (Tier.MAX, SubscriptionStatus.ACTIVE)
    assert (customer, subscription_id) == ("cus_test_1", "sub_second")
    # The replaced subscription's period no longer describes anything the student is on,
    # and the replacement's does.
    assert period_end is not None
    logged = [
        record.getMessage()
        for record in caplog.records
        if record.name == "eulen.accounts.subscriptions"
    ]
    assert any("replaced" in message for message in logged)
    assert (await _reasons(database, student))[-1] is TransitionReason.UPGRADE


@pytest.mark.parametrize(
    "event_type", ["customer.subscription.updated", "customer.subscription.deleted"]
)
async def test_an_event_for_a_subscription_the_account_left_changes_nothing(
    billing_app: FastAPI,
    api: httpx2.AsyncClient,
    database: Database,
    student: uuid.UUID,
    event_type: str,
) -> None:
    """A student who subscribed again has their old subscription wound down at Stripe, and
    every one of those events still names them. Acting on it would pause — or re-price — the
    plan they are paying for, because of a subscription they already left."""
    await _deliver(
        billing_app, api, database, "customer.subscription.created", _subscription(student)
    )

    stale = _subscription(student, subscription_id="sub_old", status="active")
    await _deliver(billing_app, api, database, event_type, stale)

    tier, status, customer, subscription_id, _ = await _account(database, student)
    assert (tier, status) == (Tier.PLUS, SubscriptionStatus.ACTIVE)
    assert (customer, subscription_id) == ("cus_test_1", "sub_test_1")


async def test_a_subscription_from_a_different_customer_is_ignored(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """A subscription's customer never changes at Stripe, so an event claiming it does is
    not about this account's subscription. Rewriting the customer would split a student's
    payment history across two records nothing rejoins."""
    await _deliver(
        billing_app, api, database, "customer.subscription.created", _subscription(student)
    )

    elsewhere = _subscription(student, customer="cus_somebody_else")
    await _deliver(billing_app, api, database, "customer.subscription.updated", elsewhere)

    _, status, customer, subscription_id, _ = await _account(database, student)
    assert status is SubscriptionStatus.ACTIVE
    assert (customer, subscription_id) == ("cus_test_1", "sub_test_1")


@pytest.mark.parametrize(
    "identifier",
    [{"id": "sub_other"}, "placeholder", ""],
    ids=["expanded-object", "not-a-subscription-id", "empty"],
)
async def test_something_that_is_not_an_identifier_is_never_recorded_as_one(
    billing_app: FastAPI,
    api: httpx2.AsyncClient,
    database: Database,
    student: uuid.UUID,
    identifier: Any,
) -> None:
    """Stripe sends an expanded object in place of an id whenever the caller asked for one.

    Written onto the row, a value like that would compare unequal to the real id on every
    later event and refuse all of them for the subscription the student is actually on — so
    the payload is checked for the id it claims to be rather than for merely being a string.
    """
    await _deliver(
        billing_app, api, database, "customer.subscription.created", _subscription(student)
    )

    strange = _subscription(student, subscription_id=identifier)
    await _deliver(billing_app, api, database, "customer.subscription.updated", strange)

    _, status, _, subscription_id, _ = await _account(database, student)
    assert status is SubscriptionStatus.ACTIVE
    assert subscription_id == "sub_test_1"


async def test_a_yearly_plan_changed_to_monthly_shows_the_sooner_date(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """The newest event is right about when the plan renews, whichever way that moves."""
    started = int(time.time())
    for event_type, days in (
        ("customer.subscription.created", 365),
        ("customer.subscription.updated", 30),
    ):
        await _deliver(
            billing_app,
            api,
            database,
            event_type,
            _subscription(student, period_end=started + days * 86_400),
        )

    _, _, _, _, period_end = await _account(database, student)
    assert period_end == datetime.fromtimestamp(started + 30 * 86_400, tz=UTC)


# --------------------------------------------------------------------- invoices ---


async def test_a_late_invoice_for_an_earlier_period_does_not_walk_the_plan_back(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """Stripe delivers at least once and says nothing about order.

    The renewal's first charge fails and its retry succeeds, and only afterwards does the
    failure arrive. Its invoice closed when the old period ended, and the plan is already in
    the next one. Applied, it would move a paid, current account to `past_due`.
    """
    started = int(time.time())
    for event_type, days in (
        ("customer.subscription.created", 30),
        ("customer.subscription.updated", 60),
    ):
        await _deliver(
            billing_app,
            api,
            database,
            event_type,
            _subscription(student, period_end=started + days * 86_400),
        )

    await _deliver(
        billing_app,
        api,
        database,
        "invoice.payment_failed",
        _invoice(student, period_end=started + 30 * 86_400),
    )

    tier, status, _, _, period_end = await _account(database, student)
    assert (tier, status) == (Tier.PLUS, SubscriptionStatus.ACTIVE)
    assert period_end == datetime.fromtimestamp(started + 60 * 86_400, tz=UTC)


async def test_an_invoice_for_a_subscription_the_account_left_changes_nothing(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """A failed charge on a dead subscription is not a fact about the live one."""
    await _deliver(
        billing_app, api, database, "customer.subscription.created", _subscription(student)
    )

    await _deliver(
        billing_app,
        api,
        database,
        "invoice.payment_failed",
        _invoice(student, period_end=int(time.time()) + 86_400, subscription_id="sub_old"),
    )

    tier, status, _, _, _ = await _account(database, student)
    assert (tier, status) == (Tier.PLUS, SubscriptionStatus.ACTIVE)


async def test_an_invoice_never_revives_a_paused_plan(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """A cancelled subscription still issues invoices as it winds down, and a late "paid"
    for one of them is not a resubscription. Reviving on it would give away a plan nobody
    is paying for."""
    await _deliver(
        billing_app, api, database, "customer.subscription.created", _subscription(student)
    )
    await _deliver(
        billing_app, api, database, "customer.subscription.deleted", _subscription(student)
    )
    assert (await _account(database, student))[1] is SubscriptionStatus.PAUSED

    await _deliver(
        billing_app,
        api,
        database,
        "invoice.paid",
        _invoice(student, period_end=int(time.time()) + 90 * 86_400),
    )

    tier, status, _, _, _ = await _account(database, student)
    assert (tier, status) == (Tier.PLUS, SubscriptionStatus.PAUSED)


async def test_an_invoice_never_moves_an_institutional_seat(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """§19.6 bills the institution, so no per-student card payment exists to succeed or
    fail. The event changes nothing at all — not the status, and not the identifiers an
    institutional seat is documented as not having."""
    async with database.session() as session:
        await transition(
            session,
            student,
            tier=Tier.PLUS,
            status=SubscriptionStatus.INSTITUTIONAL,
            reason=TransitionReason.SEAT_REDEEMED,
            at=datetime.now(UTC),
            stripe_customer_id="cus_seat",
        )

    await _deliver(
        billing_app,
        api,
        database,
        "invoice.payment_failed",
        _invoice(student, period_end=int(time.time()) + 86_400, subscription_id="sub_seat"),
    )

    tier, status, customer, subscription_id, _ = await _account(database, student)
    assert (tier, status) == (Tier.PLUS, SubscriptionStatus.INSTITUTIONAL)
    assert (customer, subscription_id) == ("cus_seat", None)


async def test_an_invoice_names_its_subscription_from_either_api_shape(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """The nested `parent.subscription_details` location is where the API has put the
    subscription since the 2025-03-31 release, and where it already puts the student. Read
    from both levels, so the guard works whichever shape a deployment's API version sends."""
    async with database.session() as session:
        await transition(
            session,
            student,
            tier=Tier.PLUS,
            status=SubscriptionStatus.ACTIVE,
            reason=TransitionReason.CHECKOUT,
            at=datetime.now(UTC),
            stripe_customer_id="cus_test_1",
        )

    nested = _invoice(student, period_end=int(time.time()) + 86_400, subscription_id=None)
    nested["parent"]["subscription_details"]["subscription"] = "sub_nested"
    await _deliver(billing_app, api, database, "invoice.paid", nested)

    tier, status, _, subscription_id, period_end = await _account(database, student)
    assert (tier, status) == (Tier.PLUS, SubscriptionStatus.ACTIVE)
    assert subscription_id == "sub_nested"
    # An invoice says when its items closed, never when the plan it pays for renews.
    assert period_end is None
