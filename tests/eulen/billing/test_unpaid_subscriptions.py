"""A subscription Stripe created before its first payment completed, and a plan set to end
(§19.2, §19.5, §19.6).

Stripe creates a subscription, then charges its first invoice. Where that charge needs the
student's bank, or fails, the creation arrives `incomplete` — which maps to `paused` — and the
subscription either becomes `active` once the payment completes or ends `incomplete_expired`.
Neither of the first two facts is a plan:

- **An account with no live plan is not "paused" on a plan it never had.** The creation is
  noted, the plan is left as it was, and the `active` update is the first activation.
- **A seat holder buying a plan of their own is not put back on the seat, and is not charged
  for a plan that never applies.** The `active` update is applied as the creation would have
  been; any other subscription's update still leaves the seat alone.

And the plan surface's "set to end" (`ends_at_period_end`) follows each subscription event and
is cleared whenever the plan stops being a card plan.

The same harness as `test_webhook.py` — the real receiver, the real signature check, the real
processor over real Postgres — with Stripe's API never reached.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI

from eulen.accounts.subscriptions import (
    SubscriptionStatus,
    Tier,
    TransitionReason,
    resolve,
    transition,
)
from eulen.billing.models import StripeEvent
from eulen.billing.runtime import STATE_ATTRIBUTE as BILLING_STATE
from eulen.data.engine import Database
from tests.conftest import stripe_signature
from tests.eulen.billing.test_seat_fallback_routes import _until_a_query_waits_on_a_lock
from tests.eulen.billing.test_seat_webhooks import _institution, _on_seat
from tests.eulen.billing.test_subscription_identity import (
    _account,
    _deliver,
    _invoice,
    _reasons,
    _subscription,
)
from tests.eulen.billing.test_webhook import _run, billing_app, envelope, post, student
from tests.eulen.billing.test_webhook_edges import MAX_MONTHLY, two_plan_app

__all__ = ["billing_app", "student", "two_plan_app"]  # fixtures this module requests

pytestmark = pytest.mark.usefixtures("api_app")

CREATED = "customer.subscription.created"
UPDATED = "customer.subscription.updated"
DELETED = "customer.subscription.deleted"


async def _pending(database: Database, user_id: uuid.UUID) -> str | None:
    async with database.session() as session:
        return (await resolve(session, user_id)).pending_stripe_subscription_id


async def _ends(database: Database, user_id: uuid.UUID) -> bool:
    async with database.session() as session:
        return (await resolve(session, user_id)).ends_at_period_end


async def _deliver_at(
    app: FastAPI,
    api: httpx2.AsyncClient,
    database: Database,
    event_type: str,
    obj: dict[str, Any],
    created: int,
) -> None:
    """Deliver and process one event whose `created` is `created` — the instant Stripe says it
    happened, which is all a delivery that arrives out of order can be judged by."""
    payload = json.loads(envelope(event_type, obj))
    payload["created"] = created
    body = json.dumps(payload).encode("utf-8")
    await post(api, body, stripe_signature(body))
    assert await _run(app, database, payload["id"])


T0 = 1_800_000_000
"""An instant to order events around; each test adds seconds to it."""


async def _paused_on_max(database: Database, user_id: uuid.UUID) -> None:
    """A Max subscriber whose plan ended, still naming the subscription it was."""
    async with database.session() as session:
        await transition(
            session,
            user_id,
            tier=Tier.MAX,
            status=SubscriptionStatus.PAUSED,
            reason=TransitionReason.CANCELLED,
            at=datetime.now(UTC),
            stripe_customer_id="cus_test_1",
            stripe_subscription_id="sub_old",
        )


def _ending(user_id: uuid.UUID, **fields: Any) -> dict[str, Any]:
    obj = _subscription(user_id)
    obj.update(fields)
    return obj


# --------------------------------------------- G6: a first payment that never completes ---


async def test_an_unpaid_creation_leaves_an_idle_account_on_idle(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """The creation arrives `incomplete`, and the payment then expires. Nothing was ever paid
    for, so the account is on Idle and active throughout — never "paused" on Plus — and no
    transition was recorded. The customer Stripe made for the student is kept."""
    await _deliver(billing_app, api, database, CREATED, _subscription(student, status="incomplete"))

    tier, status, customer, subscription_id, _ = await _account(database, student)
    assert (tier, status) == (Tier.IDLE, SubscriptionStatus.ACTIVE)
    assert (customer, subscription_id) == ("cus_test_1", None)
    assert await _pending(database, student) == "sub_test_1"

    await _deliver(
        billing_app, api, database, UPDATED, _subscription(student, status="incomplete_expired")
    )

    tier, status, _, subscription_id, _ = await _account(database, student)
    assert (tier, status, subscription_id) == (Tier.IDLE, SubscriptionStatus.ACTIVE, None)
    assert await _reasons(database, student) == []


async def test_an_unpaid_creation_that_is_then_paid_is_the_first_activation(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """The bank's authentication completes: the `active` update applies the plan, recorded as
    the checkout it was — even with the first invoice's failure arriving in between, which
    must not adopt the subscription onto an Idle account."""
    await _deliver(billing_app, api, database, CREATED, _subscription(student, status="incomplete"))
    await _deliver(
        billing_app, api, database, "invoice.payment_failed", _invoice(student, period_end=None)
    )
    await _deliver(billing_app, api, database, UPDATED, _subscription(student))

    tier, status, customer, subscription_id, period_end = await _account(database, student)
    assert (tier, status) == (Tier.PLUS, SubscriptionStatus.ACTIVE)
    assert (customer, subscription_id) == ("cus_test_1", "sub_test_1")
    assert period_end is not None
    assert await _reasons(database, student) == [TransitionReason.CHECKOUT]
    assert await _pending(database, student) is None


async def test_an_unpaid_subscription_that_is_deleted_changes_nothing(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """Its deletion is the end of something that never was the plan: nothing is paused, and
    only the note of it goes."""
    await _deliver(billing_app, api, database, CREATED, _subscription(student, status="incomplete"))
    await _deliver(
        billing_app, api, database, DELETED, _subscription(student, status="incomplete_expired")
    )

    tier, status, _, subscription_id, _ = await _account(database, student)
    assert (tier, status, subscription_id) == (Tier.IDLE, SubscriptionStatus.ACTIVE, None)
    assert await _reasons(database, student) == []
    assert await _pending(database, student) is None


async def test_a_paused_account_keeps_the_plan_it_had_until_the_new_one_is_paid(
    two_plan_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """A paused Max subscriber starts a Plus checkout whose payment is incomplete. What they
    would resume is still Max — the plan they had — and once Plus is paid it applies exactly
    as a paid creation would (a downgrade from the held tier, replacing the old subscription)."""
    await _paused_on_max(database, student)

    await _deliver(
        two_plan_app,
        api,
        database,
        CREATED,
        _subscription(student, subscription_id="sub_new", status="incomplete"),
    )

    tier, status, _, subscription_id, _ = await _account(database, student)
    assert (tier, status, subscription_id) == (Tier.MAX, SubscriptionStatus.PAUSED, "sub_old")

    await _deliver(
        two_plan_app, api, database, UPDATED, _subscription(student, subscription_id="sub_new")
    )

    tier, status, _, subscription_id, _ = await _account(database, student)
    assert (tier, status, subscription_id) == (Tier.PLUS, SubscriptionStatus.ACTIVE, "sub_new")
    assert (await _reasons(database, student))[-1] is TransitionReason.DOWNGRADE


async def test_an_abandoned_unpaid_subscription_never_pauses_the_plan_paid_for_since(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """The first attempt's payment stalls, the student pays with a second checkout, and the
    first one then expires. Its expiry is about a subscription that never applied, and must
    not pause — or replace — the plan they are paying for."""
    await _deliver(
        billing_app,
        api,
        database,
        CREATED,
        _subscription(student, subscription_id="sub_first", status="incomplete"),
    )
    await _deliver(
        billing_app, api, database, CREATED, _subscription(student, subscription_id="sub_second")
    )
    await _deliver(
        billing_app,
        api,
        database,
        UPDATED,
        _subscription(student, subscription_id="sub_first", status="incomplete_expired"),
    )

    tier, status, _, subscription_id, _ = await _account(database, student)
    assert (tier, status, subscription_id) == (Tier.PLUS, SubscriptionStatus.ACTIVE, "sub_second")
    assert await _reasons(database, student) == [TransitionReason.CHECKOUT]


async def test_an_expiry_processed_alongside_the_unpaid_creation_does_not_pause_the_account(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """Two events for an account with no plan row, processed at the same moment by two
    workers: the unpaid creation, and its subscription's expiry. With no row to lock, the
    second used to read the default Idle plan while the first was still uncommitted, then
    record a transition onto the row the first had inserted — "paused" on a plan the student
    never had. The account itself is what serialises the two, so the expiry reads the
    creation's note and changes nothing.

    The interleaving is forced rather than raced for: the creation is applied in a transaction
    held open until the expiry's worker is blocked on a lock, and only then committed."""
    created = envelope(CREATED, _subscription(student, status="incomplete"))
    expired = envelope(UPDATED, _subscription(student, status="incomplete_expired"))
    for payload in (created, expired):
        await post(api, payload, stripe_signature(payload))
    processor = getattr(billing_app.state, BILLING_STATE).processor

    async with database.session() as session:
        event = await session.get(StripeEvent, json.loads(created)["id"], with_for_update=True)
        assert event is not None
        await processor.apply(session, event)
        event.processed_at = datetime.now(UTC)
        second = asyncio.create_task(_run(billing_app, database, json.loads(expired)["id"]))
        await _until_a_query_waits_on_a_lock(database)

    assert await second

    tier, status, _, subscription_id, _ = await _account(database, student)
    assert (tier, status, subscription_id) == (Tier.IDLE, SubscriptionStatus.ACTIVE, None)
    assert await _reasons(database, student) == []
    assert await _pending(database, student) == "sub_test_1"


# --------------------------- G7: a seat holder whose own plan's first payment is incomplete ---


async def test_a_seat_holders_unpaid_plan_leaves_the_seat_alone_until_it_is_paid(
    two_plan_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """On a Plus seat, the student buys Max; the bank's authentication is still pending when
    the creation arrives. The seat stays as it is. When the payment completes, Max applies as
    a paid creation would have — the student is charged for it and on it."""
    _, keys = await _institution(database, tier=Tier.PLUS)
    seat_id = await _on_seat(database, student, keys[0])
    before = await _reasons(database, student)

    await _deliver(
        two_plan_app,
        api,
        database,
        CREATED,
        _subscription(student, price_id=MAX_MONTHLY, status="incomplete"),
    )

    tier, status, _, subscription_id, _ = await _account(database, student)
    assert (tier, status, subscription_id) == (Tier.PLUS, SubscriptionStatus.INSTITUTIONAL, None)
    assert await _reasons(database, student) == before

    await _deliver(
        two_plan_app, api, database, UPDATED, _subscription(student, price_id=MAX_MONTHLY)
    )

    tier, status, customer, subscription_id, _ = await _account(database, student)
    assert (tier, status) == (Tier.MAX, SubscriptionStatus.ACTIVE)
    assert (customer, subscription_id) == ("cus_test_1", "sub_test_1")
    assert (await _reasons(database, student))[-1] is TransitionReason.CHECKOUT
    async with database.session() as session:
        assert (await resolve(session, student)).institution_seat_id == seat_id


async def test_a_seat_holders_plan_that_never_completes_leaves_them_on_the_seat(
    two_plan_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """The payment expires instead: the seat was never left, so nothing resumes and nothing
    is recorded."""
    _, keys = await _institution(database, tier=Tier.PLUS)
    await _on_seat(database, student, keys[0])
    before = await _reasons(database, student)

    for status in ("incomplete", "incomplete_expired"):
        await _deliver(
            two_plan_app,
            api,
            database,
            CREATED if status == "incomplete" else UPDATED,
            _subscription(student, price_id=MAX_MONTHLY, status=status),
        )

    tier, status_now, _, subscription_id, _ = await _account(database, student)
    assert (tier, status_now, subscription_id) == (
        Tier.PLUS,
        SubscriptionStatus.INSTITUTIONAL,
        None,
    )
    assert await _reasons(database, student) == before


async def test_an_update_for_a_subscription_a_seat_holder_is_not_on_is_still_ignored(
    two_plan_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """Only the subscription the unpaid creation named may take the account off its seat. An
    `active` update for any other one is not a creation, and a seat the institution is paying
    for is not ended by it (§19.6)."""
    _, keys = await _institution(database, tier=Tier.PLUS)
    await _on_seat(database, student, keys[0])
    await _deliver(
        two_plan_app,
        api,
        database,
        CREATED,
        _subscription(student, price_id=MAX_MONTHLY, status="incomplete"),
    )

    await _deliver(
        two_plan_app,
        api,
        database,
        UPDATED,
        _subscription(student, subscription_id="sub_other", price_id=MAX_MONTHLY),
    )

    tier, status, _, subscription_id, _ = await _account(database, student)
    assert (tier, status, subscription_id) == (Tier.PLUS, SubscriptionStatus.INSTITUTIONAL, None)
    assert await _pending(database, student) == "sub_test_1"


# ------------------------------------------------------------- a plan set to end ---


@pytest.mark.parametrize(
    "ending",
    [{"cancel_at_period_end": True}, {"cancel_at": 1_900_000_000}],
    ids=["cancel_at_period_end", "cancel_at"],
)
async def test_a_plan_set_to_end_is_recorded_and_cleared_when_it_renews_again(
    billing_app: FastAPI,
    api: httpx2.AsyncClient,
    database: Database,
    student: uuid.UUID,
    ending: dict[str, Any],
) -> None:
    """A cancellation in billing settings keeps the plan `active`: the flag is what says it
    ends. Undone, it renews again. Neither is a transition, so neither writes a snapshot."""
    await _deliver(billing_app, api, database, CREATED, _subscription(student))
    assert await _ends(database, student) is False

    await _deliver(billing_app, api, database, UPDATED, _ending(student, **ending))
    assert await _ends(database, student) is True

    await _deliver(
        billing_app,
        api,
        database,
        UPDATED,
        _ending(student, cancel_at_period_end=False, cancel_at=None),
    )
    assert await _ends(database, student) is False
    assert await _reasons(database, student) == [TransitionReason.CHECKOUT]


async def test_a_plan_that_ends_is_no_longer_set_to_end(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """At its period end the plan is deleted and pauses: no card is paying, so nothing is "set
    to end" any more."""
    await _deliver(billing_app, api, database, CREATED, _ending(student, cancel_at_period_end=True))
    assert await _ends(database, student) is True

    await _deliver(billing_app, api, database, DELETED, _subscription(student, status="canceled"))

    _, status, _, _, _ = await _account(database, student)
    assert status is SubscriptionStatus.PAUSED
    assert await _ends(database, student) is False


# ------------------------------------------------- events delivered out of order ---


async def test_an_older_update_does_not_undo_a_newer_set_to_end(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """The student cancels in billing settings, then renews again; Stripe delivers the renewal
    before the cancellation. What was set last is what holds: the plan renews."""
    await _deliver_at(billing_app, api, database, CREATED, _subscription(student), T0)
    await _deliver_at(
        billing_app, api, database, UPDATED, _ending(student, cancel_at_period_end=False), T0 + 20
    )
    await _deliver_at(
        billing_app, api, database, UPDATED, _ending(student, cancel_at_period_end=True), T0 + 10
    )

    assert await _ends(database, student) is False


async def test_an_older_update_does_not_undo_a_newer_status(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """The plan ended (`canceled`), and an update from while it was still active arrives
    afterwards. The account stays paused; nothing is recorded for the stale event."""
    await _deliver_at(billing_app, api, database, CREATED, _subscription(student), T0)
    await _deliver_at(
        billing_app, api, database, UPDATED, _subscription(student, status="canceled"), T0 + 20
    )
    await _deliver_at(billing_app, api, database, UPDATED, _subscription(student), T0 + 10)

    _, status, _, _, _ = await _account(database, student)
    assert status is SubscriptionStatus.PAUSED
    assert await _reasons(database, student) == [
        TransitionReason.CHECKOUT,
        TransitionReason.CANCELLED,
    ]


async def test_an_older_update_does_not_undo_a_newer_tier(
    two_plan_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """Plus, then Max from billing settings; the update still naming Plus arrives last."""
    await _deliver_at(two_plan_app, api, database, CREATED, _subscription(student), T0)
    await _deliver_at(
        two_plan_app,
        api,
        database,
        UPDATED,
        _subscription(student, price_id=MAX_MONTHLY),
        T0 + 20,
    )
    await _deliver_at(two_plan_app, api, database, UPDATED, _subscription(student), T0 + 10)

    tier, status, _, _, _ = await _account(database, student)
    assert (tier, status) == (Tier.MAX, SubscriptionStatus.ACTIVE)


async def test_a_deleted_plan_is_not_revived_by_an_older_update(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """A deletion is the subscription's last event. An update from before it, delivered after
    it, must not make the ended plan active again."""
    await _deliver_at(billing_app, api, database, CREATED, _subscription(student), T0)
    await _deliver_at(
        billing_app, api, database, DELETED, _subscription(student, status="canceled"), T0 + 20
    )
    await _deliver_at(billing_app, api, database, UPDATED, _subscription(student), T0 + 10)

    _, status, _, _, _ = await _account(database, student)
    assert status is SubscriptionStatus.PAUSED


async def test_an_unpaid_creation_after_its_own_activation_changes_nothing(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """The `active` update is delivered first and applies the plan; the creation, from when the
    first payment had not completed yet, arrives after it. A creation precedes everything else
    about its subscription, so it cannot move the plan it already became."""
    await _deliver_at(billing_app, api, database, UPDATED, _subscription(student), T0 + 5)
    await _deliver_at(
        billing_app, api, database, CREATED, _subscription(student, status="incomplete"), T0
    )

    tier, status, _, subscription_id, _ = await _account(database, student)
    assert (tier, status, subscription_id) == (Tier.PLUS, SubscriptionStatus.ACTIVE, "sub_test_1")
    assert await _reasons(database, student) == [TransitionReason.CHECKOUT]


@pytest.mark.parametrize("cover", ["a-paused-plan", "a-seat"])
async def test_a_payment_that_completes_before_its_unpaid_creation_arrives_starts_the_plan(
    two_plan_app: FastAPI,
    api: httpx2.AsyncClient,
    database: Database,
    student: uuid.UUID,
    cover: str,
) -> None:
    """The account is on something else, so the `active` update named a subscription nothing
    knew and was ignored. The creation arriving after it applies it: the student has paid,
    and Stripe says nothing more about the plan until it renews."""
    if cover == "a-seat":
        _, keys = await _institution(database, tier=Tier.PLUS)
        await _on_seat(database, student, keys[0])
    else:
        await _paused_on_max(database, student)
    now = int(time.time())
    for event_type, status, created in ((UPDATED, "active", now + 5), (CREATED, "incomplete", now)):
        await _deliver_at(
            two_plan_app,
            api,
            database,
            event_type,
            _subscription(student, subscription_id="sub_new", status=status),
            created,
        )

    tier, status_now, _, subscription_id, _ = await _account(database, student)
    assert (tier, status_now, subscription_id) == (
        Tier.PLUS,
        SubscriptionStatus.ACTIVE,
        "sub_new",
    )
    assert await _pending(database, student) is None


@pytest.mark.parametrize(
    "order",
    [
        [(DELETED, "canceled", 20), (CREATED, "active", 0)],
        [(CREATED, "incomplete", 0), (DELETED, "canceled", 20), (UPDATED, "active", 5)],
    ],
    ids=["before-its-creation", "before-its-activation"],
)
async def test_a_subscription_that_ended_before_it_was_on_file_stays_ended(
    billing_app: FastAPI,
    api: httpx2.AsyncClient,
    database: Database,
    student: uuid.UUID,
    order: list[tuple[str, str, int]],
) -> None:
    """An event can be retried for days — a price this deployment did not configure yet — and
    be applied after the student has cancelled. The end that was processed meanwhile had no
    plan to end, and is applied with the plan: a plan nobody pays for is never left active."""
    now = int(time.time())
    for event_type, status, after in order:
        await _deliver_at(
            billing_app,
            api,
            database,
            event_type,
            _subscription(student, status=status),
            now + after,
        )

    tier, status_now, _, _, _ = await _account(database, student)
    assert (tier, status_now) == (Tier.PLUS, SubscriptionStatus.PAUSED)


async def test_a_second_unpaid_subscription_leaves_the_plan_in_force_alone(
    two_plan_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """While Plus is paid for, a second checkout's subscription is created unpaid. Plus is not
    paused; the new subscription is noted, and once it is paid it replaces Plus as any paid
    second subscription does."""
    await _deliver(two_plan_app, api, database, CREATED, _subscription(student))
    await _deliver(
        two_plan_app,
        api,
        database,
        CREATED,
        _subscription(
            student, subscription_id="sub_second", price_id=MAX_MONTHLY, status="incomplete"
        ),
    )

    tier, status, _, subscription_id, _ = await _account(database, student)
    assert (tier, status, subscription_id) == (Tier.PLUS, SubscriptionStatus.ACTIVE, "sub_test_1")
    assert await _reasons(database, student) == [TransitionReason.CHECKOUT]
    assert await _pending(database, student) == "sub_second"

    await _deliver(
        two_plan_app,
        api,
        database,
        UPDATED,
        _subscription(student, subscription_id="sub_second", price_id=MAX_MONTHLY),
    )

    tier, status, _, subscription_id, _ = await _account(database, student)
    assert (tier, status, subscription_id) == (Tier.MAX, SubscriptionStatus.ACTIVE, "sub_second")
    assert await _pending(database, student) is None
