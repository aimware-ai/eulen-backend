"""A granted plan and Stripe's events: what replaces it, and what must not move it (§19.7).

An account on a plan staff gave free is on no Stripe subscription. Two things can still arrive
about it. **A plan the person buys** replaces the grant: its creation, or the first entitled event
of a subscription created unpaid. **Everything else is about a subscription the account has
left** — an update, a renewal, a failed charge, a cancellation, a late invoice — and must change
nothing: the row holds no subscription id after a grant, so without a guard the event's id would
be adopted and its status applied. A seat's card fallback is the third: it never replaces a grant,
and one charged for a granted account is ended at its period end.

The same harnesses as `test_webhook.py` and `test_seat_lifecycle.py`: the real receiver and
processor over real Postgres, and the real seat sweep with Stripe's answers scripted.
"""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime

import httpx2
import pytest
from fastapi import FastAPI

from eulen.accounts import grants
from eulen.accounts.subscriptions import (
    GrantEndCause,
    PlanGrant,
    SubscriptionStatus,
    Tier,
    TransitionReason,
    resolve,
)
from eulen.billing.models import SeatFallbackState
from eulen.billing.service import (
    METADATA_PURPOSE,
    METADATA_SEAT_FALLBACK,
    PURPOSE_SEAT_FALLBACK,
)
from eulen.data.engine import Database
from eulen.data.redis import RedisConnection
from tests.eulen.billing.test_seat_lifecycle import (
    FALLBACK,
    ScriptedGateway,
    after,
    charges,
    consented,
    gateway,
    lifecycle,
    seated,
    told,
)
from tests.eulen.billing.test_seat_lifecycle import plan as stored_plan
from tests.eulen.billing.test_seat_webhooks import _charge, _expire
from tests.eulen.billing.test_subscription_identity import (
    _account,
    _deliver,
    _invoice,
    _reasons,
    _subscription,
)
from tests.eulen.billing.test_webhook import billing_app, student

__all__ = ["billing_app", "gateway", "student"]  # fixtures this module requests

pytestmark = pytest.mark.usefixtures("api_app", "emails_are_written")

STAFF = "staff@aimware.test"
WHY = "Ticket T-88"


async def _granted(
    database: Database,
    user_id: uuid.UUID,
    *,
    tier: Tier = Tier.MAX,
    now: datetime | None = None,
) -> None:
    async with database.session() as session:
        subscription = await resolve(session, user_id)
        assert await grants.grant(
            session,
            user_id,
            tier=tier,
            expires_at=None,
            operator=STAFF,
            reason=WHY,
            stripe_customer_asked=subscription.stripe_customer_id,
            now=now or datetime.now(UTC),
        )


async def _grant_rows(database: Database, user_id: uuid.UUID) -> list[PlanGrant]:
    async with database.session() as session:
        rows = list(await grants.history(session, user_id))
        session.expunge_all()
        return rows


async def _still_granted(database: Database, user_id: uuid.UUID) -> None:
    """The account is exactly as the grant left it: Max, granted, on no Stripe subscription,
    its grant open and its plan history the grant alone."""
    tier, status, _, subscription_id, _ = await _account(database, user_id)
    assert (tier, status, subscription_id) == (Tier.MAX, SubscriptionStatus.GRANTED, None)
    [row] = await _grant_rows(database, user_id)
    assert row.ended_at is None
    assert await _reasons(database, user_id) == [TransitionReason.GRANTED]


# ------------------------------------------------------ a plan the person buys ---


async def test_a_checkout_on_a_granted_account_replaces_the_grant(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """The person bought a plan of their own. Its creation starts it: the plan is theirs, paid
    by card, and the grant is closed as replaced."""
    await _granted(database, student)

    await _deliver(
        billing_app, api, database, "customer.subscription.created", _subscription(student)
    )

    tier, status, customer, subscription_id, _ = await _account(database, student)
    assert (tier, status) == (Tier.PLUS, SubscriptionStatus.ACTIVE)
    assert (customer, subscription_id) == ("cus_test_1", "sub_test_1")
    [row] = await _grant_rows(database, student)
    assert row.ended_at is not None
    assert (row.end_cause, row.ended_by, row.end_reason) == (
        GrantEndCause.REPLACED.value,
        None,
        "Replaced by another plan (checkout).",
    )
    assert await _reasons(database, student) == [
        TransitionReason.GRANTED,
        TransitionReason.CHECKOUT,
    ]


async def test_a_subscription_created_unpaid_replaces_the_grant_only_once_it_is_paid(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """Stripe creates a subscription before its first payment completes. Until it does, the
    grant stands; the first entitled event then starts the plan as its creation would have."""
    await _granted(database, student)

    await _deliver(
        billing_app,
        api,
        database,
        "customer.subscription.created",
        _subscription(student, status="incomplete"),
    )
    await _still_granted(database, student)

    await _deliver(
        billing_app, api, database, "customer.subscription.updated", _subscription(student)
    )

    tier, status, _, subscription_id, _ = await _account(database, student)
    assert (tier, status, subscription_id) == (Tier.PLUS, SubscriptionStatus.ACTIVE, "sub_test_1")
    [row] = await _grant_rows(database, student)
    assert row.end_cause == GrantEndCause.REPLACED.value


# ---------------------------------- events about a subscription the account left ---


@pytest.mark.parametrize("status", ["active", "past_due", "canceled"])
async def test_an_update_to_an_old_subscription_does_not_move_a_granted_account(
    billing_app: FastAPI,
    api: httpx2.AsyncClient,
    database: Database,
    student: uuid.UUID,
    status: str,
) -> None:
    """A renewal, a failed charge or a cancellation of a subscription that ended before the
    grant. The row names no subscription, so unguarded the event's would be adopted and the
    account put on a card plan nobody bought, or paused."""
    await _granted(database, student)

    await _deliver(
        billing_app,
        api,
        database,
        "customer.subscription.updated",
        _subscription(student, subscription_id="sub_old", status=status),
    )

    await _still_granted(database, student)


async def test_the_deletion_of_an_old_subscription_does_not_pause_a_granted_account(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    await _granted(database, student)

    await _deliver(
        billing_app,
        api,
        database,
        "customer.subscription.deleted",
        _subscription(student, subscription_id="sub_old", status="canceled"),
    )

    await _still_granted(database, student)


@pytest.mark.parametrize("event_type", ["invoice.paid", "invoice.payment_failed"])
async def test_a_late_invoice_does_not_move_a_granted_account(
    billing_app: FastAPI,
    api: httpx2.AsyncClient,
    database: Database,
    student: uuid.UUID,
    event_type: str,
) -> None:
    await _granted(database, student)

    await _deliver(
        billing_app,
        api,
        database,
        event_type,
        _invoice(student, period_end=int(time.time()) + 86_400, subscription_id="sub_old"),
    )

    await _still_granted(database, student)


# ------------------------------------------------------------ a seat's fallback ---


async def test_a_fallback_charged_while_the_account_was_being_granted_is_not_applied_and_ends(
    database: Database, gateway: ScriptedGateway, redis: RedisConnection
) -> None:
    """The seat's term had passed and its card fallback was in flight when staff granted the
    account a plan. The grant stays in force — a fallback never replaces other cover — and the
    fallback is ended at its period end in the same sweep, so no card is charged beside a free
    plan."""
    holder = await seated(database)
    await consented(database, holder)
    await told(database, holder)

    async def staff_grant() -> None:
        await _granted(database, holder.user_id, now=after(holder))

    gateway.during = staff_grant
    report = await lifecycle(database, gateway, redis, enabled=True).sweep(after(holder))

    (charge,) = await charges(database, holder.seat_id)
    assert charge.state is SeatFallbackState.CHARGED
    tier, status, _, subscription_id, _ = await stored_plan(database, holder.user_id)
    assert (tier, status, subscription_id) == (Tier.MAX, SubscriptionStatus.GRANTED, None)
    [row] = await _grant_rows(database, holder.user_id)
    assert row.ended_at is None
    assert report.fallbacks_ended == 1
    assert gateway.ended == [(FALLBACK, f"{charge.idempotency_key}:end")]


async def test_a_fallbacks_webhook_does_not_replace_a_grant_and_the_sweep_ends_the_fallback(
    billing_app: FastAPI,
    api: httpx2.AsyncClient,
    database: Database,
    gateway: ScriptedGateway,
    redis: RedisConnection,
) -> None:
    """The webhook is the fallback's second author, and holds the same line: the charge is
    settled, because it was paid, and the granted plan is left as it is. The next seat sweep
    finds a charged fallback beside a granted plan and ends it at its period end."""
    holder = await seated(database)
    await _expire(database, holder.seat_id)
    await _granted(database, holder.user_id)
    charge_id = await _charge(database, holder.seat_id, SeatFallbackState.PENDING)
    fallback = _subscription(holder.user_id, subscription_id=FALLBACK)
    fallback["metadata"] |= {
        METADATA_PURPOSE: PURPOSE_SEAT_FALLBACK,
        METADATA_SEAT_FALLBACK: str(charge_id),
    }

    await _deliver(billing_app, api, database, "customer.subscription.created", fallback)

    tier, status, _, subscription_id, _ = await _account(database, holder.user_id)
    assert (tier, status, subscription_id) == (Tier.MAX, SubscriptionStatus.GRANTED, None)
    [row] = await _grant_rows(database, holder.user_id)
    assert row.ended_at is None
    (charge,) = await charges(database, holder.seat_id)
    assert charge.state is SeatFallbackState.CHARGED
    assert charge.stripe_subscription_id == FALLBACK

    report = await lifecycle(database, gateway, redis, enabled=True).sweep(datetime.now(UTC))

    assert report.fallbacks_ended == 1
    assert gateway.ended == [(FALLBACK, f"{charge.idempotency_key}:end")]
    again = await lifecycle(database, gateway, redis, enabled=True).sweep(datetime.now(UTC))
    assert again.fallbacks_ended == 0
