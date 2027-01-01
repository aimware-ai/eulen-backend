"""A deleted account's own plan ends with it, once, whatever fails along the way (BLK-4).

Deleting an account used to leave a card plan renewing: nothing told Stripe, and a deleted
account cannot sign in to cancel. The same harness as `test_webhook.py` — the real application,
the real `DELETE /v1/me`, the real receiver and processor over real Postgres — with the one call
that would cross the network to Stripe recorded and answered by the test, so an outage and its
recovery can be produced on demand.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI, Request
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import select

from eulen.accounts.dependencies import require_departing_principal
from eulen.accounts.models import Language, User
from eulen.accounts.router import delete_me
from eulen.accounts.service import soft_delete
from eulen.accounts.subscriptions import BillingInterval, Tier, resolve
from eulen.billing.departures import idempotency_key
from eulen.billing.gateway import Cadence, Price
from eulen.billing.jobs import CONTEXT_BILLING, SWEEP_DEPARTED_PLANS, sweep_departed_plans
from eulen.billing.models import SeatFallbackConsent, StripeEvent
from eulen.billing.runtime import STATE_ATTRIBUTE as BILLING_STATE
from eulen.billing.seats import give_consent
from eulen.billing.stripe_gateway import StripeGateway
from eulen.data.engine import Database
from eulen.data.scheduling import DueWork
from eulen.security.jobs import CONTEXT_DATABASE
from tests.conftest import bearer, stripe_signature
from tests.eulen.billing.test_webhook import (
    _run,
    billing_app,
    envelope,
    post,
    student,
    subscription_object,
)

__all__ = ["billing_app", "student"]  # fixtures this module requests

pytestmark = pytest.mark.usefixtures("api_app")

DELETION_PREFIX = "account-deletion:"


@dataclass
class StripeEnds:
    """`StripeGateway.end_at_period_end`, answered by the test: every request it was sent, and
    whether Stripe "answers" the next one. Set on the class and not bound, so it is called with
    the method's own arguments."""

    reachable: bool = True
    requests: list[tuple[str, str]] = field(default_factory=list)
    during: Callable[[], Awaitable[None]] | None = None
    """Run while the request is "in flight", to look at what the caller holds at that moment."""

    async def __call__(self, subscription_id: str, *, idempotency_key: str) -> bool:
        self.requests.append((subscription_id, idempotency_key))
        if self.during is not None:
            await self.during()
        return self.reachable


@pytest.fixture
def stripe_ends(monkeypatch: pytest.MonkeyPatch) -> StripeEnds:
    """Recorded on the class, so the gateway the application's deletion hook was built with
    is the one recorded — that hook is registered once, when the application starts."""
    recorder = StripeEnds()
    monkeypatch.setattr(StripeGateway, "end_at_period_end", recorder)
    return recorder


async def deliver(
    app: FastAPI, api: httpx2.AsyncClient, database: Database, event_type: str, obj: Any
) -> str:
    """One webhook, received and processed as the worker processes it. Its event id."""
    payload = envelope(event_type, obj)
    response = await post(api, payload, stripe_signature(payload))
    assert response.status_code == 200
    event_id = str(json.loads(payload)["id"])
    assert await _run(app, database, event_id)
    return event_id


def subscription(user_id: uuid.UUID, subscription_id: str, **extra: Any) -> dict[str, Any]:
    obj = subscription_object(user_id)
    obj["id"] = subscription_id
    obj.update(extra)
    return obj


async def on_plan(
    app: FastAPI, api: httpx2.AsyncClient, database: Database, user_id: uuid.UUID
) -> None:
    """The student pays for Plus with their own card, as a completed checkout leaves them."""
    await deliver(
        app, api, database, "customer.subscription.created", subscription(user_id, "sub_test_1")
    )
    async with database.session() as session:
        assert (await resolve(session, user_id)).stripe_subscription_id == "sub_test_1"


async def delete_account(api: httpx2.AsyncClient) -> None:
    response = await api.delete("/v1/me", headers=bearer("student-token"))
    assert response.status_code == 204


async def marker(database: Database, user_id: uuid.UUID) -> str | None:
    async with database.session() as session:
        return (await resolve(session, user_id)).departure_end_requested_for


async def sweep(app: FastAPI, database: Database) -> int:
    runtime = getattr(app.state, BILLING_STATE)
    return await sweep_departed_plans({CONTEXT_BILLING: runtime, CONTEXT_DATABASE: database})


def attempts(requests: list[tuple[str, str]], subscription_id: str) -> list[str]:
    """The attempts asked to end `subscription_id`, each key checked for its shape."""
    prefix = f"{DELETION_PREFIX}{subscription_id}:"
    asked = [key for named, key in requests if named == subscription_id]
    assert all(key.startswith(prefix) for key in asked), asked
    return [key.removeprefix(prefix) for key in asked]


async def test_deleting_an_account_ends_its_card_plan_at_the_period_end(
    billing_app: FastAPI,
    api: httpx2.AsyncClient,
    database: Database,
    student: uuid.UUID,
    stripe_ends: StripeEnds,
) -> None:
    await on_plan(billing_app, api, database, student)

    await delete_account(api)

    async with database.session() as session:
        deleted = await session.get(User, student)
        assert deleted is not None and deleted.deleted_at is not None
        deleted_at = deleted.deleted_at
    assert stripe_ends.requests == [
        ("sub_test_1", idempotency_key("sub_test_1", deleted_at.isoformat()))
    ]
    assert await marker(database, student) == "sub_test_1"


async def test_deleting_again_and_sweeping_asks_stripe_nothing_more(
    billing_app: FastAPI,
    api: httpx2.AsyncClient,
    database: Database,
    student: uuid.UUID,
    stripe_ends: StripeEnds,
) -> None:
    """One cancellation. A second `DELETE` from the deleted account — a client retrying after
    a lost answer — is answered `204` as the first was and reaches `soft_delete`, which leaves a
    deleted account as it is; and a plan Stripe has confirmed will end is not asked about again.
    """
    await on_plan(billing_app, api, database, student)
    await delete_account(api)
    async with database.session() as session:
        first = await session.get(User, student)
        assert first is not None
        deleted_at = first.deleted_at

    again = await api.delete("/v1/me", headers=bearer("student-token"))
    async with database.session() as session:
        user = await session.get(User, student)
        assert user is not None
        assert user.deleted_at == deleted_at
        aftermath = await soft_delete(session, user, datetime.now(UTC))
    await aftermath()
    swept = await sweep(billing_app, database)

    assert again.status_code == 204
    assert swept == 0
    assert len(stripe_ends.requests) == 1
    refused = await api.get("/v1/me", headers=bearer("student-token"))
    assert refused.status_code == 403
    assert refused.json()["error"]["code"] == "account_deleted"


async def test_a_retry_that_authenticated_before_the_first_delete_committed_changes_nothing(
    billing_app: FastAPI,
    api: httpx2.AsyncClient,
    database: Database,
    student: uuid.UUID,
    stripe_ends: StripeEnds,
) -> None:
    """A client that timed out sends the `DELETE` again while the first is still running: the
    retry resolves its principal before the first commits, so the account it carries is not yet
    deleted. The deletion is decided on the row as it stands when the retry reaches it, not on
    that stale copy, so the instant does not move and Stripe is asked once."""
    await on_plan(billing_app, api, database, student)
    request = Request(
        {"type": "http", "app": billing_app, "headers": [], "method": "DELETE", "path": "/v1/me"}
    )
    stale = await require_departing_principal(
        request, HTTPAuthorizationCredentials(scheme="Bearer", credentials="student-token")
    )
    assert stale.user.deleted_at is None

    await delete_account(api)
    async with database.session() as session:
        first = await session.get(User, student)
        assert first is not None
        deleted_at = first.deleted_at

    response = await delete_me(request, stale)

    async with database.session() as session:
        user = await session.get(User, student)
        assert user is not None
    assert response.status_code == 204
    assert deleted_at is not None
    assert user.deleted_at == deleted_at
    assert len(stripe_ends.requests) == 1


async def test_a_stripe_outage_at_deletion_is_retried_by_the_sweep_until_it_answers(
    billing_app: FastAPI,
    api: httpx2.AsyncClient,
    database: Database,
    student: uuid.UUID,
    stripe_ends: StripeEnds,
) -> None:
    """Each attempt is asked under its own key, so a failure Stripe recorded under one key is
    never replayed to the next."""
    await on_plan(billing_app, api, database, student)
    stripe_ends.reachable = False

    await delete_account(api)

    assert await marker(database, student) is None
    assert await sweep(billing_app, database) == 0  # Stripe still down: asked, not recorded

    stripe_ends.reachable = True
    assert await sweep(billing_app, database) == 1
    assert await sweep(billing_app, database) == 0

    asked = attempts(stripe_ends.requests, "sub_test_1")
    assert len(asked) == 3
    assert len(set(asked)) == 3
    assert await marker(database, student) == "sub_test_1"
    async with database.session() as session:
        scheduled = (
            (await session.execute(select(DueWork).where(DueWork.kind == SWEEP_DEPARTED_PLANS)))
            .scalars()
            .all()
        )
    assert [row.reference for row in scheduled] == [SWEEP_DEPARTED_PLANS]
    assert scheduled[0].next_run_at > datetime.now(UTC)


async def test_a_plan_the_account_came_to_be_on_after_its_deletion_is_ended_too(
    billing_app: FastAPI,
    api: httpx2.AsyncClient,
    database: Database,
    student: uuid.UUID,
    stripe_ends: StripeEnds,
) -> None:
    """A checkout opened before the deletion and completed after it: its subscription is a
    new one, and its creation event asks Stripe to end it under the event's own key."""
    await on_plan(billing_app, api, database, student)
    await delete_account(api)

    await deliver(
        billing_app,
        api,
        database,
        "customer.subscription.updated",
        subscription(student, "sub_test_1", cancel_at_period_end=True),
    )
    assert len(stripe_ends.requests) == 1  # already ending, and recorded: nothing to ask

    event_id = await deliver(
        billing_app,
        api,
        database,
        "customer.subscription.created",
        subscription(student, "sub_test_2"),
    )

    assert stripe_ends.requests[1:] == [("sub_test_2", idempotency_key("sub_test_2", event_id))]
    assert await marker(database, student) == "sub_test_2"
    assert await sweep(billing_app, database) == 0


async def test_a_deleted_accounts_plan_set_to_renew_again_is_ended_again_after_the_commit(
    billing_app: FastAPI,
    api: httpx2.AsyncClient,
    database: Database,
    student: uuid.UUID,
    stripe_ends: StripeEnds,
) -> None:
    """The event clears the record in its transaction and Stripe is asked once it has
    committed: never while the event holds the subscription row's lock."""
    await on_plan(billing_app, api, database, student)
    await delete_account(api)
    seen: list[tuple[bool, str | None]] = []

    async def look() -> None:
        async with database.session() as session:
            events = (
                (
                    await session.execute(
                        select(StripeEvent).where(
                            StripeEvent.event_type == "customer.subscription.updated"
                        )
                    )
                )
                .scalars()
                .all()
            )
        seen.append(
            (
                all(event.processed_at is not None for event in events),
                await marker(database, student),
            )
        )

    stripe_ends.during = look
    event_id = await deliver(
        billing_app,
        api,
        database,
        "customer.subscription.updated",
        subscription(student, "sub_test_1", cancel_at_period_end=False),
    )

    assert stripe_ends.requests[-1] == ("sub_test_1", idempotency_key("sub_test_1", event_id))
    assert seen == [(True, None)], "asked after the event committed, with the record cleared"
    assert await marker(database, student) == "sub_test_1"


async def test_a_webhook_that_cannot_reach_stripe_leaves_the_plan_to_the_sweep(
    billing_app: FastAPI,
    api: httpx2.AsyncClient,
    database: Database,
    student: uuid.UUID,
    stripe_ends: StripeEnds,
) -> None:
    """The plan was set to renew again while Stripe was unreachable: the event still applies,
    and the plan is left unrecorded so the sweep — which never runs out of attempts, as an
    event's own retries do — asks until Stripe answers."""
    await on_plan(billing_app, api, database, student)
    await delete_account(api)
    stripe_ends.reachable = False

    event_id = await deliver(
        billing_app,
        api,
        database,
        "customer.subscription.updated",
        subscription(student, "sub_test_1", cancel_at_period_end=False),
    )

    async with database.session() as session:
        stored = await session.get(StripeEvent, event_id)
        assert stored is not None
        assert stored.processed_at is not None
    assert await marker(database, student) is None

    stripe_ends.reachable = True
    assert await sweep(billing_app, database) == 1

    asked = attempts(stripe_ends.requests, "sub_test_1")
    assert asked[1] == event_id
    assert len(asked) == 3 and len(set(asked)) == 3
    assert await marker(database, student) == "sub_test_1"


async def test_an_account_that_is_not_deleted_is_never_asked_about(
    billing_app: FastAPI,
    api: httpx2.AsyncClient,
    database: Database,
    student: uuid.UUID,
    stripe_ends: StripeEnds,
) -> None:
    await on_plan(billing_app, api, database, student)

    await deliver(
        billing_app,
        api,
        database,
        "customer.subscription.updated",
        subscription(student, "sub_test_1", cancel_at_period_end=False),
    )

    assert await sweep(billing_app, database) == 0
    assert stripe_ends.requests == []
    assert await marker(database, student) is None


async def test_deleting_an_account_withdraws_its_seat_fallback_consent(
    billing_app: FastAPI,
    api: httpx2.AsyncClient,
    database: Database,
    student: uuid.UUID,
    stripe_ends: StripeEnds,
) -> None:
    """A deleted account is charged nothing more: the consent a seat's fallback would charge
    under goes with it, in the deletion's own transaction."""
    async with database.session() as session:
        await give_consent(
            session,
            student,
            version="v1",
            language=Language.EN,
            tier=Tier.PLUS,
            price=Price(
                price_id="price_plus_month",
                tier=Tier.PLUS,
                interval=BillingInterval.MONTH,
                amount_usd=Decimal("20.00"),
                currency="USD",
                active=True,
                cadence=Cadence.MONTH,
            ),
            at=datetime.now(UTC),
        )

    await delete_account(api)

    async with database.session() as session:
        consents = (
            (
                await session.execute(
                    select(SeatFallbackConsent).where(SeatFallbackConsent.user_id == student)
                )
            )
            .scalars()
            .all()
        )
    assert [consent.withdrawn_at is not None for consent in consents] == [True]
    assert stripe_ends.requests == []  # no plan of its own: nothing to end


async def test_a_malformed_account_id_is_reported_once(
    billing_app: FastAPI,
    api: httpx2.AsyncClient,
    database: Database,
    student: uuid.UUID,
    stripe_ends: StripeEnds,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The event's own handler reports an id it cannot parse; reading the same id again to hand
    it on after the commit does not report it a second time."""
    obj = subscription(student, "sub_test_1")
    obj["metadata"] = {"eulen_user_id": "not-an-id"}

    with caplog.at_level(logging.WARNING, logger="eulen.billing.service"):
        await deliver(billing_app, api, database, "customer.subscription.updated", obj)

    reports = [
        record
        for record in caplog.records
        if record.getMessage() == "Payment object carried an unparseable Eulen user id"
    ]
    assert len(reports) == 1
    assert stripe_ends.requests == []


async def test_an_account_closed_again_after_its_plan_was_set_to_renew_is_asked_about_again(
    billing_app: FastAPI,
    api: httpx2.AsyncClient,
    database: Database,
    student: uuid.UUID,
    stripe_ends: StripeEnds,
) -> None:
    """§5.8. Closed, opened after a review, and set to renew by its owner: the first closure's
    answer from Stripe no longer holds, so the second asks again."""
    await on_plan(billing_app, api, database, student)

    async def closed(at: datetime | None) -> None:
        async with database.session() as session:
            user = await session.get(User, student)
            assert user is not None
            user.closed_at = at

    await closed(datetime.now(UTC))
    assert await sweep(billing_app, database) == 1
    await closed(None)
    await deliver(
        billing_app,
        api,
        database,
        "customer.subscription.updated",
        subscription(student, "sub_test_1", cancel_at_period_end=False),
    )
    assert await marker(database, student) is None
    assert len(stripe_ends.requests) == 1  # open again: nobody ends its plan

    await closed(datetime.now(UTC))
    assert await sweep(billing_app, database) == 1
    assert len(stripe_ends.requests) == 2


async def test_a_closed_accounts_plan_ends_and_a_suspended_ones_does_not(
    billing_app: FastAPI,
    api: httpx2.AsyncClient,
    database: Database,
    student: uuid.UUID,
    stripe_ends: StripeEnds,
) -> None:
    """§5.8. A closure is meant to last and a suspension to end, so only a closed account's plan
    stops renewing, once."""
    await on_plan(billing_app, api, database, student)
    async with database.session() as session:
        user = await session.get(User, student)
        assert user is not None
        user.suspended_at = datetime.now(UTC)
    assert await sweep(billing_app, database) == 0
    assert stripe_ends.requests == []

    async with database.session() as session:
        user = await session.get(User, student)
        assert user is not None
        user.suspended_at, user.closed_at = None, datetime.now(UTC)
    assert await sweep(billing_app, database) == 1
    assert await sweep(billing_app, database) == 0

    assert [named for named, _ in stripe_ends.requests] == ["sub_test_1"]
    assert await marker(database, student) == "sub_test_1"
