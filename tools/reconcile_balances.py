"""The movement ledger against the mirror rows — the fourth §25.2 reconciliation.

```
uv run python -m tools.reconcile_balances [--user UUID] [--max-age-minutes 15]
```

**Every signed balance change this backend makes is recorded on its own row and landed
after the transaction that authorised it commits** (`eulen.accounts.movements`). The row
is what makes the effect owed; the Redis marker written beside the amount is what says it
already landed. This command is the check that the two halves are holding — the same
posture as the three reconciliations already in §25.2, each of which is "a command rather
than a belief".

**What is a finding, and what is only a fact.** Three things are findings, and all three
name something an operator can act on:

- **An effect owed and not landed.** A `pending` movement older than the tolerated age —
  three sweeps' worth by default — is one the sweeper has had every chance to apply and
  has not. Either the sweeper is not running, or that apply keeps failing; the row's own
  `op_id` is the handle for looking at it.
- **A row whose state contradicts its columns.** `applied` with no `applied_at`, or
  `pending` or `refused` with one: a movement the ledger believes is in one state while the
  row says another, which is what a half-finished flip leaves behind.
- **A movement that cannot be applied as written.** `from_overage` false and `pool` null
  names no window pair to move, and the apply's fallback would land it on a ledger the
  operation never touched.

**What is a fact and not a finding: the residual.** For every account and every ledger,
the mirror's balance beside the sum of that ledger's applied movements, and the difference
between them. The difference is **not** expected to be zero and this command never
requires it to be: the founder decided the movement ledger starts at the deploy that
introduced it, with history as-is, so a residual is exactly the balance an account already
held — plus, on a window pair, everything the refill clock has granted since, which is
time rather than an effect and is deliberately not a movement. A residual is therefore
read as "what the ledger does not account for", reported beside the finding so a divergence
can be read against it rather than guessed at. It is negative only when more has left a
ledger than every recorded effect and the clock can explain — which is the mirror-drift
direction §4.4 names as the dangerous one, and is worth a look even though this command
will not call it a failure on its own.

**Redis is not in scope, deliberately.** It is a cache of these rows and never the system
of record (§4.4); a flush degrades to a re-read and grants nothing. What could be wrong
with the cache is a different question with a different tool.

Reports and changes nothing.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Final

from sqlalchemy import func, select

from config import Environment, load_settings
from eulen.accounts.metering import (
    BalanceMovement,
    CreditBucket,
    MovementState,
    OverageBalance,
    Pool,
    WebSearchQuota,
)
from eulen.data.engine import Database

EXIT_OK: Final = 0
EXIT_DIVERGED: Final = 1
EXIT_UNMEASURED: Final = 2

DEFAULT_MAX_AGE_MINUTES: Final = 15
"""How long a movement may sit `pending` before it is a finding.

Three sweeps: `accounts.jobs.SWEEP_INTERVAL` is five minutes, so a movement queued just
before a sweep is due is normal for a few minutes and one that has waited a quarter of an
hour has been passed over by three of them. The command reads no scheduling state: the
interval explains the default, and a changed interval does not change what is reported."""


def _as_str(amount: Decimal | None) -> str | None:
    """A credit quantity as plain fixed-point text, never `1E+2`."""
    return None if amount is None else f"{amount:.6f}"


async def _movement_sums(
    database: Database, user: uuid.UUID | None
) -> dict[tuple[uuid.UUID, bool, Pool | None], tuple[Decimal, int]]:
    """Applied movement totals keyed by (account, ledger, pool).

    The ledger is `from_overage` and the pool is the window pair the effect moved. An
    overage effect that named no pool is keyed on `None`, which is why this is a mapping
    rather than a column to group by alone: `pool` is null on exactly those effects, and
    a `GROUP BY pool` would put them in a bucket that does not name a ledger.
    """
    statement = (
        select(
            BalanceMovement.user_id,
            BalanceMovement.from_overage,
            BalanceMovement.pool,
            func.coalesce(func.sum(BalanceMovement.amount), 0),
            func.count(),
        )
        .where(BalanceMovement.state == MovementState.APPLIED)
        .group_by(BalanceMovement.user_id, BalanceMovement.from_overage, BalanceMovement.pool)
    )
    if user is not None:
        statement = statement.where(BalanceMovement.user_id == user)
    async with database.session() as session:
        rows = (await session.execute(statement)).all()
    return {
        (row_user, from_overage, pool): (Decimal(total), int(count))
        for row_user, from_overage, pool, total, count in rows
    }


async def owed(
    database: Database, max_age_minutes: int, user: uuid.UUID | None
) -> tuple[list[dict[str, Any]], int]:
    """Movements still pending past the tolerated age, oldest first, and the pending total.

    The pending total is reported whether or not anything is overdue: a queue of ten
    movements younger than the sweep's own cadence is the system working, and the same ten
    an hour later is the finding below. Both numbers belong on the report, because "there
    is a backlog" and "the backlog is stuck" are different pages of the same story.
    """
    now = datetime.now(UTC)
    cutoff = now - timedelta(minutes=max_age_minutes)
    async with database.session() as session:
        found = await session.execute(
            select(BalanceMovement)
            .where(BalanceMovement.state == MovementState.PENDING)
            .order_by(BalanceMovement.created_at, BalanceMovement.op_id)
        )
        pending = list(found.scalars().all())
        if user is not None:
            pending = [movement for movement in pending if movement.user_id == user]
    overdue = [
        {
            "op_id": movement.op_id,
            "user_id": str(movement.user_id),
            "pool": movement.pool.value if movement.pool is not None else None,
            "from_overage": movement.from_overage,
            "amount": _as_str(movement.amount),
            "queued_at": movement.created_at.isoformat(),
            "age_minutes": f"{(now - movement.created_at).total_seconds() / 60:.1f}",
        }
        for movement in pending
        if movement.created_at < cutoff
    ]
    return overdue, len(pending)


async def inconsistent(database: Database, user: uuid.UUID | None) -> list[dict[str, Any]]:
    """Movements whose state and columns disagree, or that name no ledger to land on.

    Pure bookkeeping, and still worth its own finding: a movement in a contradictory state
    is one the sweeper will either never pick up or pick up forever, and a movement with
    `from_overage` false and no pool would be applied to a window pair the operation never
    touched. Neither is a balance problem yet; both are the way one becomes.
    """
    # `applied_at` is set exactly when the effect landed, so it is null on both states that
    # landed nothing: `pending`, and `refused` — a decision, not a landing.
    statement = select(BalanceMovement).where(
        ((BalanceMovement.state == MovementState.APPLIED) & (BalanceMovement.applied_at.is_(None)))
        | (
            (BalanceMovement.state != MovementState.APPLIED)
            & (BalanceMovement.applied_at.is_not(None))
        )
        | (BalanceMovement.from_overage.is_(False) & BalanceMovement.pool.is_(None))
    )
    if user is not None:
        statement = statement.where(BalanceMovement.user_id == user)
    async with database.session() as session:
        rows = list((await session.execute(statement)).scalars().all())

    problems: list[dict[str, Any]] = []
    for movement in rows:
        if movement.from_overage is False and movement.pool is None:
            reason = "from_overage is false but no pool names the window pair to move"
        elif movement.state == MovementState.APPLIED:
            reason = "state is applied but applied_at is null"
        else:
            reason = f"state is {movement.state.value} but applied_at is set"
        problems.append(
            {
                "op_id": movement.op_id,
                "user_id": str(movement.user_id),
                "state": movement.state.value,
                "applied_at": movement.applied_at.isoformat() if movement.applied_at else None,
                "reason": reason,
            }
        )
    return problems


async def accounts(
    database: Database,
    sums: dict[tuple[uuid.UUID, bool, Pool | None], tuple[Decimal, int]],
    user: uuid.UUID | None,
) -> list[dict[str, Any]]:
    """Each account's ledgers: the mirror's balance, the applied movements, the residual.

    Every account the ledger or the mirrors hold is walked, so a mirror with no movement
    behind it and a movement with no mirror both show up rather than cancelling out. The
    window rows are read from both pool tables, because a movement names a pool and lands
    on that pool's two windows at once (`buckets._ADJUST`), and the two rows differ only
    in their own clock — which is the whole of why their residuals differ.
    """
    async with database.session() as session:
        overage_statement = select(OverageBalance)
        bucket_statement = select(CreditBucket)
        quota_statement = select(WebSearchQuota)
        if user is not None:
            overage_statement = overage_statement.where(OverageBalance.user_id == user)
            bucket_statement = bucket_statement.where(CreditBucket.user_id == user)
            quota_statement = quota_statement.where(WebSearchQuota.user_id == user)
        overage_rows = list((await session.execute(overage_statement)).scalars().all())
        # Both window tables are walked as one shape below, so each list is typed to the
        # union — a `list[CreditBucket]` is not a `list[CreditBucket | WebSearchQuota]`.
        bucket_rows: list[CreditBucket | WebSearchQuota] = list(
            (await session.execute(bucket_statement)).scalars().all()
        )
        quota_rows: list[CreditBucket | WebSearchQuota] = list(
            (await session.execute(quota_statement)).scalars().all()
        )

    window_tables: list[tuple[Pool, list[CreditBucket | WebSearchQuota]]] = [
        (Pool.GENERAL, bucket_rows),
        (Pool.WEB_SEARCH, quota_rows),
    ]
    by_user: dict[uuid.UUID, dict[str, Any]] = {}
    consumed: set[tuple[uuid.UUID, bool, Pool | None]] = set()

    def entry(user_id: uuid.UUID) -> dict[str, Any]:
        return by_user.setdefault(
            user_id,
            {"user_id": str(user_id), "overage": None, "windows": [], "movements_only": []},
        )

    for row in overage_rows:
        # Every overage key is summed, not only the null-pool one: a grant or a refund
        # that named no pool is keyed on `None`, and one that drew an action's overage
        # keeps that action's pool for the audit trail (`BalanceMovement.pool`). Both land
        # on the same account-wide balance, so both belong in its sum.
        moved = Decimal(0)
        count = 0
        for key, (amount, extra) in sums.items():
            if key[0] == row.user_id and key[1] is True:
                moved += amount
                count += extra
                consumed.add(key)
        entry(row.user_id)["overage"] = {
            "mirror": _as_str(row.balance),
            "movements": _as_str(moved),
            "movements_applied": count,
            "residual": _as_str(row.balance - moved),
        }

    for pool, rows in window_tables:
        for window_row in rows:
            key = (window_row.user_id, False, pool)
            moved, count = sums.get(key, (Decimal(0), 0))
            consumed.add(key)
            entry(window_row.user_id)["windows"].append(
                {
                    "pool": pool.value,
                    "window": window_row.window.value,
                    "mirror": _as_str(window_row.balance),
                    "capacity": _as_str(window_row.capacity),
                    "refill_per_second": _as_str(window_row.refill_per_second),
                    "last_refill_at": window_row.last_refill_at.isoformat(),
                    "movements": _as_str(moved),
                    "movements_applied": count,
                    "residual": _as_str(window_row.balance - moved),
                }
            )

    # A key the walks above did not consume is a movement with no mirror row under it. The
    # apply creates the mirror it lands on, so this should not happen; when it does, the
    # effect is real and the account has nothing to show for it.
    for key in sorted(sums, key=str):
        if key in consumed:
            continue
        moved_user, from_overage, pool_key = key
        amount, count = sums[key]
        entry(moved_user)["movements_only"].append(
            {
                "from_overage": from_overage,
                "pool": pool_key.value if pool_key is not None else None,
                "movements": _as_str(amount),
                "movements_applied": count,
            }
        )
    return [by_user[key] for key in sorted(by_user, key=str)]


async def run(user: uuid.UUID | None, max_age_minutes: int) -> tuple[int, dict[str, Any]]:
    settings = load_settings(Environment.LOCAL)
    database = Database(settings)
    try:
        sums = await _movement_sums(database, user)
        overdue, pending = await owed(database, max_age_minutes, user)
        contradictions = await inconsistent(database, user)
        rows = await accounts(database, sums, user)
    finally:
        await database.dispose()

    if not sums and not overdue and not pending and not contradictions:
        # Nothing has landed and nothing is waiting to; a refusal moved nothing, so it is not
        # something to reconcile against. Either the ledger starts at this deploy and has not
        # begun, or nothing is writing it — and this command cannot tell those apart, which
        # is exactly what "unmeasured" is for rather than a green result. A contradiction is
        # never folded in here: a `refused` row can carry one, and it is a finding whatever
        # else the ledger holds.
        if user is None:
            error = (
                "The movement ledger holds no applied or pending movement, so there is "
                "nothing to reconcile the mirrors against. The ledger starts at the deploy "
                "that introduced it with history as-is; if this deployment has been live and "
                "busy, that is a finding of its own and this is how it is reported."
            )
        else:
            error = (
                "The movement ledger holds no applied or pending movement for this account, "
                "so there is nothing to reconcile its mirrors against. The ledger starts at "
                "the deploy that introduced it with history as-is, so an account nothing has "
                "moved for since then has none."
            )
        return EXIT_UNMEASURED, {"error": error, "max_age_minutes": max_age_minutes}

    diverged = bool(overdue or contradictions)
    return (EXIT_DIVERGED if diverged else EXIT_OK), {
        "as_of": datetime.now(UTC).isoformat(),
        "max_age_minutes": max_age_minutes,
        "reconciled": not diverged,
        "owed": overdue,
        "inconsistent": contradictions,
        "pending_total": pending,
        "accounts": rows,
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="reconcile_balances",
        description=(
            "Check the balance-movement ledger against the mirror rows: what is still "
            "owed, what contradicts itself, and what each account's residuals are."
        ),
    )
    parser.add_argument(
        "--user",
        type=uuid.UUID,
        default=None,
        help="limit the report to one account",
    )
    parser.add_argument(
        "--max-age-minutes",
        type=int,
        default=DEFAULT_MAX_AGE_MINUTES,
        help=(
            "how long a pending movement may wait before it is a finding "
            f"(default {DEFAULT_MAX_AGE_MINUTES})"
        ),
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    status, payload = asyncio.run(run(arguments.user, arguments.max_age_minutes))
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return status


if __name__ == "__main__":
    sys.exit(main())
