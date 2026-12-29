"""Plans staff give free: giving one, ending one, and the ones whose time has come (§19.7).

A grant puts an account on Plus, Pro or Max with exactly that plan's features and limits, and
nobody pays: no Stripe object is created and nothing here is revenue. `subscriptions.status` is
`granted` for as long as the grant is open, and `plan_grants` says who gave it, why, until when,
and how it ended.

**A grant never sits on top of a plan somebody pays for.** It is refused while a card plan is in
force or the account is on a seat its institution still pays for (`refusal`), because the grant
would hide a plan that goes on charging. Whether Stripe holds a subscription this backend's row
does not show is the caller's question (`eulen.billing.account_admin`): `accounts` never asks
Stripe.

**It ends in one of three ways**, each recorded on its row: staff revoke it, its date passes
(`sweep`), or another plan takes its place (`subscriptions.transition`). Ended by staff or by its
date, the account returns to the seat it holds if that seat is still paid for. Otherwise what it
may use is Idle's: paused on its seat where the seat's term has passed, so the institution's
renewal resumes it, and on Idle where it holds none (`_end`). Nothing the account holds is
touched: what it may use is worked out from the plan when it is used (§32.58).

**Nobody is emailed or notified** about a grant, a revocation or an expiry (founder, 2026-12-28).
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from datetime import datetime
from enum import StrEnum
from typing import Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.institutions import cover, held_seat, lapsed_seat
from eulen.accounts.ledger import lock_account
from eulen.accounts.subscriptions import (
    GrantEndCause,
    PlanGrant,
    Subscription,
    SubscriptionStatus,
    Tier,
    TransitionReason,
    close_grant,
    personal_plan_in_force,
    resolve,
    stored_row,
    transition,
)
from eulen.data.engine import Database

logger = logging.getLogger(__name__)

SWEEP_BATCH: Final = 100
"""Accounts one page of the expiry sweep reads."""

DELETED: Final = "The account was deleted."
"""`plan_grants.end_reason` of a grant its account's deletion ended."""


class Refusal(StrEnum):
    """Why an account cannot be given a plan now."""

    CARD_PLAN_IN_FORCE = "card_plan_in_force"
    """A plan the person pays for by card is in force, set to end or not."""

    SEAT_IN_FORCE = "seat_in_force"
    """The account is on a seat its institution still pays for."""

    CUSTOMER_CHANGED = "customer_changed"
    """The account's Stripe customer is not the one the caller asked Stripe about: a checkout
    began meanwhile, so what Stripe holds for it is unknown."""


class UnknownAccountError(LookupError):
    """No account has this id, or the person has deleted it."""


class GrantRefusedError(Exception):
    """The account cannot be given a plan now; `refusal` says why."""

    def __init__(self, refusal: Refusal) -> None:
        super().__init__(refusal.value)
        self.refusal = refusal


class GrantSweepError(Exception):
    """The sweep ended `ended` expired grants and could not end `failed` others, each of them
    logged with its account."""

    def __init__(self, *, ended: int, failed: int) -> None:
        super().__init__(f"{failed} expired grants could not be ended; {ended} were")
        self.ended = ended
        self.failed = failed


async def refusal(
    session: AsyncSession, subscription: Subscription, *, now: datetime
) -> Refusal | None:
    """Why this account's own plan rules out a grant, or `None` where it does not."""
    if personal_plan_in_force(subscription):
        return Refusal.CARD_PLAN_IN_FORCE
    if (
        subscription.status is SubscriptionStatus.INSTITUTIONAL
        and await held_seat(session, subscription, now=now) is not None
    ):
        return Refusal.SEAT_IN_FORCE
    return None


async def open_grant(session: AsyncSession, user_id: uuid.UUID) -> PlanGrant | None:
    """The grant the account is on, or `None`."""
    found = await session.scalars(
        select(PlanGrant).where(PlanGrant.user_id == user_id, PlanGrant.ended_at.is_(None))
    )
    return found.first()


def is_repeat(current: PlanGrant | None, *, tier: Tier, expires_at: datetime | None) -> bool:
    """Whether granting `tier` until `expires_at` is the grant the account is already on: the
    repeat that changes and records nothing."""
    return current is not None and current.tier is tier and current.expires_at == expires_at


async def history(session: AsyncSession, user_id: uuid.UUID) -> Sequence[PlanGrant]:
    """Every grant the account was ever given, newest first."""
    found = await session.scalars(
        select(PlanGrant)
        .where(PlanGrant.user_id == user_id)
        .order_by(PlanGrant.created_at.desc(), PlanGrant.id)
    )
    return found.all()


async def grant(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    tier: Tier,
    expires_at: datetime | None,
    operator: str,
    reason: str,
    stripe_customer_asked: str | None,
    now: datetime,
) -> bool:
    """Give the account `tier` free until `expires_at`, or until revoked where that is `None`.
    Whether anything changed.

    The account's row and its plan are locked, and what rules a grant out is asked again under
    those locks, so a checkout or a key that landed while the caller was asking Stripe is seen.
    `stripe_customer_asked` is the customer the caller asked Stripe about, `None` where the plan
    named none.

    A grant given to an account already on one replaces it: the old row is closed as replaced by
    `operator`. The same plan until the same date changes and records nothing.

    The plan keeps its Stripe customer and loses its Stripe subscription: a later event about a
    subscription that had ended must find nothing here to match (`billing.service`).
    """
    if tier is Tier.IDLE:
        raise ValueError("a grant is of Plus, Pro or Max")
    if expires_at is not None and expires_at <= now:
        raise ValueError("a grant ends in the future, or not at all")
    if not await lock_account(session, user_id):
        raise UnknownAccountError(str(user_id))
    subscription, _ = await stored_row(session, user_id)
    if subscription.stripe_customer_id != stripe_customer_asked:
        raise GrantRefusedError(Refusal.CUSTOMER_CHANGED)
    refused = await refusal(session, subscription, now=now)
    if refused is not None:
        raise GrantRefusedError(refused)

    if is_repeat(await open_grant(session, user_id), tier=tier, expires_at=expires_at):
        return False
    await close_grant(
        session, user_id, cause=GrantEndCause.REPLACED, at=now, by=operator, reason=reason
    )
    session.add(
        PlanGrant(
            user_id=user_id, tier=tier, expires_at=expires_at, granted_by=operator, reason=reason
        )
    )
    await session.flush()
    await transition(
        session,
        user_id,
        tier=tier,
        status=SubscriptionStatus.GRANTED,
        reason=TransitionReason.GRANTED,
        at=now,
        clear_stripe_subscription=True,
    )
    # Set, not passed: `transition` carries an interval forward and clears the period with the
    # subscription. A grant is not billed, and its period is its own date.
    subscription.billing_interval = None
    subscription.current_period_end = expires_at
    await session.flush()
    logger.info(
        "A plan was granted",
        extra={"user_id": str(user_id), "to_tier": tier.value, "operator": operator},
    )
    return True


async def _end(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    cause: GrantEndCause,
    by: str | None,
    reason: str | None,
    at: datetime,
) -> bool:
    """Close the account's open grant and move its plan. Whether it had one.

    Where the plan goes is decided by the seat its row names, if this account redeemed one:

    - **Still paid for**: back onto it (`SEAT_RESUMED`).
    - **Past its term**: paused on it, exactly as the seat sweep leaves a holder whose term ran
      out (`institutions.pause_ended`): the institution's tier and interval, the seat's own
      date, the seat still named. A renewal resumes the holders it finds paused on a seat
      (`institutions.renew`) and a key is refused to an account whose seat is paid for again
      (`billing.router`), so an account left on Idle with the seat still on its row would be
      resumed by nothing and could redeem nothing. Not written through `pause_ended` itself:
      that keeps the tier on the row, which here is the grant's, and records `SEAT_LAPSED`.
    - **None**: to Idle.

    What the account may use is Idle's in the last two alike (§32.58), and nothing it holds is
    touched. The plan's history says the grant ended, whichever it was.
    """
    subscription = await resolve(session, user_id, for_update=True)
    if not await close_grant(session, user_id, cause=cause, at=at, by=by, reason=reason):
        return False
    ended = (
        TransitionReason.GRANT_EXPIRED
        if cause is GrantEndCause.EXPIRED
        else TransitionReason.GRANT_REVOKED
    )
    held = await held_seat(session, subscription, now=at)
    lapsed = None if held is not None else await lapsed_seat(session, subscription, now=at)
    if held is not None:
        await cover(session, user_id, held, reason=TransitionReason.SEAT_RESUMED, at=at)
    elif lapsed is not None:
        await transition(
            session,
            user_id,
            tier=lapsed.institution.tier,
            status=SubscriptionStatus.PAUSED,
            reason=ended,
            at=at,
            billing_interval=lapsed.institution.billing_interval,
        )
        subscription.current_period_end = lapsed.seat.paid_through
        await session.flush()
    else:
        await transition(
            session, user_id, tier=Tier.IDLE, status=SubscriptionStatus.ACTIVE, reason=ended, at=at
        )
        subscription.current_period_end = None
        await session.flush()
    logger.info("A granted plan ended", extra={"user_id": str(user_id), "end_cause": cause.value})
    return True


async def revoke(
    session: AsyncSession, user_id: uuid.UUID, *, operator: str, reason: str, now: datetime
) -> bool:
    """End the account's grant now, on a staff member's word. `False` where it has none."""
    if not await lock_account(session, user_id):
        raise UnknownAccountError(str(user_id))
    return await _end(
        session, user_id, cause=GrantEndCause.REVOKED, by=operator, reason=reason, at=now
    )


async def end_for_deletion(session: AsyncSession, user_id: uuid.UUID, at: datetime) -> None:
    """End a deleted account's grant, in the deletion's own transaction (`service.soft_delete`).

    Deleting an account ends its plan, and a grant has no paid period to run out. It also keeps
    every open grant on an account staff can still reach, which a rollback past the migration
    that added `granted` depends on (`OPERATIONS.md` §8).
    """
    await _end(session, user_id, cause=GrantEndCause.REVOKED, by=None, reason=DELETED, at=at)


async def _expire(session: AsyncSession, user_id: uuid.UUID, now: datetime) -> bool:
    """End the account's grant if its date has passed, asked again under the plan's lock: it may
    have been revoked, replaced or given a later date since the sweep read it."""
    await resolve(session, user_id, for_update=True)
    current = await open_grant(session, user_id)
    if current is None or current.expires_at is None or current.expires_at > now:
        return False
    return await _end(session, user_id, cause=GrantEndCause.EXPIRED, by=None, reason=None, at=now)


async def sweep(database: Database, now: datetime) -> int:
    """End every grant whose date has passed, each account in a transaction of its own. How
    many it ended.

    **One account that fails does not stop the rest**, as one seat does not stop the seat sweep
    (`billing.seats`). The accounts are read in the order of their ids, so a failure that ended
    the run would end every later run at the same account, and nobody after it would lose an
    expired grant. Its transaction rolls back, it is logged with its account, and once every
    other account has been tried the run raises `GrantSweepError`: the job fails, and says so.
    """
    due = (
        select(PlanGrant.user_id)
        .where(PlanGrant.ended_at.is_(None), PlanGrant.expires_at <= now)
        .order_by(PlanGrant.user_id)
        .limit(SWEEP_BATCH)
    )
    ended = 0
    failed = 0
    after: uuid.UUID | None = None
    while True:
        statement = due if after is None else due.where(PlanGrant.user_id > after)
        async with database.session() as session:
            users = list((await session.scalars(statement)).all())
        for user_id in users:
            try:
                async with database.session() as session:
                    if await _expire(session, user_id, now):
                        ended += 1
            except Exception:
                failed += 1
                logger.exception("Ending an expired grant failed", extra={"user_id": str(user_id)})
        if len(users) < SWEEP_BATCH:
            break
        after = users[-1]
    if failed:
        raise GrantSweepError(ended=ended, failed=failed)
    return ended


__all__ = [
    "DELETED",
    "SWEEP_BATCH",
    "GrantRefusedError",
    "GrantSweepError",
    "Refusal",
    "UnknownAccountError",
    "end_for_deletion",
    "grant",
    "history",
    "is_repeat",
    "open_grant",
    "refusal",
    "revoke",
    "sweep",
]
