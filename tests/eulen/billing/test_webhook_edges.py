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
        lambda obj: obj.update(items={"data": [{"price": {"id": "price_nobody_configured"}}]}),
        lambda obj: obj.update(items="not an object"),
    ],
    ids=["no-user", "unparseable-user", "no-items", "unknown-price", "malformed-items"],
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


async def test_a_plan_checkout_activates_and_an_unrecognisable_one_waits(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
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
    assert await _plan(database, student) == (Tier.MACH, SubscriptionStatus.ACTIVE)


async def test_an_overage_purchase_that_cannot_be_priced_grants_nothing(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    free = checkout_object(student, purpose="overage", amount_total=0, session_id="cs_zero")
    await _deliver(billing_app, api, database, "checkout.session.completed", free)

    async with database.session() as session:
        balance = await session.get(OverageBalance, student)
    assert balance is None
