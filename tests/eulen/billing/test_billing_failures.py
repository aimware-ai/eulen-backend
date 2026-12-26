"""Billing's failure paths (§19.2, §32.44): an unreachable processor, a dropped dispatch, an
event that vanished, one poisoned event among healthy ones, and the recovery budget that
decides how long a delivered event keeps being retried.

A processor that does not answer is `billing_unavailable` at every route that needs it, never a
500 and never a charge; a webhook whose dispatch fails is still acknowledged, because the stored
row is the queue; and a sweep that meets an event it cannot apply records the failure on that
row and carries on with the rest.

**The recovery budget is the part with a history.** `attempts` used to be both the diagnostic
count and the retry allowance, and both paths incremented it, so ten fast retries spent the
whole budget in about twenty-five minutes and the event then stopped being selected — no
error, no plan change, nothing to see. The tests below pin the two properties that fixed it:
the sweeper *schedules* its next attempt instead of re-firing every pass, and the fast path
spends none of the durable budget.
"""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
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
from eulen.billing.jobs import (
    CONTEXT_BILLING,
    MAX_RECOVERY_ATTEMPTS,
    RECOVERY_DELAYS,
    process_stripe_event,
    sweep_stripe_events,
)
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

    async def portal_session(
        self, customer_id: str, *, cancelling: str | None = None
    ) -> str | None:
        await super().portal_session(customer_id, cancelling=cancelling)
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
            tier=Tier.PLUS,
            status=SubscriptionStatus.ACTIVE,
            reason=TransitionReason.CHECKOUT,
            at=datetime.now(UTC),
            stripe_customer_id="cus_silent",
        )

    responses = [
        await api.post(
            "/v1/billing/checkout",
            json={"tier": "plus", "interval": "month"},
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
    gateway._portal_return_url = None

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
        assert (await resolve(session, student)).tier is Tier.PLUS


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


def _poison(
    runtime: Any,
    event_id: str,
    monkeypatch: pytest.MonkeyPatch,
    message: str = "processor unreachable",
) -> None:
    """Make applying `event_id` raise, leaving every other event healthy."""
    real_apply = runtime.processor.apply

    async def apply(session: Any, event: StripeEvent) -> None:
        if event.stripe_event_id == event_id:
            raise RuntimeError(message)
        await real_apply(session, event)

    monkeypatch.setattr(runtime.processor, "apply", apply)


async def _stored(database: Database, event_id: str) -> tuple[StripeEvent, ...]:
    """Read one event in a session of its own, so the assertions see what committed."""
    async with database.session() as session:
        return tuple(
            (
                await session.execute(
                    select(StripeEvent).where(StripeEvent.stripe_event_id == event_id)
                )
            )
            .scalars()
            .all()
        )


async def test_a_failed_sweep_schedules_the_next_attempt_rather_than_re_firing(
    billing_app: FastAPI,
    api: httpx2.AsyncClient,
    database: Database,
    student: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The defect this replaced, stated as a property.

    The sweeper runs every five minutes. With no `next_attempt_at` to respect, a failing
    event was attempted on *every* pass, so its ten-attempt allowance — shared with the
    worker's own fast retries — was gone inside half an hour. A backoff means the second
    pass leaves the event alone, which is what turns ten attempts into two days rather
    than twenty-five minutes.
    """
    payload = envelope("customer.subscription.updated", subscription_object(student))
    await post(api, payload, stripe_signature(payload))
    event_id = json.loads(payload)["id"]
    runtime = getattr(billing_app.state, BILLING_STATE)
    _poison(runtime, event_id, monkeypatch)
    context = {CONTEXT_BILLING: runtime, CONTEXT_DATABASE: database}

    assert await sweep_stripe_events(context) == 0
    [failed] = await _stored(database, event_id)

    assert failed.processed_at is None
    assert failed.recovery_attempts == 1
    assert failed.exhausted_at is None
    assert failed.next_attempt_at is not None
    # The first wait is the shortest one, so a transient failure that has already cleared
    # is retried promptly rather than at the tail of the schedule.
    assert failed.next_attempt_at > datetime.now(UTC) + RECOVERY_DELAYS[0] - timedelta(minutes=1)

    # The very next sweep, moments later, must not touch it.
    assert await sweep_stripe_events(context) == 0
    [lonely] = await _stored(database, event_id)
    assert lonely.recovery_attempts == 1
    assert lonely.attempts == failed.attempts


async def test_the_fast_path_spends_none_of_the_durable_budget(
    billing_app: FastAPI,
    api: httpx2.AsyncClient,
    database: Database,
    student: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ARQ already retries the per-event job, so a failure there is not a recovery attempt.

    Charging both paths to one budget is exactly how the old one vanished in minutes: five
    fast retries seconds apart consumed the allowance before the first sweep ever ran.
    """
    payload = envelope("customer.subscription.created", subscription_object(student))
    await post(api, payload, stripe_signature(payload))
    event_id = json.loads(payload)["id"]
    runtime = getattr(billing_app.state, BILLING_STATE)
    _poison(runtime, event_id, monkeypatch)
    context = {CONTEXT_BILLING: runtime, CONTEXT_DATABASE: database}

    with pytest.raises(RuntimeError):
        await process_stripe_event(context, event_id)

    [stored] = await _stored(database, event_id)
    assert stored.attempts == 1
    assert stored.recovery_attempts == 0
    assert stored.next_attempt_at is None
    assert stored.exhausted_at is None


async def test_an_exhausted_event_is_alerted_and_stops_being_swept(
    billing_app: FastAPI,
    api: httpx2.AsyncClient,
    database: Database,
    student: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The end of the budget is the one failure no further retry picks up, so it is an
    error rather than a row that quietly stops matching the sweep's predicate.

    Driven to the last attempt by writing the count rather than sweeping twelve times: the
    schedule is what the previous test pins, and what this one pins is what happens when it
    runs out.
    """
    payload = envelope("customer.subscription.updated", subscription_object(student))
    await post(api, payload, stripe_signature(payload))
    event_id = json.loads(payload)["id"]
    async with database.session() as session:
        event = (
            await session.execute(
                select(StripeEvent).where(StripeEvent.stripe_event_id == event_id)
            )
        ).scalar_one()
        event.recovery_attempts = MAX_RECOVERY_ATTEMPTS - 1
        event.next_attempt_at = None

    runtime = getattr(billing_app.state, BILLING_STATE)
    _poison(runtime, event_id, monkeypatch)
    context = {CONTEXT_BILLING: runtime, CONTEXT_DATABASE: database}

    with caplog.at_level(logging.ERROR):
        assert await sweep_stripe_events(context) == 0

    [exhausted] = await _stored(database, event_id)
    assert exhausted.processed_at is None
    assert exhausted.recovery_attempts == MAX_RECOVERY_ATTEMPTS
    assert exhausted.exhausted_at is not None
    assert exhausted.last_error == "RuntimeError: processor unreachable"
    assert any(
        "exhausted its recovery budget" in record.message and record.levelno == logging.ERROR
        for record in caplog.records
    ), "exhaustion was not alerted at error level"

    # And it is no longer selected, so it cannot consume a sweep slot forever. The row is
    # still there: an operator repairs the cause and clears the mark.
    assert await sweep_stripe_events(context) == 0
    [still_there] = await _stored(database, event_id)
    assert still_there.recovery_attempts == MAX_RECOVERY_ATTEMPTS


async def test_a_recovered_event_is_applied_on_a_later_sweep(
    billing_app: FastAPI,
    api: httpx2.AsyncClient,
    database: Database,
    student: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A backoff delays the retry; it does not lose the event.

    The processor comes back, the wait elapses, and the plan change lands — which is the
    whole reason the budget is measured in days rather than in minutes.
    """

    payload = envelope("customer.subscription.created", subscription_object(student))
    await post(api, payload, stripe_signature(payload))
    event_id = json.loads(payload)["id"]
    runtime = getattr(billing_app.state, BILLING_STATE)
    _poison(runtime, event_id, monkeypatch)
    context = {CONTEXT_BILLING: runtime, CONTEXT_DATABASE: database}

    assert await sweep_stripe_events(context) == 0

    # The cause is fixed, and the wait has elapsed.
    monkeypatch.undo()
    async with database.session() as session:
        event = (
            await session.execute(
                select(StripeEvent).where(StripeEvent.stripe_event_id == event_id)
            )
        ).scalar_one()
        event.next_attempt_at = None

    assert await sweep_stripe_events(context) == 1
    [recovered] = await _stored(database, event_id)
    assert recovered.processed_at is not None
    async with database.session() as session:
        assert (await resolve(session, student)).tier is Tier.PLUS
