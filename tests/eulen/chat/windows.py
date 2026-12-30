"""A student's usage windows, moved in a test the way a finished action's charge moves them.

Nothing is taken from a window before the work (§18.5, §32.155), so a test that needs a spent
window cannot open an action to spend it: it records the charge itself, on the same outbox a
settlement uses (`eulen.accounts.movements`), and the charge lands when its transaction commits.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal

from eulen.accounts.credits import CreditService
from eulen.accounts.entitlements import capacities_for, effective_tier
from eulen.accounts.metering import Pool
from eulen.accounts.subscriptions import Subscription
from eulen.accounts.subscriptions import resolve as resolve_subscription
from eulen.data.engine import Database


async def charge(
    database: Database,
    metering: CreditService,
    user_id: uuid.UUID,
    amount: Decimal,
    *,
    pool: Pool = Pool.GENERAL,
    plan: Subscription | None = None,
) -> None:
    """Take `amount` credits from both of `user_id`'s `pool` windows, whatever that leaves
    there — or give them back, where `amount` is negative.

    `plan` is the plan the windows are sized by, for a test that hands its services one the
    database does not hold; otherwise it is the account's own.
    """
    async with database.session() as session:
        if plan is None:
            plan = await resolve_subscription(session, user_id)
        await metering.movements.queue(
            session,
            op_id=f"test:{uuid.uuid4()}",
            user_id=user_id,
            pool=pool,
            amount=-amount,
            from_overage=False,
            at=datetime.now(UTC),
            capacities=capacities_for(metering.settings, effective_tier(plan), pool),
        )


async def overdraw(
    database: Database,
    metering: CreditService,
    user_id: uuid.UUID,
    *,
    pool: Pool = Pool.GENERAL,
    plan: Subscription | None = None,
    by: Decimal = Decimal(40),
) -> Decimal:
    """Charge `user_id`'s whole 5-hour `pool` window and `by` credits more, so nothing starts
    from the pool until the refill has covered the deficit. Returns what was charged, which
    `charge` gives back when handed its negative.

    Past the window rather than to its end: a window refills continuously, so one charged
    exactly to zero has something left again a millisecond later.
    """
    window = await leave(database, metering, user_id, -by, pool=pool, plan=plan)
    return window + by


async def leave(
    database: Database,
    metering: CreditService,
    user_id: uuid.UUID,
    left: Decimal,
    *,
    pool: Pool = Pool.GENERAL,
    plan: Subscription | None = None,
) -> Decimal:
    """Charge `user_id`'s untouched `pool` until `left` credits remain of its 5-hour window —
    a deficit, where `left` is negative. Returns the size of that window."""
    if plan is None:
        async with database.session() as session:
            plan = await resolve_subscription(session, user_id)
    window = capacities_for(metering.settings, effective_tier(plan), pool).five_hour
    await charge(database, metering, user_id, window - left, pool=pool, plan=plan)
    return window
