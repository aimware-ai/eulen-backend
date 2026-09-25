"""Billing's failure paths (§19.2, §32.44): an unreachable processor, a dropped dispatch, an
event that vanished, and one poisoned event among healthy ones.

A processor that does not answer is `billing_unavailable` at every route that needs it, never a
500 and never a charge; a webhook whose dispatch fails is still acknowledged, because the stored
row is the queue; and a sweep that meets an event it cannot apply records the failure on that
row and carries on with the rest.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI
from sqlalchemy import select

from eulen.accounts.subscriptions import (
    SubscriptionStatus,
    Tier,
    TransitionReason,
    resolve,
    transition,
)
from eulen.billing.jobs import CONTEXT_BILLING, process_stripe_event, sweep_stripe_events
from eulen.billing.models import StripeEvent
from eulen.billing.runtime import STATE_ATTRIBUTE as BILLING_STATE
from eulen.data.engine import Database
from eulen.security.jobs import CONTEXT_DATABASE
from tests.conftest import bearer, stripe_signature, unreachable_broker
from tests.eulen.billing.test_billing_routes import TOKEN, RecordingGateway, gateway, student
from tests.eulen.billing.test_webhook import (
    billing_app,
    envelope,
    post,
    subscription_object,
)

__all__ = ["billing_app", "gateway", "student"]  # fixtures, imported to be requested


class SilentGateway(RecordingGateway):
    """The recording gateway, with Stripe not answering: every session call returns `None`."""

    async def checkout_session(self, **arguments: Any) -> str | None:
        await super().checkout_session(**arguments)
        return None

    async def portal_session(self, customer_id: str) -> str | None:
        await super().portal_session(customer_id)
        return None


@pytest.fixture
def silent(api_app: FastAPI, gateway: RecordingGateway) -> SilentGateway:
    installed = SilentGateway.__new__(SilentGateway)
    installed.__dict__.update(gateway.__dict__)
    runtime = getattr(api_app.state, BILLING_STATE)
    setattr(api_app.state, BILLING_STATE, replace(runtime, gateway=installed))
    return installed


async def test_an_unanswering_processor_is_billing_unavailable_at_every_route(
    api: httpx2.AsyncClient, database: Database, silent: SilentGateway, student: uuid.UUID
) -> None:
    async with database.session() as session:
        await transition(
            session,
            student,
            tier=Tier.MACH,
            status=SubscriptionStatus.ACTIVE,
            reason=TransitionReason.CHECKOUT,
            at=datetime.now(UTC),
            stripe_customer_id="cus_silent",
        )

    responses = [
        await api.post(
            "/v1/billing/checkout",
            json={"tier": "mach", "interval": "month"},
            headers=bearer(TOKEN),
        ),
        await api.post("/v1/billing/overage", headers=bearer(TOKEN)),
        await api.post("/v1/billing/portal", headers=bearer(TOKEN)),
    ]

    assert [response.status_code for response in responses] == [503, 503, 503]
    assert {response.json()["error"]["code"] for response in responses} == {"billing_unavailable"}


async def test_a_portal_with_nowhere_to_return_to_is_not_opened(
    api_app: FastAPI, api: httpx2.AsyncClient, gateway: RecordingGateway, student: uuid.UUID
) -> None:
    gateway._portal_return_url = None  # type: ignore[attr-defined]

    response = await api.post("/v1/billing/portal", headers=bearer(TOKEN))

    assert response.json()["error"]["code"] == "billing_unavailable"
    assert gateway.portals == []


async def test_a_webhook_whose_dispatch_fails_is_still_acknowledged_and_swept(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    runtime = getattr(billing_app.state, BILLING_STATE)
    setattr(billing_app.state, BILLING_STATE, replace(runtime, queue=unreachable_broker()))
    payload = envelope("customer.subscription.created", subscription_object(student))

    response = await post(api, payload, stripe_signature(payload))

    assert response.status_code == 200
    swept = await sweep_stripe_events(
        {CONTEXT_BILLING: getattr(billing_app.state, BILLING_STATE), CONTEXT_DATABASE: database}
    )
    assert swept == 1
    async with database.session() as session:
        assert (await resolve(session, student)).tier is Tier.MACH


async def test_a_vanished_event_is_nothing_to_process(
    billing_app: FastAPI, database: Database
) -> None:
    runtime = getattr(billing_app.state, BILLING_STATE)
    context = {CONTEXT_BILLING: runtime, CONTEXT_DATABASE: database}

    assert await process_stripe_event(context, f"evt_{uuid.uuid4().hex}") is False


async def test_a_poisoned_event_is_recorded_and_does_not_stop_the_sweep(
    billing_app: FastAPI,
    api: httpx2.AsyncClient,
    database: Database,
    student: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    healthy = envelope("customer.subscription.created", subscription_object(student))
    poisoned = envelope("customer.subscription.updated", subscription_object(student))
    for payload in (poisoned, healthy):
        await post(api, payload, stripe_signature(payload))
    poisoned_id = json.loads(poisoned)["id"]
    runtime = getattr(billing_app.state, BILLING_STATE)
    real_apply = runtime.processor.apply

    async def apply(session: Any, event: StripeEvent) -> None:
        if event.stripe_event_id == poisoned_id:
            raise RuntimeError("an event this build cannot apply")
        await real_apply(session, event)

    monkeypatch.setattr(runtime.processor, "apply", apply)
    context = {CONTEXT_BILLING: runtime, CONTEXT_DATABASE: database}

    assert await sweep_stripe_events(context) == 1
    with pytest.raises(RuntimeError):
        await process_stripe_event(context, poisoned_id)

    async with database.session() as session:
        stored = (
            (
                await session.execute(
                    select(StripeEvent).where(StripeEvent.stripe_event_id == poisoned_id)
                )
            )
            .scalars()
            .one()
        )
    assert stored.processed_at is None
    assert stored.attempts == 2
    assert stored.last_error == "RuntimeError: an event this build cannot apply"
