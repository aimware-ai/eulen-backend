"""A deleted account's own plan ends with it (BLK-4), and so does a closed one's (§5.8).

Deleting an account used to leave a card plan renewing: nothing told Stripe, and a deleted
account cannot sign in to the billing portal to cancel it, so the student went on being charged
for a product they had left and had no way to stop. Now three paths end it, each safe to repeat:

- **The deletion itself** (`departure`). In the deletion's transaction a live seat-fallback
  consent is withdrawn, so no fallback can start a new charge; once it commits, Stripe is asked
  to end the plan at its period end (`end_plan`).
- **The departure sweep** (`sweep`), every `jobs.DEPARTURE_SWEEP_INTERVAL`: any deleted account
  whose plan in force is not one Stripe has confirmed it will end is asked again. That is what
  makes a Stripe outage at the moment of deletion a delay rather than a missed cancellation,
  and what ends a plan the account came to be on after it was deleted — a checkout opened
  before and completed after.
- **A webhook** (`jobs._process`): once a subscription event for a deleted account has
  committed, Stripe is asked to end the plan it names. An event that shows the recorded plan
  set to renew again first clears the record, in its own transaction
  (`service.EventProcessor`), so that request — and the sweep, if Stripe cannot be reached —
  asks again.

**An account an operator closed is treated the same**, by the sweep: its owner cannot use what the
next renewal would pay for. A suspended account's plan is left alone, because a suspension is meant
to end, and its owner can still cancel (`require_settling_principal`).

**At the period end, not now, and nothing refunded.** The student keeps what they paid for,
as a student who cancels does, and the plan ends at its period end as every cancellation in
Eulen does (founder, 2026-10-22). Stripe then sends `customer.subscription.deleted`, which
pauses the plan as any ending does.

**One cancellation, however often it is asked for.** Every request is `cancel_at_period_end`,
which a repeat leaves as it is, and the confirmation is recorded
(`Subscription.departure_end_requested_for`) so the sweep stops asking. Each attempt has a key
of its own (`idempotency_key`): Stripe answers a repeated key from its record of the first
request for a day, so one key for every attempt would let a plan set to renew again be
"ended" by a replay of the answer that preceded it, or let a failure be replayed for a day.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Final

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.models import User
from eulen.accounts.subscriptions import (
    PAYING_STATUSES,
    Subscription,
    personal_plan_in_force,
    resolve,
)
from eulen.billing.gateway import PaymentGateway, ProcessorNotConfiguredError
from eulen.billing.seats import withdraw_consent
from eulen.data.engine import Database

logger = logging.getLogger(__name__)

type Departure = Callable[
    [AsyncSession, uuid.UUID, datetime], Awaitable[Callable[[], Awaitable[None]]]
]
"""The account-deletion hook's shape (`eulen.accounts.service.AccountDeparture`)."""

SWEEP_BATCH: Final = 100
"""Accounts one page of the sweep reads; a bound, for `jobs.SWEEP_BATCH`'s reasons."""


def idempotency_key(subscription_id: str, attempt: str) -> str:
    """The key one attempt to end `subscription_id` goes under: the deletion's instant, the
    sweep's, or the webhook event that asked. A retry inside one attempt (the Stripe client's
    own) is the same request; another attempt is asked afresh."""
    return f"account-deletion:{subscription_id}:{attempt}"


async def end_plan(
    database: Database, gateway: PaymentGateway, user_id: uuid.UUID, *, attempt: str
) -> bool:
    """Have Stripe end a deleted account's plan at its period end, and record that it will.

    Stripe is called outside any transaction. Whether the plan is now recorded as ending —
    `False` where there is nothing to end (the account is still in use, or no plan of its own is
    in force, or it is already recorded) and where Stripe refused or could not be reached, which
    the sweep asks again.
    """
    async with database.session() as session:
        user = await session.get(User, user_id)
        if user is None or not user.has_left:
            return False
        subscription = await resolve(session, user_id)
        subscription_id = subscription.stripe_subscription_id
        if (
            subscription_id is None
            or not personal_plan_in_force(subscription)
            or subscription.departure_end_requested_for == subscription_id
        ):
            return False
    try:
        ended = await gateway.end_at_period_end(
            subscription_id, idempotency_key=idempotency_key(subscription_id, attempt)
        )
    except ProcessorNotConfiguredError:
        logger.error(
            "A deleted account's plan could not be ended: no payment processor is configured",
            extra={"user_id": str(user_id)},
        )
        return False
    if not ended:
        return False
    async with database.session() as session:
        subscription = await resolve(session, user_id, for_update=True)
        if subscription.stripe_subscription_id != subscription_id:
            # The account moved to another plan while Stripe answered; the sweep ends that one.
            return False
        subscription.departure_end_requested_for = subscription_id
    logger.info(
        "A deleted account's plan was set to end at its period end",
        extra={"user_id": str(user_id)},
    )
    return True


def departure(database: Database, gateway: PaymentGateway) -> Departure:
    """Billing's part in an account deletion (`accounts.service.register_departure`)."""

    async def leave(
        session: AsyncSession, user_id: uuid.UUID, at: datetime
    ) -> Callable[[], Awaitable[None]]:
        # In the deletion's own transaction: a deleted account must never be charged a seat's
        # fallback, and the seat sweep reads a live consent as permission to.
        await withdraw_consent(session, user_id, at=at)

        async def after() -> None:
            await end_plan(database, gateway, user_id, attempt=at.isoformat())

        return after

    return leave


async def sweep(database: Database, gateway: PaymentGateway, now: datetime, deadline: float) -> int:
    """End the plans of deleted accounts that Stripe has not yet confirmed will end, until
    `deadline` (a `time.monotonic` instant). How many it ended."""
    pending = (
        select(Subscription.user_id)
        .join(User, User.id == Subscription.user_id)
        .where(or_(User.deleted_at.is_not(None), User.closed_at.is_not(None)))
        .where(Subscription.stripe_subscription_id.is_not(None))
        .where(Subscription.status.in_(PAYING_STATUSES))
        .where(
            Subscription.departure_end_requested_for.is_distinct_from(
                Subscription.stripe_subscription_id
            )
        )
        .order_by(Subscription.user_id)
        .limit(SWEEP_BATCH)
    )
    ended = 0
    after: uuid.UUID | None = None
    while time.monotonic() < deadline:
        statement = pending if after is None else pending.where(Subscription.user_id > after)
        async with database.session() as session:
            users = list((await session.execute(statement)).scalars())
        for user_id in users:
            if time.monotonic() >= deadline:
                return ended
            if await end_plan(database, gateway, user_id, attempt=now.isoformat()):
                ended += 1
        if len(users) < SWEEP_BATCH:
            break
        after = users[-1]
    return ended


__all__ = ["SWEEP_BATCH", "departure", "end_plan", "idempotency_key", "sweep"]
