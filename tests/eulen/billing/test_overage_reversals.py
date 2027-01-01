"""What a purchase of overage credits costs its buyer to collect and to reverse (§18.7).
**[DECIDED — founder, 2026-09-27]**

The buyer bears the processor's fee: a grant is what Stripe settled, not what it charged. A
refund takes back the refunded share of the credits; a dispute holds back the disputed share
until it closes — returned if Eulen wins, kept if it loses, and a lost dispute ends the
account's overage purchases. Credits already spent leave the balance negative, which admits
nothing until a purchase repays it. Every move goes through the bucket engine, so the live
Redis balance and its Postgres mirror agree.
"""

from __future__ import annotations

import itertools
import json
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI
from sqlalchemy import select

from eulen.accounts.buckets import overage_purchases_blocked
from eulen.accounts.dependencies import STATE_ATTRIBUTE as ACCOUNTS_STATE
from eulen.accounts.dependencies import AccountsRuntime
from eulen.accounts.metering import OverageBalance, Pool
from eulen.billing.factories import build_stripe_gateway
from eulen.billing.models import OveragePurchase
from eulen.billing.runtime import STATE_ATTRIBUTE as BILLING_STATE
from eulen.billing.runtime import BillingRuntime
from eulen.data.engine import Database
from tests.conftest import bearer, stripe_signature
from tests.eulen.billing.test_webhook import (
    _run,
    billing_app,
    checkout_object,
    envelope,
    post,
    student,
)

__all__ = ["billing_app", "student"]  # fixtures, imported so this module can request them

pytestmark = pytest.mark.usefixtures("api_app")

GRANT = Decimal("3360.714285")
"""$5.00 settled at a 5.9% fee, at $0.0014 a credit (`test_webhook.NET_RATIO`)."""

HALF = Decimal("1680.357143")
"""What reversing half of the payment takes back: rounded up, in Eulen's favour."""


def runtime_settings(app: FastAPI) -> Any:
    accounts = getattr(app.state, ACCOUNTS_STATE)
    assert isinstance(accounts, AccountsRuntime)
    return accounts.settings


async def _deliver(
    app: FastAPI, api: httpx2.AsyncClient, database: Database, event_type: str, obj: Any
) -> None:
    payload = envelope(event_type, obj)
    await post(api, payload, stripe_signature(payload))
    assert await _run(app, database, json.loads(payload)["id"])


async def _balance(database: Database, user_id: uuid.UUID) -> Decimal:
    async with database.session() as session:
        row = (
            await session.execute(select(OverageBalance).where(OverageBalance.user_id == user_id))
        ).scalar_one()
        return row.balance


async def _purchase(
    app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> str:
    """A paid $5.00 overage checkout, granted; returns its payment intent."""
    checkout = checkout_object(
        student, purpose="overage", amount_total=500, session_id=f"cs_{uuid.uuid4().hex}"
    )
    await _deliver(app, api, database, "checkout.session.completed", checkout)
    return str(checkout["payment_intent"])


def _charge(payment_intent: str, *, refunded: int) -> dict[str, Any]:
    return {
        "id": f"ch_{payment_intent}",
        "object": "charge",
        "payment_intent": payment_intent,
        "amount": 500,
        "amount_refunded": refunded,
        "refunded": refunded == 500,
    }


def _dispute(payment_intent: str, *, amount: int, status: str, number: int = 1) -> dict[str, Any]:
    return {
        "id": f"dp_{number}_{payment_intent}",
        "object": "dispute",
        "payment_intent": payment_intent,
        "charge": f"ch_{payment_intent}",
        "amount": amount,
        "status": status,
    }


@pytest.fixture
def charges(billing_app: FastAPI) -> None:
    """The disputed charge's amount, as Stripe reports it — the gateway holds no API key."""
    runtime = getattr(billing_app.state, BILLING_STATE)
    assert isinstance(runtime, BillingRuntime)

    async def amount(_charge_id: str, _currency: str | None) -> int | None:
        return 500

    runtime.gateway.charge_amount_minor = amount  # type: ignore[method-assign, assignment]


# ------------------------------------------------------------------------- the grant ---


async def test_the_grant_is_net_of_the_processors_fee(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    await _purchase(billing_app, api, database, student)

    assert await _balance(database, student) == GRANT


async def test_an_unpaid_checkout_grants_nothing_until_its_payment_clears(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """A bank debit completes the session before the money moves: the grant waits for
    `async_payment_succeeded`, or a payment that later fails would have bought credits."""
    checkout = checkout_object(student, purpose="overage", amount_total=500, session_id="cs_ach")
    checkout["payment_status"] = "unpaid"

    await _deliver(billing_app, api, database, "checkout.session.completed", checkout)
    async with database.session() as session:
        granted = (await session.execute(select(OveragePurchase))).scalars().all()
    assert granted == []

    checkout["payment_status"] = "paid"
    await _deliver(billing_app, api, database, "checkout.session.async_payment_succeeded", checkout)
    assert await _balance(database, student) == GRANT


# ------------------------------------------------------------------------ the refund ---


async def test_a_partial_refund_takes_back_its_share_once(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    payment = await _purchase(billing_app, api, database, student)

    await _deliver(billing_app, api, database, "charge.refunded", _charge(payment, refunded=250))
    half = await _balance(database, student)
    # Stripe reports the cumulative refund, so a redelivery moves nothing twice.
    await _deliver(billing_app, api, database, "charge.refunded", _charge(payment, refunded=250))
    again = await _balance(database, student)
    await _deliver(billing_app, api, database, "charge.refunded", _charge(payment, refunded=500))

    # Rounded up in Eulen's favour, to the ledger's precision.
    assert half == GRANT - Decimal("1680.357143")
    assert again == half
    assert await _balance(database, student) == 0


async def test_a_refund_of_spent_credits_leaves_the_balance_negative(
    billing_app: FastAPI,
    api: httpx2.AsyncClient,
    database: Database,
    student: uuid.UUID,
) -> None:
    """The debt is the buyer's and is repaid by their next purchase, not forgiven."""
    payment = await _purchase(billing_app, api, database, student)
    accounts = getattr(billing_app.state, ACCOUNTS_STATE)
    assert isinstance(accounts, AccountsRuntime)
    # The buyer's action drew 3,000 of the purchased credits and settled against them:
    # the movement a settle leaves on the overage ledger (`settle:{reservation}`), landed
    # here by name rather than through a whole action the refund arithmetic does not need.
    async with database.session() as session:
        assert await accounts.credits.movements.queue(
            session,
            op_id=f"settle:{uuid.uuid4()}",
            user_id=student,
            pool=Pool.GENERAL,
            amount=-Decimal(3000),
            from_overage=True,
            at=datetime.now(UTC),
        )

    await _deliver(billing_app, api, database, "charge.refunded", _charge(payment, refunded=500))

    assert await _balance(database, student) == Decimal(-3000)


async def test_a_subscription_charge_refunded_moves_no_credits(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    await _purchase(billing_app, api, database, student)

    await _deliver(
        billing_app, api, database, "charge.refunded", _charge("pi_a_subscription", refunded=500)
    )

    assert await _balance(database, student) == GRANT


# ----------------------------------------------------------------------- the dispute ---


@pytest.mark.usefixtures("charges")
async def test_a_dispute_holds_back_its_share_and_a_win_returns_it(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    payment = await _purchase(billing_app, api, database, student)

    await _deliver(
        billing_app,
        api,
        database,
        "charge.dispute.created",
        _dispute(payment, amount=500, status="needs_response"),
    )
    held = await _balance(database, student)
    await _deliver(
        billing_app,
        api,
        database,
        "charge.dispute.closed",
        _dispute(payment, amount=500, status="won"),
    )

    assert held == 0
    assert await _balance(database, student) == GRANT
    async with database.session() as session:
        assert not await overage_purchases_blocked(session, student)


@pytest.mark.usefixtures("charges")
async def test_a_lost_dispute_keeps_the_credits_and_ends_overage_purchases(
    billing_app: FastAPI,
    api: httpx2.AsyncClient,
    database: Database,
    student: uuid.UUID,
    identity: Any,
) -> None:
    payment = await _purchase(billing_app, api, database, student)
    await _deliver(
        billing_app,
        api,
        database,
        "charge.dispute.created",
        _dispute(payment, amount=250, status="needs_response"),
    )
    await _deliver(
        billing_app,
        api,
        database,
        "charge.dispute.closed",
        _dispute(payment, amount=250, status="lost"),
    )

    assert await _balance(database, student) == GRANT - Decimal("1680.357143")
    async with database.session() as session:
        assert await overage_purchases_blocked(session, student)

    # A deployment that does sell overage: the refusal is the account's, and it comes
    # before any call to Stripe could be made.
    runtime = getattr(billing_app.state, BILLING_STATE)
    assert isinstance(runtime, BillingRuntime)
    selling = build_stripe_gateway(
        runtime_settings(billing_app).model_copy(
            update={
                "stripe_secret_key": "sk_test_never_called",
                "stripe_price_overage_credits": "price_overage_test",
                "billing_checkout_success_url": "https://app.eulen.ai/billing/done",
                "billing_checkout_cancel_url": "https://app.eulen.ai/billing/cancelled",
            }
        ),
        billing_app.state.redis,
    )
    setattr(billing_app.state, BILLING_STATE, replace(runtime, gateway=selling))

    refused = await api.post("/v1/billing/overage", headers=bearer("student-token"))
    assert refused.status_code == 403, refused.text
    assert refused.json()["error"]["code"] == "overage_unavailable"


@pytest.mark.usefixtures("charges")
async def test_credits_refunded_while_disputed_are_not_returned_by_the_dispute(
    billing_app: FastAPI, api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """A bank's inquiry is settled by refunding the payment, and then closes without becoming
    a chargeback. The inquiry already held every credit, so the refund moves none — and the
    close must not hand back credits whose money was returned."""
    payment = await _purchase(billing_app, api, database, student)
    for event_type, obj in (
        (
            "charge.dispute.created",
            _dispute(payment, amount=500, status="warning_needs_response"),
        ),
        ("charge.refunded", _charge(payment, refunded=500)),
        ("charge.dispute.closed", _dispute(payment, amount=500, status="warning_closed")),
    ):
        await _deliver(billing_app, api, database, event_type, obj)
        assert await _balance(database, student) == 0


@pytest.mark.usefixtures("charges")
@pytest.mark.parametrize(("status", "left"), [("won", GRANT), ("lost", Decimal(0))])
async def test_a_payment_disputed_again_is_held_and_settled_again(
    billing_app: FastAPI,
    api: httpx2.AsyncClient,
    database: Database,
    student: uuid.UUID,
    status: str,
    left: Decimal,
) -> None:
    """The first dispute was won and its credits returned. A second one of the same payment
    takes them again, and its own outcome decides."""
    payment = await _purchase(billing_app, api, database, student)
    for number, closed in ((1, "won"), (2, status)):
        await _deliver(
            billing_app,
            api,
            database,
            "charge.dispute.created",
            _dispute(payment, amount=500, status="needs_response", number=number),
        )
        assert await _balance(database, student) == 0
        await _deliver(
            billing_app,
            api,
            database,
            "charge.dispute.closed",
            _dispute(payment, amount=500, status=closed, number=number),
        )

    assert await _balance(database, student) == left


# ------------------------------------------------- events delivered out of order ---


def _story(student: uuid.UUID, *, closed: str) -> list[tuple[str, dict[str, Any]]]:
    """One payment, half refunded and wholly disputed: its four events, as they happened."""
    checkout = checkout_object(
        student, purpose="overage", amount_total=500, session_id=f"cs_{uuid.uuid4().hex}"
    )
    payment = str(checkout["payment_intent"])
    return [
        ("checkout.session.completed", checkout),
        ("charge.refunded", _charge(payment, refunded=250)),
        ("charge.dispute.created", _dispute(payment, amount=500, status="needs_response")),
        ("charge.dispute.closed", _dispute(payment, amount=500, status=closed)),
    ]


@pytest.mark.usefixtures("charges")
@pytest.mark.parametrize(
    ("closed", "left"), [("warning_closed", GRANT - HALF), ("lost", Decimal(0))]
)
async def test_a_payments_events_come_to_the_same_in_any_order(
    billing_app: FastAPI,
    api: httpx2.AsyncClient,
    database: Database,
    student: uuid.UUID,
    closed: str,
    left: Decimal,
) -> None:
    """A grant waits for its charge to settle and any event may be retried for hours, so a
    refund or a dispute can be processed before the purchase it is about, and a dispute's
    close before its opening."""
    for number, order in enumerate(itertools.permutations(range(4)), start=1):
        story = _story(student, closed=closed)
        for step in order:
            await _deliver(billing_app, api, database, *story[step])
        assert await _balance(database, student) == left * number, order

    async with database.session() as session:
        assert await overage_purchases_blocked(session, student) is (closed == "lost")
